import json
import logging
import time
from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject

from bot.middlewares.event_utils import (
    extract_callback_data,
    extract_event_type,
    extract_from_user,
    extract_message,
    extract_text,
)
from core.event_tracker import EventTracker, classify_widget_feature, extract_widget_id
from core.metrics import (
    ACTIVE_SESSIONS,
    BOT_COMMANDS,
    DIALOG_USAGE,
    FEATURE_POPULARITY,
    NEW_USERS_DAILY,
    USER_ACTIONS,
    USER_ACTIVITY_DAILY,
    USER_ACTIVITY_HOURLY,
)
from core.time_utils import now_msk_naive

logger = logging.getLogger(__name__)
_WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_KNOWN_COMMANDS = {
    "start",
    "help",
    "about",
    "feedback",
    "admin",
    "override",
    "group",
    "settings",
    "find",
    "today",
    "tomorrow",
    "week",
}


class ActivityLoggingMiddleware(BaseMiddleware):
    """
    Middleware для логирования всех действий пользователей, обновления Prometheus-метрик
    и неблокирующей записи продуктовых событий в PostgreSQL (user_events).
    """

    def __init__(self, event_tracker: EventTracker | None = None) -> None:
        self.event_tracker = event_tracker
        self.last_user_actions: dict[str, float] = {}  # Для отслеживания интервалов между действиями
        self.active_sessions: dict[str, float] = {}
        self._last_session_cleanup: float = 0.0

    @staticmethod
    def _is_callback_update(event: TelegramObject, event_type: str, callback_data: str | None) -> bool:
        if callback_data is None or str(callback_data).startswith("<MagicMock"):
            return False
        return event_type == "CallbackQuery" or getattr(event, "callback_query", None) is not None

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if self.event_tracker is not None:
            data["event_tracker"] = self.event_tracker

        # Получаем информацию о пользователе (outer middleware получает Update)
        from_user = extract_from_user(event)
        user_id = "unknown"
        user_id_int: int | None = None
        username = "unknown"
        user_type = "unknown"
        user_group = "unknown"

        if from_user is not None and getattr(from_user, "id", None):
            raw_uid = from_user.id
            user_id = str(raw_uid)
            if isinstance(raw_uid, int):
                user_id_int = raw_uid
            username = getattr(from_user, "username", "unknown")

        # Получаем тип пользователя из данных (если доступно)
        if "user_info" in data:
            user_info = data["user_info"]
            user_type = getattr(user_info, "user_type", "student")
            user_group = getattr(user_info, "group", "unknown")

        # Определяем тип события и действие (приоритет: CallbackQuery -> InlineQuery -> Message)
        event_type = extract_event_type(event)
        text_value = extract_text(event)
        callback_data = extract_callback_data(event)
        action = "unknown"
        event_kind = "unknown"
        event_action_name = "unknown"
        event_meta: dict[str, Any] | None = None

        if self._is_callback_update(event, event_type, callback_data):
            action = "button_click"
            event_kind = "button"
            widget_id = extract_widget_id(callback_data or "")
            event_action_name = widget_id
            dialog_name = "unknown"
            state = "unknown"
            if "dialog_manager" in data:
                dialog_manager = data["dialog_manager"]
                if hasattr(dialog_manager, "current_dialog"):
                    dialog_name = getattr(dialog_manager.current_dialog, "__name__", "unknown")
                if hasattr(dialog_manager, "current_context"):
                    ctx_attr = dialog_manager.current_context
                    try:
                        ctx = ctx_attr() if callable(ctx_attr) else ctx_attr
                        state = str(getattr(ctx, "state", "unknown"))
                    except Exception:
                        state = "unknown"
                DIALOG_USAGE.labels(dialog_name=dialog_name, state=state, user_type=user_type).inc()
            if state != "unknown":
                event_meta = {"state": state}
        elif event_type == "InlineQuery":
            action = "inline_query"
            event_kind = "inline"
            event_action_name = "inline_query"
        elif text_value and not str(text_value).startswith("<MagicMock"):
            if str(text_value).startswith("/"):
                action = "command"
                event_kind = "command"
                raw_cmd = str(text_value)[1:].split()[0].split("@")[0].lower()[:32] if str(text_value)[1:].strip() else ""
                safe_cmd = raw_cmd if raw_cmd in _KNOWN_COMMANDS else "other"
                event_action_name = f"/{safe_cmd}"
                BOT_COMMANDS.labels(command=safe_cmd, user_type=user_type).inc()
            else:
                action = "text_message"
                event_kind = "text"
                event_action_name = "text_message"

        # Определяем функцию/фичу, которую использует пользователь
        feature = self._determine_feature(event, data)

        # Получаем текущий час и день недели
        now = now_msk_naive()
        hour_of_day = str(now.hour)
        day_of_week = _WEEKDAY_NAMES[now.weekday()]

        # Обновляем Prometheus-метрики
        self._update_metrics(
            action,
            feature,
            user_id,
            user_type,
            user_group,
            hour_of_day,
            day_of_week,
            event_type,
        )

        # Неблокирующая запись продуктового события в Postgres-буфер
        if self.event_tracker is not None and user_id_int is not None and event_kind != "unknown":
            self.event_tracker.record(
                user_id=user_id_int,
                event_type=event_kind,
                feature=feature,
                action=event_action_name,
                meta=event_meta,
                created_at=now,
            )

        # Логируем действие для Loki со структурированными данными
        log_data = {
            "timestamp": now.isoformat(),
            "user_id": user_id,
            "username": username,
            "user_type": user_type,
            "user_group": user_group,
            "action": action,
            "feature": feature,
            "event_type": event_type,
            "hour_of_day": hour_of_day,
            "day_of_week": day_of_week,
            "message_text": text_value,
            "callback_data": callback_data,
            "chat_id": (
                str(getattr(getattr(extract_message(event), "chat", None), "id", None))
                if extract_message(event) is not None
                else None
            ),
        }

        logger.info(
            "User activity",
            extra={
                "json": json.dumps(log_data, default=str),
                "user_id": user_id,
                "action": action,
                "feature": feature,
            },
        )

        # Обновляем время последнего действия для расчета интервалов (с ограничением памяти)
        if user_id != "unknown":
            now_action_ts = time.time()
            self.last_user_actions[user_id] = now_action_ts
            if len(self.last_user_actions) > 10000:
                cutoff = now_action_ts - 86400
                self.last_user_actions = {uid: ts for uid, ts in self.last_user_actions.items() if ts >= cutoff}

        try:
            return await handler(event, data)
        except Exception as e:
            if self.event_tracker is not None and user_id_int is not None:
                self.event_tracker.record(
                    user_id=user_id_int,
                    event_type="error",
                    feature=feature,
                    action=type(e).__name__[:64],
                    meta={"action": event_action_name},
                )
            logger.error(
                "Error in handler",
                extra={"user_id": user_id, "action": action, "error": str(e)},
            )
            raise

    def _determine_feature(self, event: TelegramObject, data: Dict[str, Any]) -> str:
        """Определяет, какую функцию/фичу использует пользователь."""
        event_type = extract_event_type(event)
        callback_data = extract_callback_data(event)

        if self._is_callback_update(event, event_type, callback_data):
            widget_id = extract_widget_id(callback_data or "")
            return classify_widget_feature(widget_id)

        if event_type == "InlineQuery":
            return "inline_search"

        text_value = extract_text(event)
        if text_value and not str(text_value).startswith("<MagicMock"):
            text = str(text_value).lower()
            if text.startswith("/"):
                if "start" in text:
                    return "onboarding"
                if "help" in text or "about" in text or "помощь" in text:
                    return "about"
                if "admin" in text or "override" in text:
                    return "admin_panel"
                if "feedback" in text or "фидбек" in text or "отзыв" in text:
                    return "feedback"
                if "find" in text or "поиск" in text:
                    return "search"
                if "settings" in text or "настройки" in text:
                    return "settings"
                return "other"
            return "text_input"

        return "other"

    def _update_metrics(
        self,
        action: str,
        feature: str,
        user_id: str,
        user_type: str,
        user_group: str,
        hour_of_day: str,
        day_of_week: str,
        event_type: str,
    ) -> None:
        """Обновляет все связанные метрики."""
        USER_ACTIONS.labels(action=action, user_type=user_type, source=event_type).inc()
        FEATURE_POPULARITY.labels(feature_name=feature, user_type=user_type, day_of_week=day_of_week).inc()

        USER_ACTIVITY_DAILY.labels(action_type=action, user_group=user_group, hour_of_day=hour_of_day).inc()
        USER_ACTIVITY_HOURLY.labels(action_type=action, hour_of_day=hour_of_day).inc()

        if action == "command" and user_id not in self.last_user_actions:
            NEW_USERS_DAILY.labels(registration_source="bot_usage", user_type=user_type).inc()

        now_ts = time.monotonic()
        self.active_sessions[user_id] = now_ts
        if len(self.active_sessions) > 1000 and (now_ts - self._last_session_cleanup) >= 60.0:
            cutoff = now_ts - 3600
            self.active_sessions = {uid: ts for uid, ts in self.active_sessions.items() if ts >= cutoff}
            self._last_session_cleanup = now_ts
        ACTIVE_SESSIONS.labels(user_type=user_type).set(len(self.active_sessions))
