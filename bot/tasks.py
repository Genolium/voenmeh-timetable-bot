import asyncio
import atexit
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, cast

import dramatiq
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from dramatiq import Broker
from dramatiq.errors import RateLimitExceeded

from bot.middlewares.network_retry_middleware import FastConnectAiohttpSession as AiohttpSession

# Compatibility layer for RetryAfter across aiogram versions
try:
    # aiogram v3.x
    from aiogram.exceptions import TelegramRetryAfter as RetryAfter
except Exception:
    try:
        # aiogram v2.x
        from aiogram.utils.exceptions import RetryAfter  # type: ignore
    except Exception:  # Fallback: define a stub to keep logic working

        class RetryAfter(Exception):  # type: ignore[no-redef]
            pass


from aiogram.client.default import DefaultBotProperties
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from aiolimiter import AsyncLimiter
from dotenv import load_dotenv
from dramatiq.brokers.rabbitmq import RabbitmqBroker
from dramatiq.encoder import JSONEncoder
from dramatiq.middleware.retries import Retries
from dramatiq.middleware.time_limit import TimeLimit
from pythonjsonlogger.json import JsonFormatter
from redis import asyncio as redis

from bot.middlewares.custom_emoji_middleware import attach_custom_emoji_middleware
from bot.text_formatters import generate_reminder_text
from bot.utils.worker_loop import run_async
from core.config import MEDIA_PATH, SUBSCRIPTION_CHANNEL, settings
from core.image_cache_manager import ImageCacheManager
from core.image_service import ImageService
from core.metrics import NOTIFICATION_DELIVERY
from core.telemetry import setup_telemetry, shutdown_telemetry
from core.user_data import UserDataManager

load_dotenv()


def _create_bot_with_timeout():
    """Create a Bot instance with proper HTTP client timeout settings."""
    assert BOT_TOKEN is not None
    session = AiohttpSession(timeout=60.0, limit=15)
    return attach_custom_emoji_middleware(
        Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"), session=session)
    )


TELEMETRY_HANDLES = None
if settings.OTEL_ENABLED:
    TELEMETRY_HANDLES = setup_telemetry(
        service_name=f"{settings.OTEL_SERVICE_NAME}-worker",
        environment=settings.OTEL_ENVIRONMENT,
        endpoint=settings.OTEL_EXPORTER_OTLP_ENDPOINT,
        headers=settings.OTEL_EXPORTER_OTLP_HEADERS,
    )

root_logger = logging.getLogger()
if not root_logger.handlers:
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(JsonFormatter("%(asctime)s %(name)s %(levelname)s %(message)s", json_default=str))
    root_logger.addHandler(stream_handler)

if TELEMETRY_HANDLES and TELEMETRY_HANDLES.log_handler:
    root_logger.addHandler(TELEMETRY_HANDLES.log_handler)

root_logger.setLevel(logging.INFO)


def _shutdown_telemetry() -> None:
    shutdown_telemetry(TELEMETRY_HANDLES)


atexit.register(_shutdown_telemetry)


# --- Конфигурация Redis пула ---
def get_redis_client(decode_responses: bool = False) -> Any:
    """Создает новый Redis-клиент для текущего event loop.

    Важно: не переиспользуем глобальные пулы между потоками/лупами Dramatiq,
    чтобы избежать ошибок вида "Future attached to a different loop".
    """
    from_url: Any = redis.Redis.from_url
    return from_url(
        cast(str, redis_url),
        password=redis_password,
        decode_responses=decode_responses,
        retry_on_timeout=True,
        socket_timeout=10,
        socket_connect_timeout=5,
        health_check_interval=30,
        max_connections=10,
    )


# --- Конфигурация брокера RabbitMQ ---
# Enhanced retry middleware with exponential backoff for RabbitMQ connection issues
class RobustRetries(Retries):
    """Enhanced retry middleware with exponential backoff for RabbitMQ connection issues."""

    def _resolve_max_retries(self, broker: Any, message: Any) -> int | None:
        if "max_retries" in message.options:
            return cast(int | None, message.options["max_retries"])
        try:
            actor = broker.get_actor(message.actor_name)
            actor_opts = getattr(actor, "options", None) or {}
            if "max_retries" in actor_opts:
                return cast(int | None, actor_opts["max_retries"])
        except Exception:
            pass
        return cast(int | None, self.max_retries)

    def after_process_message(self, broker, message, *, result=None, exception=None):
        if exception is not None:
            # Special handling for RabbitMQ connection issues
            if any(
                error_type in str(exception).lower()
                for error_type in [
                    "broken pipe",
                    "connection lost",
                    "stream lost",
                    "connection reset",
                    "server disconnected",
                    "amqp connection error",
                ]
            ):
                # Exponential backoff for connection issues (consistent upward retry counter with Dramatiq Retries)
                retries = message.options.get("retries", 0)
                max_retries = self._resolve_max_retries(broker, message)
                if max_retries is None or retries < max_retries:
                    backoff = min(
                        self.max_backoff,
                        self.min_backoff * (2**retries),
                    )
                    message.options["retries"] = retries + 1
                    broker.enqueue(message, delay=backoff)
                    return

        # Fall back to default retry logic
        if exception is not None:
            retries = message.options.get("retries", 0)
            max_retries = self._resolve_max_retries(broker, message)
            if max_retries is not None and retries >= max_retries:
                _record_failed_message_to_dlq(message, exception)
        super().after_process_message(broker, message, result=result, exception=exception)


def _record_failed_message_to_dlq(message: object, exception: BaseException) -> None:
    """Persist a Dramatiq message to DLQ after retries are exhausted."""
    try:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from core.config import settings
        from core.dlq_manager import DLQManager

        args = list(getattr(message, "args", None) or [])
        user_id = args[0] if args and isinstance(args[0], int) else 0
        retries = (getattr(message, "options", None) or {}).get("retries", 0)
        actor_name = getattr(message, "actor_name", "unknown")
        payload = {"actor": actor_name, "args": args[:8]}

        async def _persist():
            engine = create_async_engine(settings.DATABASE_URL)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            try:
                manager = DLQManager(session_factory=factory)
                await manager.record_failed_message(
                    user_id=user_id,
                    payload=payload,
                    error_message=str(exception),
                    message_type=actor_name,
                    retry_count=int(retries or 0),
                )
            finally:
                await engine.dispose()

        run_async(_persist())
    except Exception:
        logging.getLogger(__name__).exception("Failed to record exhausted Dramatiq retries into DLQ")


def _configure_broker_middleware(broker: Any) -> None:
    """Навешивает middleware на брокер, заменяя дефолтные Retries/TimeLimit без дублирования."""
    existing = getattr(broker, "middleware", None)
    if isinstance(existing, list):
        broker.middleware = [m for m in existing if not isinstance(m, (Retries, TimeLimit))]
    broker.add_middleware(RobustRetries(max_retries=5, min_backoff=2000, max_backoff=30000))
    try:
        broker.add_middleware(TimeLimit(time_limit=1800000))  # 30 минут (RabbitMQ consumer_timeout)
    except Exception as e:
        logging.warning(f"Failed to configure TimeLimit middleware: {e}")


def _create_noop_broker():
    """Минимальный in-memory брокер на случай отсутствия dramatiq StubBroker."""
    from dramatiq import Broker

    class _NoopBroker(Broker):
        def __init__(self):
            super().__init__()
            self.encoder = JSONEncoder()

        def declare_actor(self, actor):
            return

        def enqueue(self, message, *, delay=None):
            return

    return _NoopBroker()


def _compose_hostname_outside_docker(broker_url: str) -> bool:
    """True when URL points at a Compose service name but we are not in Docker."""
    from urllib.parse import urlparse

    try:
        host = (urlparse(broker_url).hostname or "").lower()
    except Exception:
        return False
    if host not in {"rabbitmq", "redis", "db"}:
        return False
    return not Path("/.dockerenv").exists()


def _create_broker(broker_url: str | None) -> "Broker":
    """Создаёт брокер Dramatiq: RabbitMQ в production, stub — в тестах/CI."""
    broker: Broker
    if broker_url and not _compose_hostname_outside_docker(broker_url):
        # Connection parameters are handled via rabbitmq.conf and retry middleware
        broker = RabbitmqBroker(url=broker_url, confirm_delivery=True)
    else:
        try:
            from dramatiq.brokers.stub import StubBroker

            broker = StubBroker()
        except Exception:
            broker = _create_noop_broker()
    # Энкодер должен совпадать с production, иначе сообщения сериализуются по-разному.
    setattr(broker, "encoder", JSONEncoder())
    _configure_broker_middleware(broker)
    return broker


def _harden_broker_url(broker_url: str) -> tuple[str, bool]:
    """Добавляет разумные таймауты в URL брокера. Возвращает (url, changed)."""
    from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

    parsed = urlparse(broker_url)
    original = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query = dict(original)
    query.setdefault("heartbeat", "600")  # Большой heartbeat для жёсткой нагрузки
    query.setdefault("blocked_connection_timeout", "600")  # Больше времени на блокированное соединение
    query.setdefault("connection_attempts", "10")
    query.setdefault("retry_delay", "5")
    # Ensure socket-level timeout to avoid lingering dead connections
    query.setdefault("socket_timeout", "20")
    if query == original:
        return broker_url, False
    return urlunparse(parsed._replace(query=urlencode(query))), True


def _setup_broker(broker_url: str | None) -> tuple["Broker", str | None]:
    """Создаёт брокер, применяет жёсткие таймауты к URL и регистрирует его в Dramatiq."""
    broker = _create_broker(broker_url)
    dramatiq.set_broker(broker)

    # --- Harden broker URL defaults if missing heartbeat/timeouts ---
    if broker_url:
        try:
            hardened_url, changed = _harden_broker_url(broker_url)
            if changed:
                broker_url = hardened_url
                # Reconfigure broker with new URL only if different
                if getattr(broker, "url", None) != broker_url:
                    try:
                        broker.close()
                    except Exception:
                        pass
                    broker = _create_broker(broker_url)
                    dramatiq.set_broker(broker)
        except Exception:
            # Do not fail worker on URL tweak errors
            pass
    return broker, broker_url


broker_url = os.getenv("DRAMATIQ_BROKER_URL")
# Note: Connection stability is enhanced via rabbitmq.conf settings,
# connection pooling config above, and robust retry middleware
rabbitmq_broker, broker_url = _setup_broker(broker_url)

# Redis-клиент для других нужд (не для брокера)
redis_url = os.getenv("REDIS_URL")
redis_password = os.getenv("REDIS_PASSWORD")

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)

# --- Инициализация параметров бота ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не найден. Воркер не может работать.")

# Для обратной совместимости с тестами, которые патчат BOT_INSTANCE
BOT_INSTANCE = None  # Не используется напрямую; бот создаётся внутри задач
rate_limiter = AsyncLimiter(25, 1)

_worker_bot: Optional[Bot] = None
_worker_bot_loop: asyncio.AbstractEventLoop | None = None


async def get_worker_bot() -> Bot:
    """Возвращает единый экземпляр бота с общим пулом соединений для воркера."""
    global _worker_bot, _worker_bot_loop
    current_loop = asyncio.get_running_loop()
    if _worker_bot is None or _worker_bot_loop is not current_loop:
        assert BOT_TOKEN is not None
        # limit=15 ограничивает количество одновременных TCP-соединений
        session = AiohttpSession(timeout=45.0, limit=15)
        _worker_bot = attach_custom_emoji_middleware(
            Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"), session=session)
        )
        _worker_bot_loop = current_loop
        from core.bot_identity import has_cached_bot_username, set_bot_username

        if not has_cached_bot_username():
            try:
                me = await _worker_bot.get_me()
                set_bot_username(getattr(me, "username", None))
            except Exception:
                pass

    return _worker_bot


async def _mark_user_as_blocked(user_id: int) -> None:
    """Помечает пользователя как заблокировавшего бота (или отключает групповой чат при user_id < 0)."""
    udm = None
    try:
        udm = UserDataManager(db_url=settings.DATABASE_URL, redis_url=settings.REDIS_URL)
        if user_id < 0:
            from core.group_chat_manager import GroupChatManager

            await GroupChatManager(udm.async_session_maker).set_active(user_id, False)
            log.info(f"Group chat {user_id} marked as is_active=False in database.")
        else:
            await udm.set_user_blocked(user_id, True)
            log.info(f"User {user_id} marked as is_blocked=True in database.")
    except Exception as e:
        log.warning(f"Failed to mark target {user_id} as inactive/blocked in DB: {e}")
    finally:
        if udm is not None:
            try:
                if hasattr(udm, "close"):
                    await udm.close()
                else:
                    await udm.engine.dispose()
            except Exception:
                pass


async def _send_message(user_id: int, text: str, reply_markup_json: str | None = None) -> None:
    """Отправка сообщения с защитой от дублирования."""
    try:
        bot = await get_worker_bot()
        kwargs: Dict[str, Any] = {"disable_web_page_preview": True}
        if reply_markup_json:
            from aiogram.types import InlineKeyboardMarkup

            kwargs["reply_markup"] = InlineKeyboardMarkup.model_validate_json(reply_markup_json)
        async with rate_limiter:
            await bot.send_message(user_id, text, **kwargs)

        log.info(f"[SEND_OK] Сообщение успешно отправлено пользователю {user_id}")
        try:
            NOTIFICATION_DELIVERY.labels(delivery_status="success", notification_type="text").inc()
        except Exception:
            pass
        return

    except TelegramForbiddenError:
        log.info(f"[SEND_BLOCKED] User {user_id} blocked the bot. Marking as blocked.")
        try:
            NOTIFICATION_DELIVERY.labels(delivery_status="failed", notification_type="text").inc()
        except Exception:
            pass
        await _mark_user_as_blocked(user_id)
        return
    except TelegramBadRequest as e:
        if "bot was blocked by the user" in str(e).lower() or "chat not found" in str(e).lower():
            log.info(f"[SEND_BLOCKED] User {user_id} blocked or deleted chat. Marking as blocked.")
            await _mark_user_as_blocked(user_id)
            return
        log.error(f"BadRequest sending to {user_id}: {e}")
        raise  # Неизвестная ошибка API, отправляем на ретрай для разбора
    except RetryAfter as e:
        log.warning(f"Telegram Rate Limit (RetryAfter {e.retry_after}s) for {user_id}")
        raise RateLimitExceeded("telegram retry after")
    except Exception as e:
        error_msg = str(e).lower()

        # Если ошибка соединения (мы даже не достучались до серверов Telegram) - ретраим
        if "connect call failed" in error_msg or "cannot connect" in error_msg:
            log.warning(f"Connection failed for {user_id}, returning to Dramatiq queue: {e}")
            raise

        # Если это Read Timeout (мы отправили данные, но ответ завис) - НЕ РЕТРАИМ!
        # Telegram с вероятностью 99% уже доставил сообщение. Ретрай вызовет дубликат.
        if isinstance(e, (asyncio.TimeoutError, TimeoutError)) or "timeout" in error_msg:
            log.error(f"Read Timeout for {user_id}. Message likely delivered. Skipping retry to avoid duplicates.")
            return

        log.error(f"[SEND_FAIL] Unknown error sending to {user_id}: {e}")
        raise


async def _copy_message(user_id: int, from_chat_id: int, message_id: int) -> None:
    """Копирование сообщения с защитой от дублирования."""
    try:
        log.info(f"Попытка копирования сообщения (ID: {message_id}) пользователю {user_id}")
        bot = await get_worker_bot()
        async with rate_limiter:
            await bot.copy_message(chat_id=user_id, from_chat_id=from_chat_id, message_id=message_id)
        log.info(f"Сообщение (ID: {message_id}) успешно скопировано пользователю {user_id}")
        return
    except TelegramForbiddenError:
        log.info(f"User {user_id} blocked the bot. Marking as blocked.")
        await _mark_user_as_blocked(user_id)
        return
    except TelegramBadRequest as e:
        if "bot was blocked by the user" in str(e).lower() or "chat not found" in str(e).lower():
            log.info(f"[SEND_BLOCKED] User {user_id} blocked or deleted chat. Marking as blocked.")
            await _mark_user_as_blocked(user_id)
            return
        log.error(f"BadRequest copying message to {user_id}: {e}")
        raise
    except RetryAfter as e:
        log.warning(f"Telegram Rate Limit (RetryAfter {e.retry_after}s) for {user_id}")
        raise RateLimitExceeded("telegram retry after")
    except Exception as e:
        error_msg = str(e).lower()

        # Если ошибка соединения - ретраим
        if "connect call failed" in error_msg or "cannot connect" in error_msg:
            log.warning(f"Connection failed for {user_id}, returning to Dramatiq queue: {e}")
            raise

        # Если это Read Timeout - НЕ РЕТРАИМ!
        if isinstance(e, (asyncio.TimeoutError, TimeoutError)) or "timeout" in error_msg:
            log.error(f"Read Timeout for {user_id}. Message likely delivered. Skipping retry to avoid duplicates.")
            return

        log.error(f"[COPY_FAIL] Unknown error copying message to {user_id}: {e}")
        raise


_MEDIA_SEND_METHODS = {
    "photo": "send_photo",
    "video": "send_video",
    "animation": "send_animation",
    "document": "send_document",
    "audio": "send_audio",
    "voice": "send_voice",
    "video_note": "send_video_note",
    "sticker": "send_sticker",
}
_MEDIA_NO_CAPTION_KINDS = {"sticker", "video_note"}


async def _send_media(
    user_id: int,
    kind: str,
    file_id: str,
    caption: str = "",
    followup_text: str = "",
    reply_markup_json: str | None = None,
) -> None:
    """Отправка медиа с HTML-подписью и опциональным вторым сообщением при длинной подписи."""
    method_name = _MEDIA_SEND_METHODS.get(kind)
    if not method_name:
        raise ValueError(f"Unsupported broadcast media kind: {kind}")
    try:
        bot = await get_worker_bot()
        method = getattr(bot, method_name)
        markup = None
        if reply_markup_json:
            from aiogram.types import InlineKeyboardMarkup

            markup = InlineKeyboardMarkup.model_validate_json(reply_markup_json)

        kwargs: Dict[str, Any] = {}
        if caption and kind not in _MEDIA_NO_CAPTION_KINDS:
            kwargs["caption"] = caption
            kwargs["parse_mode"] = "HTML"
        if markup and not followup_text:
            kwargs["reply_markup"] = markup

        async with rate_limiter:
            await method(user_id, file_id, **kwargs)
            if followup_text:
                await bot.send_message(
                    user_id,
                    followup_text,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )
        log.info(f"[SEND_OK] Медиа ({kind}) отправлено пользователю {user_id}")
        return
    except TelegramForbiddenError:
        log.info(f"User {user_id} blocked the bot. Marking as blocked.")
        await _mark_user_as_blocked(user_id)
        return
    except TelegramBadRequest as e:
        if "bot was blocked by the user" in str(e).lower() or "chat not found" in str(e).lower():
            log.info(f"[SEND_BLOCKED] User {user_id} blocked or deleted chat. Marking as blocked.")
            await _mark_user_as_blocked(user_id)
            return
        log.error(f"BadRequest sending media to {user_id}: {e}")
        raise
    except RetryAfter as e:
        log.warning(f"Telegram Rate Limit (RetryAfter {e.retry_after}s) for {user_id}")
        raise RateLimitExceeded("telegram retry after")
    except Exception as e:
        error_msg = str(e).lower()
        if "connect call failed" in error_msg or "cannot connect" in error_msg:
            log.warning(f"Connection failed for {user_id}, returning to Dramatiq queue: {e}")
            raise
        if isinstance(e, (asyncio.TimeoutError, TimeoutError)) or "timeout" in error_msg:
            log.error(f"Read Timeout for {user_id}. Message likely delivered. Skipping retry to avoid duplicates.")
            return
        log.error(f"[SEND_FAIL] Unknown error sending media to {user_id}: {e}")
        raise


def build_input_media_group(items: list[dict[str, str]], caption: str = "") -> list[Any]:
    """Собирает список InputMedia* для send_media_group (HTML-подпись крепится к первому элементу)."""
    from aiogram.types import InputMediaAudio, InputMediaDocument, InputMediaPhoto, InputMediaVideo

    media_cls_map: dict[str, Any] = {
        "photo": InputMediaPhoto,
        "video": InputMediaVideo,
        "document": InputMediaDocument,
        "audio": InputMediaAudio,
    }
    media: list[Any] = []
    for idx, item in enumerate(items[:10]):
        kind = item.get("kind", "")
        file_id = item.get("file_id", "")
        cls = media_cls_map.get(kind)
        if not cls or not file_id:
            raise ValueError(f"Unsupported media_group item: {kind}")
        kwargs: Dict[str, Any] = {"media": file_id}
        if idx == 0 and caption:
            kwargs["caption"] = caption
            kwargs["parse_mode"] = "HTML"
        media.append(cls(**kwargs))
    if not media:
        raise ValueError("media_group items must not be empty")
    return media


async def _send_media_group(
    user_id: int,
    items: list[dict[str, str]],
    caption: str = "",
    followup_text: str = "",
    reply_markup_json: str | None = None,
) -> None:
    """Отправка альбома (media_group) с HTML-подписью и опциональным текстом/кнопкой следом."""
    media = build_input_media_group(items, caption=caption)
    try:
        bot = await get_worker_bot()
        markup = None
        if reply_markup_json:
            from aiogram.types import InlineKeyboardMarkup

            markup = InlineKeyboardMarkup.model_validate_json(reply_markup_json)

        async with rate_limiter:
            await bot.send_media_group(user_id, media=media)
            if followup_text:
                await bot.send_message(
                    user_id,
                    followup_text,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )
        log.info(f"[SEND_OK] Альбом ({len(media)} медиа) отправлен пользователю {user_id}")
        return
    except TelegramForbiddenError:
        log.info(f"User {user_id} blocked the bot. Marking as blocked.")
        await _mark_user_as_blocked(user_id)
        return
    except TelegramBadRequest as e:
        if "bot was blocked by the user" in str(e).lower() or "chat not found" in str(e).lower():
            log.info(f"[SEND_BLOCKED] User {user_id} blocked or deleted chat. Marking as blocked.")
            await _mark_user_as_blocked(user_id)
            return
        log.error(f"BadRequest sending media group to {user_id}: {e}")
        raise
    except RetryAfter as e:
        log.warning(f"Telegram Rate Limit (RetryAfter {e.retry_after}s) for {user_id}")
        raise RateLimitExceeded("telegram retry after")
    except Exception as e:
        error_msg = str(e).lower()
        if "connect call failed" in error_msg or "cannot connect" in error_msg:
            log.warning(f"Connection failed for {user_id}, returning to Dramatiq queue: {e}")
            raise
        if isinstance(e, (asyncio.TimeoutError, TimeoutError)) or "timeout" in error_msg:
            log.error(f"Read Timeout for {user_id}. Message likely delivered. Skipping retry to avoid duplicates.")
            return
        log.error(f"[SEND_FAIL] Unknown error sending media group to {user_id}: {e}")
        raise


@dramatiq.actor(
    queue_name="high_priority", max_retries=5, min_backoff=1000, time_limit=900000
)  # 15 мин (достаточно для сетевых задержек)
def send_message_task(user_id: int, text: str, reply_markup_json: str | None = None) -> None:
    run_async(_send_message(user_id, text, reply_markup_json=reply_markup_json))


@dramatiq.actor(queue_name="high_priority", max_retries=5, min_backoff=1000, time_limit=300000)  # 5 мин
def copy_message_task(user_id: int, from_chat_id: int, message_id: int) -> None:
    run_async(_copy_message(user_id, from_chat_id, message_id))


@dramatiq.actor(queue_name="high_priority", max_retries=5, min_backoff=1000, time_limit=300000)
def send_media_task(
    user_id: int,
    kind: str,
    file_id: str,
    caption: str = "",
    followup_text: str = "",
    reply_markup_json: str | None = None,
) -> None:
    run_async(
        _send_media(
            user_id,
            kind,
            file_id,
            caption,
            followup_text=followup_text,
            reply_markup_json=reply_markup_json,
        )
    )


@dramatiq.actor(queue_name="high_priority", max_retries=5, min_backoff=1000, time_limit=300000)
def send_media_group_task(
    user_id: int,
    items: list[dict[str, str]],
    caption: str = "",
    followup_text: str = "",
    reply_markup_json: str | None = None,
) -> None:
    run_async(
        _send_media_group(
            user_id,
            items,
            caption=caption,
            followup_text=followup_text,
            reply_markup_json=reply_markup_json,
        )
    )


_exam_card_locks: Dict[str, asyncio.Lock] = {}
_exam_card_locks_loop: asyncio.AbstractEventLoop | None = None


def _get_exam_card_lock(cache_key: str) -> asyncio.Lock:
    """Возвращает per-key asyncio.Lock для текущего event loop."""
    global _exam_card_locks_loop
    loop = asyncio.get_running_loop()
    if _exam_card_locks_loop is not loop:
        _exam_card_locks.clear()
        _exam_card_locks_loop = loop
    lock = _exam_card_locks.get(cache_key)
    if lock is None:
        lock = asyncio.Lock()
        _exam_card_locks[cache_key] = lock
    return lock


async def _ensure_exam_card_file(
    group: str,
    entry: Dict[str, Any],
    safe_theme: str,
    safe_lang: str,
    cache_key: str,
) -> Path | None:
    """Рендерит и сжимает карточку экзаменов (при отсутствии готового файла в кэше)."""
    import uuid

    from bot.utils.image_compression import get_telegram_safe_image_path
    from core.image_cache_manager import sanitize_cache_key
    from core.image_generator import generate_exam_schedule_image

    gen_dir = (MEDIA_PATH / "generated").resolve()
    gen_dir.mkdir(parents=True, exist_ok=True)
    safe_key = sanitize_cache_key(cache_key)
    raw_path = (gen_dir / f"{safe_key}.png").resolve()
    async with _get_exam_card_lock(safe_key):
        if not raw_path.exists() or raw_path.stat().st_size == 0:
            tmp_path = (gen_dir / f"{safe_key}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp.png").resolve()
            try:
                ok = await generate_exam_schedule_image(
                    group=group,
                    group_entry=entry,
                    output_path=str(tmp_path),
                    user_theme=safe_theme,
                    lang=safe_lang,
                )
                if ok and tmp_path.exists() and tmp_path.stat().st_size > 0:
                    os.replace(tmp_path, raw_path)
                else:
                    return None
            finally:
                tmp_path.unlink(missing_ok=True)
        return Path(get_telegram_safe_image_path(str(raw_path)))


async def _deliver_exam_photo(
    bot: Bot,
    user_id: int,
    photo: str | FSInputFile,
    photo_kwargs: Dict[str, Any],
    followup_text: str,
    markup: InlineKeyboardMarkup | None,
) -> tuple[str, Any]:
    """Отправляет фото расписания экзаменов с обработкой лимитов и блокировок Telegram."""
    try:
        async with rate_limiter:
            msg = await bot.send_photo(user_id, photo, **photo_kwargs)
            if followup_text:
                await bot.send_message(
                    user_id,
                    followup_text,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )
        return "ok", msg
    except TelegramForbiddenError:
        await _mark_user_as_blocked(user_id)
        return "blocked", None
    except TelegramBadRequest as exc:
        err_low = str(exc).lower()
        if "bot was blocked by the user" in err_low or "chat not found" in err_low:
            await _mark_user_as_blocked(user_id)
            return "blocked", None
        return "bad_request", exc
    except RetryAfter:
        raise RateLimitExceeded("telegram retry after")
    except Exception as exc:
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in str(exc).lower():
            log.error(f"Read Timeout sending exam card to {user_id}. Skipping retry.")
            return "timeout", None
        raise


_worker_tm_cache: tuple[float, Any] | None = None
_worker_tm_lock: asyncio.Lock | None = None
_worker_tm_lock_loop: asyncio.AbstractEventLoop | None = None
_WORKER_TM_TTL_SEC: float = 300.0
_BROADCAST_DEDUP_TTL_SEC: int = 86400


def _get_worker_tm_lock() -> asyncio.Lock:
    """Возвращает asyncio.Lock для кэша TimetableManager в текущем event loop."""
    global _worker_tm_lock, _worker_tm_lock_loop
    loop = asyncio.get_running_loop()
    if _worker_tm_lock is None or _worker_tm_lock_loop is not loop:
        _worker_tm_lock = asyncio.Lock()
        _worker_tm_lock_loop = loop
    return _worker_tm_lock


def _reset_worker_timetable_cache() -> None:
    """Сбрасывает процессный кэш TimetableManager воркера."""
    global _worker_tm_cache
    _worker_tm_cache = None


async def _get_worker_timetable_manager(redis_client: Any) -> Any:
    """Возвращает кэшированный TimetableManager (TTL 5 мин) с single-flight блокировкой."""
    global _worker_tm_cache
    from core.manager import TimetableManager

    now = time.monotonic()
    cached = _worker_tm_cache
    if cached is not None and (now - cached[0]) < _WORKER_TM_TTL_SEC:
        return cached[1]

    async with _get_worker_tm_lock():
        now = time.monotonic()
        cached = _worker_tm_cache
        if cached is not None and (now - cached[0]) < _WORKER_TM_TTL_SEC:
            return cached[1]
        tm = await TimetableManager.create(redis_client, update_fallback=False)
        if tm is not None:
            _worker_tm_cache = (time.monotonic(), tm)
        return tm


def _broadcast_dedup_key(broadcast_id: str, user_id: int) -> str:
    from core.image_cache_manager import sanitize_cache_key

    return f"broadcast:dedup:{sanitize_cache_key(broadcast_id.replace(':', '_'))}:{user_id}"


async def _claim_broadcast_dedup(redis_client: Any, broadcast_id: str | None, user_id: int) -> bool:
    """Атомарно резервирует отправку (SET NX EX). Возвращает False, если задача уже обрабатывалась."""
    if not broadcast_id:
        return True
    key = _broadcast_dedup_key(broadcast_id, user_id)
    try:
        claimed = await redis_client.set(key, "1", nx=True, ex=_BROADCAST_DEDUP_TTL_SEC)
    except Exception as exc:
        log.warning("Broadcast dedup claim failed for %s (%s): %s", user_id, broadcast_id, exc)
        return True
    if not claimed:
        log.info("[BROADCAST_DEDUP_SKIP] Duplicate broadcast %s skipped for user %s", broadcast_id, user_id)
        return False
    return True


async def _release_broadcast_dedup(redis_client: Any, broadcast_id: str | None, user_id: int) -> None:
    """Снимает бронь при ретраябельной ошибке до доставки, чтобы Dramatiq смог повторить задачу."""
    if not broadcast_id:
        return
    key = _broadcast_dedup_key(broadcast_id, user_id)
    try:
        await redis_client.delete(key)
    except Exception as exc:
        log.warning("Broadcast dedup release failed for %s (%s): %s", user_id, broadcast_id, exc)


async def _send_exam_card(
    user_id: int,
    group: str,
    user_theme: str = "standard",
    lang: str = "ru",
    for_broadcast: bool = True,
    reply_markup_json: str | None = None,
    broadcast_id: str | None = None,
) -> None:
    """Отправляет персональную карточку экзаменов в теме пользователя (с Redis кэшем file_id)."""
    import html as html_lib
    import re

    from core.bot_identity import is_shareable_group
    from core.exam_schedule import build_exam_share_url, compute_exams_hash, format_group_exam_schedule, load_exam_schedule
    from core.i18n import i18n
    from core.image_cache_manager import sanitize_group_key
    from core.themes import get_theme_meta

    r = get_redis_client(decode_responses=True)
    try:
        if not await _claim_broadcast_dedup(r, broadcast_id, user_id):
            return
        try:
            exam_data = await load_exam_schedule(r)
            group_up = str(group or "").strip().upper()
            entry = ((exam_data or {}).get("groups") or {}).get(group_up)
            if not entry or not entry.get("exams"):
                log.info(f"No exams found for group {group_up}, skipping exam card for {user_id}")
                return

            safe_lang = lang if lang in ("ru", "en", "zh") else "ru"
            safe_theme = get_theme_meta(user_theme).id
            caption = format_group_exam_schedule(group_up, entry, lang=safe_lang, for_broadcast=for_broadcast)

            markup: InlineKeyboardMarkup | None = None
            if reply_markup_json:
                markup = InlineKeyboardMarkup.model_validate_json(reply_markup_json)
            elif is_shareable_group(group_up):
                markup = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=i18n.get("btn_share_group", lang=safe_lang),
                                url=build_exam_share_url(group_up, lang=safe_lang),
                            )
                        ]
                    ]
                )
            markup_dump = markup.model_dump_json() if markup else None

            plain_len = len(html_lib.unescape(re.sub(r"<[^>]+>", "", caption)))
            photo_caption = caption if plain_len <= 1024 else None
            followup_text = "" if photo_caption else caption

            photo_kwargs: Dict[str, Any] = {}
            if photo_caption:
                photo_kwargs["caption"] = photo_caption
                photo_kwargs["parse_mode"] = "HTML"
            if markup and not followup_text:
                photo_kwargs["reply_markup"] = markup

            exams_hash = compute_exams_hash(entry)
            cache_key = f"EXAMS_{sanitize_group_key(group_up)}_{safe_theme}_{safe_lang}_{exams_hash}"
            file_id_key = f"exam_card_file_id:{cache_key}"

            bot = await get_worker_bot()
            try:
                cached_file_id = await r.get(file_id_key)
            except Exception:
                cached_file_id = None

            if cached_file_id:
                status, _ = await _deliver_exam_photo(bot, user_id, str(cached_file_id), photo_kwargs, followup_text, markup)
                if status in {"ok", "blocked", "timeout"}:
                    return
                try:
                    await r.delete(file_id_key)
                except Exception:
                    pass

            try:
                send_path = await _ensure_exam_card_file(group_up, entry, safe_theme, safe_lang, cache_key)
            except Exception as exc:
                log.warning(f"Exam card generation error for {group_up}: {exc}")
                send_path = None

            if send_path is None:
                await _send_message(user_id, caption, reply_markup_json=markup_dump)
                return

            status, msg = await _deliver_exam_photo(bot, user_id, FSInputFile(send_path), photo_kwargs, followup_text, markup)
            if status == "bad_request":
                raise msg
            if status == "ok":
                photos = getattr(msg, "photo", None) or []
                if photos:
                    try:
                        await r.set(file_id_key, photos[-1].file_id, ex=14 * 86400)
                    except Exception:
                        pass
        except Exception:
            await _release_broadcast_dedup(r, broadcast_id, user_id)
            raise
    finally:
        try:
            aclose = getattr(r, "aclose", None)
            if aclose and asyncio.iscoroutinefunction(aclose):
                await aclose()
        except Exception:
            pass


@dramatiq.actor(queue_name="high_priority", max_retries=5, min_backoff=1000, time_limit=300000)
def send_exam_card_task(
    user_id: int,
    group: str,
    user_theme: str = "standard",
    lang: str = "ru",
    for_broadcast: bool = True,
    reply_markup_json: str | None = None,
    broadcast_id: str | None = None,
) -> None:
    run_async(
        _send_exam_card(
            user_id,
            group,
            user_theme=user_theme,
            lang=lang,
            for_broadcast=for_broadcast,
            reply_markup_json=reply_markup_json,
            broadcast_id=broadcast_id,
        )
    )


async def _ensure_wrapped_card_file(
    group: str,
    stats: Dict[str, Any],
    safe_theme: str,
    safe_lang: str,
    cache_key: str,
) -> Path | None:
    """Рендерит и сжимает карточку Voenmeh Wrapped (при отсутствии готового файла в кэше)."""
    import uuid

    from bot.utils.image_compression import get_telegram_safe_image_path
    from core.image_cache_manager import sanitize_cache_key
    from core.image_generator import generate_wrapped_image

    gen_dir = (MEDIA_PATH / "generated").resolve()
    gen_dir.mkdir(parents=True, exist_ok=True)
    safe_key = sanitize_cache_key(cache_key)
    raw_path = (gen_dir / f"{safe_key}.png").resolve()
    async with _get_exam_card_lock(safe_key):
        if not raw_path.exists() or raw_path.stat().st_size == 0:
            tmp_path = (gen_dir / f"{safe_key}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp.png").resolve()
            try:
                ok = await generate_wrapped_image(
                    stats=stats,
                    output_path=str(tmp_path),
                    user_theme=safe_theme,
                    lang=safe_lang,
                )
                if ok and tmp_path.exists() and tmp_path.stat().st_size > 0:
                    os.replace(tmp_path, raw_path)
                else:
                    return None
            finally:
                tmp_path.unlink(missing_ok=True)
        return Path(get_telegram_safe_image_path(str(raw_path)))


async def _send_wrapped_card(
    user_id: int,
    group: str,
    user_theme: str = "standard",
    lang: str = "ru",
    group_users_count: int = 0,
    group_rank: int = 0,
    passed_exams_count: int = 0,
    days_in_bot: int = 0,
    theme_share_pct: float = 0.0,
    broadcast_id: str | None = None,
) -> None:
    """Отправляет карточку Voenmeh Wrapped в теме пользователя (с кэшем file_id)."""
    from core.bot_identity import build_wrapped_share_url
    from core.exam_schedule import load_exam_schedule
    from core.i18n import i18n
    from core.image_cache_manager import sanitize_group_key
    from core.themes import get_theme_meta
    from core.wrapped import compute_wrapped_hash, compute_wrapped_stats, format_wrapped_caption

    r = get_redis_client(decode_responses=False)
    try:
        if not await _claim_broadcast_dedup(r, broadcast_id, user_id):
            return
        try:
            tm = await _get_worker_timetable_manager(r)
            group_up = str(group or "").strip().upper()
            group_schedule = (tm._schedules or {}).get(group_up) if tm else None
            if not group_schedule:
                log.info(f"No schedule found for wrapped {group_up}, skipping for {user_id}")
                return

            exam_data = await load_exam_schedule(r)
            exam_entry = ((exam_data or {}).get("groups") or {}).get(group_up)
            stats = compute_wrapped_stats(
                group_up,
                group_schedule,
                exam_entry,
                all_schedules=tm._schedules if tm else None,
                group_users_count=group_users_count,
                group_rank=group_rank,
                passed_exams_count=passed_exams_count,
            )
            safe_lang = lang if lang in ("ru", "en", "zh") else "ru"
            theme_meta = get_theme_meta(user_theme)
            safe_theme = theme_meta.id
            theme_label = i18n.get(theme_meta.name_key, lang=safe_lang)
            caption = format_wrapped_caption(
                stats,
                lang=safe_lang,
                days_in_bot=days_in_bot,
                theme_name=theme_label,
                theme_share_pct=theme_share_pct,
            )
            w_hash = compute_wrapped_hash(stats)

            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=i18n.get("btn_share_wrapped", lang=safe_lang),
                            url=build_wrapped_share_url(group_up, lang=safe_lang),
                        ),
                        InlineKeyboardButton(
                            text=i18n.get("btn_inline_share", lang=safe_lang),
                            switch_inline_query=group_up,
                        ),
                    ]
                ]
            )
            photo_kwargs: Dict[str, Any] = {
                "caption": caption,
                "parse_mode": "HTML",
                "reply_markup": markup,
            }
            cache_key = f"WRAPPED_{sanitize_group_key(group_up)}_{safe_theme}_{safe_lang}_{w_hash}"
            file_id_key = f"wrapped:file_id:v2:{cache_key}"

            bot = await get_worker_bot()
            try:
                cached_file_id = await r.get(file_id_key)
            except Exception:
                cached_file_id = None

            if cached_file_id:
                cached_fid = cached_file_id.decode("utf-8") if isinstance(cached_file_id, bytes) else str(cached_file_id)
                status, _ = await _deliver_exam_photo(bot, user_id, cached_fid, photo_kwargs, "", markup)
                if status in {"ok", "blocked", "timeout"}:
                    return
                try:
                    await r.delete(file_id_key)
                except Exception:
                    pass

            try:
                send_path = await _ensure_wrapped_card_file(group_up, stats, safe_theme, safe_lang, cache_key)
            except Exception as exc:
                log.warning(f"Wrapped card generation error for {group_up}: {exc}")
                send_path = None

            if send_path is None:
                await _send_message(user_id, caption, reply_markup_json=markup.model_dump_json())
                return

            status, msg = await _deliver_exam_photo(bot, user_id, FSInputFile(send_path), photo_kwargs, "", markup)
            if status == "bad_request":
                raise msg
            if status == "ok":
                photos = getattr(msg, "photo", None) or []
                if photos:
                    try:
                        await r.set(file_id_key, photos[-1].file_id, ex=14 * 86400)
                    except Exception:
                        pass
        except Exception:
            await _release_broadcast_dedup(r, broadcast_id, user_id)
            raise
    finally:
        try:
            aclose = getattr(r, "aclose", None)
            if aclose and asyncio.iscoroutinefunction(aclose):
                await aclose()
        except Exception:
            pass


@dramatiq.actor(queue_name="high_priority", max_retries=3, min_backoff=2000, time_limit=300000)
def send_wrapped_card_task(
    user_id: int,
    group: str,
    user_theme: str = "standard",
    lang: str = "ru",
    group_users_count: int = 0,
    group_rank: int = 0,
    passed_exams_count: int = 0,
    days_in_bot: int = 0,
    theme_share_pct: float = 0.0,
    broadcast_id: str | None = None,
) -> None:
    run_async(
        _send_wrapped_card(
            user_id,
            group,
            user_theme=user_theme,
            lang=lang,
            group_users_count=group_users_count,
            group_rank=group_rank,
            passed_exams_count=passed_exams_count,
            days_in_bot=days_in_bot,
            theme_share_pct=theme_share_pct,
            broadcast_id=broadcast_id,
        )
    )


@dramatiq.actor(
    queue_name="medium_priority", max_retries=5, min_backoff=1000, time_limit=600000
)  # 10 мин (больше на случай задержек сети)
def send_lesson_reminder_task(
    user_id: int,
    lesson: Dict[str, Any] | None,
    reminder_type: str,
    break_duration: int | None,
    reminder_time_minutes: int | None = None,
    lang: str = "ru",
) -> None:
    async def _inner():
        try:
            text_to_send = generate_reminder_text(lesson, reminder_type, break_duration, reminder_time_minutes, lang)
            if text_to_send:
                await _send_message(user_id, text_to_send)
        except Exception as e:
            log.error(f"Dramatiq task send_lesson_reminder_task FAILED to prepare reminder for {user_id}: {e}")

    run_async(_inner())


# Семафор для ограничения количества одновременных задач генерации изображений
# Используем threading.Semaphore вместо asyncio.Semaphore для работы в разных event loop'ах Dramatiq
_generation_semaphore = threading.Semaphore(int(os.getenv("IMAGE_GENERATION_SEMAPHORE", "4")))  # Оптимизировано для 4 ядер


@dramatiq.actor(
    queue_name="high_priority", max_retries=3, min_backoff=2000, time_limit=1200000
)  # 20 мин (для генерации изображений, особенно при нагрузке)
def generate_week_image_task(
    cache_key: str,
    week_schedule: Dict[str, Any],
    week_name: str,
    group: str,
    week_key: str,
    user_id: int | None = None,
    placeholder_msg_id: int | None = None,
    final_caption: str | None = None,
    lang: str = "ru",
    user_theme: str | None = None,
) -> None:
    # CRITICAL: Acquire semaphore in the Dramatiq thread to avoid blocking the background loop
    with _generation_semaphore:

        async def _inner():
            is_auto_generation = user_id is None
            log.info(
                f"🎨 [{'АВТО' if is_auto_generation else 'USER'}] Генерация изображения для {cache_key} (семафор получен)"
            )

            try:
                redis_client = get_redis_client(decode_responses=False)
                cache_manager = ImageCacheManager(redis_client, cache_ttl_hours=192)
                # Создаём бота в текущем лупе только если он действительно понадобится
                bot_for_images: Bot | None = None
                if not is_auto_generation:
                    assert BOT_TOKEN is not None
                    bot_for_images = attach_custom_emoji_middleware(
                        Bot(
                            token=BOT_TOKEN,
                            default=DefaultBotProperties(parse_mode="HTML"),
                            session=AiohttpSession(timeout=20.0),
                        )
                    )
                image_service = ImageService(cache_manager, bot_for_images)

                # week_key now passed explicitly

                if is_auto_generation:
                    success, _ = await image_service._generate_and_cache_image(
                        cache_key,
                        week_schedule,
                        week_name,
                        group,
                        generated_by="mass",
                        user_theme=user_theme,
                        exec_locally=True,
                    )
                    if success:
                        log.info(f"✅ [АВТО] Изображение {cache_key} успешно сгенерировано и сохранено в кэш")
                    else:
                        log.error(f"❌ [АВТО] Не удалось сгенерировать изображение {cache_key}")
                else:
                    # Используем контекстный менеджер для корректного закрытия сессии бота
                    assert bot_for_images is not None
                    async with bot_for_images:
                        # Вычисляем тему пользователя. В этой ветке user_id всегда задан,
                        # т.к. авто-генерация обрабатывается выше.
                        resolved_theme = user_theme
                        assert user_id is not None
                        if resolved_theme is None:
                            db_url = os.getenv("DATABASE_URL")
                            if db_url:
                                udm = UserDataManager(db_url=db_url, redis_url=redis_url)
                                try:
                                    resolved_theme = await udm.get_user_theme(user_id)
                                except Exception:
                                    resolved_theme = None
                                finally:
                                    try:
                                        if hasattr(udm, "close"):
                                            await udm.close()
                                        else:
                                            await udm.engine.dispose()
                                    except Exception:
                                        pass
                        success, _ = await image_service.get_or_generate_week_image(
                            group=group,
                            week_key=week_key,
                            week_name=week_name,
                            week_schedule=week_schedule,
                            user_id=user_id,
                            user_theme=resolved_theme,
                            placeholder_msg_id=placeholder_msg_id,
                            final_caption=final_caption,
                            lang=lang,
                            exec_locally=True,
                        )
                    if not success and user_id:
                        await _send_error_message(user_id, "Не удалось сгенерировать изображение")
            except Exception as e:
                log.error(f"❌ generate_week_image_task failed: {e}")
                if not is_auto_generation and user_id:
                    await _send_error_message(user_id, "Произошла ошибка при генерации")
            finally:
                if "redis_client" in locals():
                    try:
                        aclose = getattr(redis_client, "aclose", None)
                        if aclose and asyncio.iscoroutinefunction(aclose):
                            await aclose()
                    except Exception:
                        pass

        run_async(_inner())


async def _send_error_message(user_id: int, error_text: str) -> None:
    """Отправляет сообщение об ошибке пользователю."""
    try:
        error_message = f"❌ {error_text}\n\nПопробуйте позже или обратитесь к администратору."
        await _send_message(user_id, error_message)
        log.info(f"⚠️ Отправлено сообщение об ошибке пользователю {user_id}")
    except Exception as e:
        log.error(f"❌ Не удалось отправить сообщение об ошибке пользователю {user_id}: {e}")


@dramatiq.actor(
    queue_name="high_priority", max_retries=3, min_backoff=1500, time_limit=300000
)  # 5 мин (для проверки подписки и отправки сообщений)
def check_theme_subscription_task(user_id: int, callback_data: Optional[str] = None) -> None:
    """
    Проверяет подписку пользователя на канал для доступа к темам.
    Кэширует результат проверки на 6 часов для подписанных, на 1 минуту для неподписанных.
    """

    async def _inner():
        r = None
        try:
            r = get_redis_client(decode_responses=True)
            bot = _create_bot_with_timeout()
            async with bot:
                is_subscribed = False
                cache_key = f"theme_sub_status:{user_id}"
                try:
                    cached = await r.get(cache_key)
                    if cached is not None:
                        is_subscribed = cached == "1"
                    else:
                        if SUBSCRIPTION_CHANNEL:
                            try:
                                member = await bot.get_chat_member(SUBSCRIPTION_CHANNEL, user_id)
                                status = getattr(member, "status", None)
                                is_subscribed = status in (
                                    "member",
                                    "administrator",
                                    "creator",
                                )
                            except Exception:
                                is_subscribed = False
                        await r.set(
                            cache_key,
                            "1" if is_subscribed else "0",
                            ex=21600 if is_subscribed else 60,
                        )
                except Exception:
                    pass

                if not is_subscribed and SUBSCRIPTION_CHANNEL:
                    # Корректно формируем ссылку на канал
                    channel_link = SUBSCRIPTION_CHANNEL
                    if channel_link.startswith("@"):
                        channel_link = f"https://t.me/{channel_link[1:]}"
                    elif channel_link.startswith("-"):
                        # Для каналов с числовым ID
                        channel_link = f"tg://resolve?domain={channel_link}"
                    elif not channel_link.startswith("http"):
                        # Для обыных имен каналов
                        channel_link = f"https://t.me/{channel_link}"

                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[[InlineKeyboardButton(text="🔔 Подписаться", url=channel_link)]]
                    )

                    message_text = (
                        "🎨 <b>Доступ к персональным темам</b>\n\n"
                        "Выберите уникальную тему для вашего расписания:\n\n"
                        "🎨 <b>Стандартная</b> - красная для нечётных, фиолетовая для чётных недель\n"
                        "☀️ <b>Светлая</b> - бирюзовая тема с кремовыми карточками\n"
                        "🌙 <b>Тёмная</b> - тёмная тема с фиолетовыми акцентами\n"
                        "📜 <b>Классическая</b> - тёмно-синяя тема с белыми карточками\n"
                        "☕ <b>Кофейная</b> - коричнево-золотая тема с кремовыми карточками\n\n"
                        "<i>Доступно только по подписке на канал разработки</i>"
                    )

                    await bot.send_message(user_id, message_text, reply_markup=kb)
                else:
                    # Пользователь подписан, отправляем уведомление об успехе
                    if callback_data:
                        await bot.answer_callback_query(callback_data, "✅ Доступ к темам подтверждён!")
                    # Отправляем сообщение с уведомлением и переключаем в нужное состояние
                    await bot.send_message(
                        user_id,
                        "✅ <b>Подписка подтверждена!</b>\n\n"
                        "Теперь вам доступны персональные темы оформления:\n\n"
                        "🎨 <b>Стандартная</b> - красная для нечётных, фиолетовая для чётных недель\n"
                        "☀️ <b>Светлая</b> - бирюзовая тема с кремовыми карточками\n"
                        "🌙 <b>Тёмная</b> - тёмная тема с фиолетовыми акцентами\n"
                        "📜 <b>Классическая</b> - тёмно-синяя тема с белыми карточками\n"
                        "☕ <b>Кофейная</b> - коричнево-золотая тема с кремовыми карточками\n\n"
                        "Выберите тему в настройках → 🎨 Тема",
                        parse_mode="HTML",
                    )

        except Exception as e:
            log.error(f"❌ check_theme_subscription_task failed: {e}")
        finally:
            if r is not None:
                try:
                    await r.aclose()
                except Exception:
                    pass

    run_async(_inner())


@dramatiq.actor(
    queue_name="high_priority", max_retries=3, min_backoff=1500, time_limit=600000
)  # 10 мин (для отправки изображения + проверка)
def send_week_original_if_subscribed_task(user_id: int, cache_key: str) -> None:
    async def _inner():
        r = None
        try:
            r = get_redis_client(decode_responses=True)
            bot = _create_bot_with_timeout()
            async with bot:
                # ... (subscription check logic remains the same) ...

                # Check subscription status
                is_subscribed = False
                status_cache_key = f"sub_status:{user_id}"
                try:
                    cached = await r.get(status_cache_key)
                    if cached is not None:
                        is_subscribed = cached == "1"
                    else:
                        if SUBSCRIPTION_CHANNEL:
                            try:
                                member = await bot.get_chat_member(SUBSCRIPTION_CHANNEL, user_id)
                                status = getattr(member, "status", None)
                                is_subscribed = status in ("member", "administrator", "creator")
                            except Exception:
                                is_subscribed = False
                        await r.set(status_cache_key, "1" if is_subscribed else "0", ex=21600 if is_subscribed else 60)
                except Exception:
                    pass

                if not is_subscribed and SUBSCRIPTION_CHANNEL:
                    # (skip channel link generation for brevity in thought, but keep it in implementation)
                    channel_link = SUBSCRIPTION_CHANNEL
                    if channel_link.startswith("@"):
                        channel_link = f"https://t.me/{channel_link[1:]}"
                    elif channel_link.startswith("-"):
                        channel_link = f"tg://resolve?domain={channel_link}"
                    elif not channel_link.startswith("http"):
                        channel_link = f"https://t.me/{channel_link}"
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[[InlineKeyboardButton(text="🔔 Подписаться", url=channel_link)]]
                    )
                    await bot.send_message(user_id, "Доступ к полному качеству по подписке на канал.", reply_markup=kb)
                    return

                # Use sanitized cache_key with path containment check (path traversal defense)
                from core.image_cache_manager import sanitize_cache_key

                safe_key = sanitize_cache_key(cache_key)
                gen_dir = (MEDIA_PATH / "generated").resolve()
                file_path = (MEDIA_PATH / "generated" / f"{safe_key}.png").resolve()
                if not file_path.is_relative_to(gen_dir) or not file_path.exists():
                    return
                # Добавляем имя файла и подпись для красоты и надежности
                doc_file = FSInputFile(file_path, filename=f"Schedule_{safe_key}.png")
                await bot.send_document(user_id, document=doc_file, caption="📄 Оригинал расписания (полное качество)")
        except Exception as e:
            log.error(f"send_week_original_if_subscribed_task failed: {e}")
        finally:
            if r is not None:
                try:
                    await r.aclose()
                except Exception:
                    pass

    run_async(_inner())
