"""
Rate Limiting Middleware для защиты от спама.

Улучшенная версия с раздельными лимитами по типам запросов
и метриками для мониторинга.
"""

import logging
import time
from typing import Any, Awaitable, Callable, Dict, Optional

from aiogram import BaseMiddleware
from aiogram.types import Update
from redis.asyncio.client import Redis

from core.metrics import RATE_LIMIT_HITS

logger = logging.getLogger(__name__)


class RateLimitMiddleware(BaseMiddleware):
    """
    Middleware для ограничения частоты запросов.

    Использует Redis для хранения истории запросов.
    Поддерживает разные лимиты для разных типов событий.
    """

    # Лимиты по умолчанию (запросов в секунду)
    DEFAULT_LIMITS: Dict[str, float] = {
        "message": 1.0,  # 1 сообщение в секунду
        "callback_query": 3.0,  # 3 callback в секунду
        "inline_query": 0.5,  # 1 inline за 2 секунды
        "default": 2.0,  # Для прочих типов
    }

    def __init__(
        self,
        redis_client: Redis,
        limits: Optional[Dict[str, float]] = None,
        window_seconds: float = 1.0,
    ):
        """
        Args:
            redis_client: Redis клиент для хранения данных
            limits: Кастомные лимиты (событий в секунду)
            window_seconds: Размер окна для подсчёта
        """
        self.redis = redis_client
        self.limits = {**self.DEFAULT_LIMITS, **(limits or {})}
        self.window = window_seconds
        self._last_notified: Dict[int, float] = {}

    def _get_event_type(self, update: Update) -> str:
        """Определяет тип события."""
        if update.message or getattr(update, "edited_message", None):
            return "message"
        elif update.callback_query:
            return "callback_query"
        elif update.inline_query:
            return "inline_query"
        else:
            return "default"

    def _get_user_id(self, update: Update) -> Optional[int]:
        """Извлекает user_id из события."""
        msg = getattr(update, "message", None) or getattr(update, "edited_message", None)
        if msg and getattr(msg, "from_user", None):
            return int(msg.from_user.id)
        cb = getattr(update, "callback_query", None)
        if cb and getattr(cb, "from_user", None):
            return int(cb.from_user.id)
        iq = getattr(update, "inline_query", None)
        if iq and getattr(iq, "from_user", None):
            return int(iq.from_user.id)
        return None

    async def _is_rate_limited(self, key: str, limit: float) -> bool:
        """Проверяет, превышен ли лимит (корректно поддерживает дробные лимиты, напр. 0.5 req/s = 1 за 2с)."""
        now = time.time()
        effective_window = max(self.window, 1.0 / limit) if 0 < limit < 1.0 else self.window
        effective_limit = 1.0 if 0 < limit < 1.0 else limit
        window_start = now - effective_window

        try:
            # Получаем историю запросов
            history = await self.redis.lrange(key, 0, -1)

            # Фильтруем запросы в текущем окне
            valid_timestamps = []
            for ts in history:
                try:
                    ts_float = float(ts.decode() if isinstance(ts, bytes) else ts)
                    if ts_float > window_start:
                        valid_timestamps.append(ts_float)
                except (ValueError, AttributeError):
                    continue

            # Проверяем лимит
            if len(valid_timestamps) >= effective_limit:
                return True

            # Добавляем текущий запрос
            await self.redis.rpush(key, str(now))
            await self.redis.expire(key, int(effective_window) + 1)

            # Очищаем старые записи
            if len(history) > 100:
                await self.redis.ltrim(key, -50, -1)

            return False

        except Exception as e:
            logger.warning(f"Rate limit check failed: {e}")
            return False  # При ошибках пропускаем

    async def _notify_user(self, update: Update, data: Dict[str, Any]) -> None:
        """Уведомляет пользователя о превышении лимита (с троттлингом уведомлений)."""
        try:
            user_id = self._get_user_id(update)
            now = time.monotonic()
            if user_id is not None:
                last_sent = self._last_notified.get(user_id, 0.0)
                if now - last_sent < 5.0:
                    return
                if len(self._last_notified) > 5000:
                    self._last_notified.clear()
                self._last_notified[user_id] = now

            i18n = data.get("i18n")
            lang = data.get("lang", "ru")

            message_text = "⚠️ Слишком много запросов. Подождите немного."
            if i18n:
                message_text = i18n.get("rate_limit_error", lang=lang)

            if update.callback_query:
                await update.callback_query.answer(
                    message_text,
                    show_alert=True,
                )
            elif update.message:
                await update.message.answer(
                    message_text,
                )
        except Exception:
            pass

    async def __call__(  # type: ignore[override]
        self,
        handler: Callable[[Update, Dict[str, Any]], Awaitable[Any]],
        event: Update,
        data: Dict[str, Any],
    ) -> Any:
        """Основная логика middleware."""
        user_id = self._get_user_id(event)
        if not user_id:
            return await handler(event, data)

        event_type = self._get_event_type(event)
        limit = self.limits.get(event_type, self.limits["default"])
        key = f"rate:{user_id}:{event_type}"

        if await self._is_rate_limited(key, limit):
            # Записываем метрику
            try:
                RATE_LIMIT_HITS.labels(event_type=event_type).inc()
            except Exception:
                pass

            logger.debug(f"Rate limited user {user_id} for {event_type}")
            await self._notify_user(event, data)
            return None

        return await handler(event, data)
