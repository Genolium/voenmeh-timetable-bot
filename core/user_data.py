import hashlib
import json
import logging
from datetime import datetime, timedelta
from functools import wraps
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, TypeVar, cast

from redis.asyncio.client import Redis
from sqlalchemy import case, event, func, or_, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core.config import MOSCOW_TZ
from core.db import User
from core.event_tracker import get_daily_active_from_events, sanitize_acq_source
from core.themes import DEFAULT_THEME, get_all_theme_ids, is_valid_theme
from core.time_utils import now_msk_naive

logger = logging.getLogger(__name__)
T = TypeVar("T")


def cached(ttl: int = 3600) -> Callable:
    """
    Декоратор для кэширования результатов асинхронных функций в Redis.

    Args:
        ttl: Время жизни кэша в секундах (по умолчанию 1 час)

    Returns:
        Декоратор для кэширования
    """

    def decorator(func: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
        @wraps(func)
        async def wrapper(self: "UserDataManager", *args: Any, **kwargs: Any) -> T:
            # Создаем детерминированный ключ кэша
            cache_key = self._get_cache_key(func.__name__, *args, **kwargs)

            # Получаем Redis клиент
            redis_client: Redis = await self._get_redis_client()

            try:
                # Проверяем кэш
                cached_data = await redis_client.get(cache_key)
                if cached_data:
                    logger.debug(f"Cache hit for {func.__name__}")
                    decoded = cached_data.decode("utf-8") if isinstance(cached_data, bytes) else cached_data
                    return cast(T, json.loads(decoded))
                else:
                    logger.debug(f"Cache miss for {func.__name__}")
            except Exception as e:
                logger.warning(f"Redis cache error in {func.__name__}: {e}")

            # Выполняем оригинальную функцию
            result: T = await func(self, *args, **kwargs)

            # Сохраняем результат в кэш
            try:
                await redis_client.setex(cache_key, ttl, json.dumps(result, default=str, ensure_ascii=False))
                logger.debug(f"Cached result for {func.__name__}")
            except Exception as e:
                logger.warning(f"Failed to cache result for {func.__name__}: {e}")

            return result

        return wrapper

    return decorator


class UserDataManager:
    """
    Класс для управления данными пользователей через SQLAlchemy.
    """

    def __init__(self, db_url: str, redis_url: Optional[str] = None) -> None:
        tz_name: str = str(MOSCOW_TZ)

        # Настраиваем пул соединений и часовой пояс на уровне соединения с PostgreSQL
        engine_kwargs: Dict[str, Any] = {}
        try:
            if db_url.startswith("postgresql"):
                engine_kwargs.update(
                    {
                        "pool_size": 10,
                        "max_overflow": 10,
                        "pool_recycle": 1800,
                        "pool_pre_ping": True,
                    }
                )
                if "+asyncpg" in db_url:
                    # Для asyncpg используем server_settings
                    engine_kwargs["connect_args"] = {"server_settings": {"TimeZone": tz_name}}
        except Exception:
            # На всякий случай не блокируем инициализацию
            engine_kwargs = {}

        self.engine = create_async_engine(db_url, **engine_kwargs)

        # Для sync-адаптеров (psycopg2) или если server_settings недоступно
        try:
            if db_url.startswith("postgresql") and "+asyncpg" not in db_url:

                @event.listens_for(self.engine.sync_engine, "connect")
                def _set_timezone(dbapi_connection, connection_record):
                    try:
                        cursor = dbapi_connection.cursor()
                        cursor.execute(f"SET TIME ZONE '{tz_name}'")
                        cursor.close()
                    except Exception:
                        # Не прерываем подключение, если установка TZ не удалась
                        pass

        except Exception:
            pass

        self.async_session_maker = async_sessionmaker(self.engine, expire_on_commit=False)

        # Redis клиент для кэширования
        self._redis_url = redis_url
        self._redis_client: Optional[Redis] = None

    async def init_db(self) -> None:
        """Инициализирует схему.

        В production схема управляется Alembic. Для SQLite (тесты) создаём
        таблицы напрямую, чтобы тестовые сценарии не зависели от миграций.
        """
        import core.db  # noqa: F401 - гарантирует регистрацию всех моделей в Base.metadata
        from core.db.models import Base

        try:
            if "sqlite" in str(self.engine.url):
                async with self.engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                logger.info("✅ Таблицы SQLite успешно инициализированы.")
            else:
                from core.db.migrate import assert_schema_current

                await assert_schema_current(self.engine)
                logger.info("✅ Схема PostgreSQL соответствует последней миграции.")
        except Exception as e:
            logger.error(f"❌ Ошибка инициализации таблиц базы данных: {e}", exc_info=True)
            raise

    async def _get_redis_client(self) -> Redis:
        """Получает Redis клиент, создавая его при необходимости."""
        if self._redis_client is None and self._redis_url:
            self._redis_client = Redis.from_url(self._redis_url)
        elif self._redis_client is None:
            # Fallback: получить из config если URL не передан
            from core.config import get_redis_client

            self._redis_client = get_redis_client()
        return cast(Redis, self._redis_client)

    async def close(self) -> None:
        """Корректно освобождает пул подключений к БД и Redis."""
        if self._redis_client is not None:
            try:
                await self._redis_client.aclose()  # type: ignore[attr-defined]
            except Exception as e:
                logger.warning(f"Failed to close Redis client in UserDataManager: {e}")
            finally:
                self._redis_client = None
        await self.engine.dispose()

    def _get_cache_key(self, func_name: str, *args: Any, **kwargs: Any) -> str:
        """
        Генерирует детерминированный ключ кэша на основе имени функции и аргументов.
        Использует MD5 вместо hash() для стабильности между процессами.
        """
        # Сериализуем аргументы для создания стабильного хэша
        # Сортируем kwargs для детерминизма
        args_str = str(args)
        kwargs_str = str(sorted(kwargs.items()))
        data_to_hash = f"{args_str}:{kwargs_str}"

        arg_hash = hashlib.md5(data_to_hash.encode("utf-8"), usedforsecurity=False).hexdigest()
        return f"cache:{func_name}:{arg_hash}"

    async def clear_user_cache(self, user_id: Optional[int] = None) -> None:
        """Очищает кэш пользователей (вызывается при изменении данных подписок)."""
        if not self._redis_client:
            await self._get_redis_client()

        if not self._redis_client:
            return

        try:
            if user_id is not None:
                # Инвалидируем только кэш конкретного пользователя
                # Генерируем ключи точно так же, как декоратор @cached
                user_patterns = [
                    self._get_cache_key("get_user_language", user_id),
                    self._get_cache_key("get_user_theme", user_id),
                    self._get_cache_key("get_user_group", user_id),
                ]
                for key in user_patterns:
                    deleted = await self._redis_client.delete(key)
                    if deleted:
                        logger.debug(f"Cache key deleted: {key}")
                logger.info(f"User cache cleared for user_id={user_id}")
            else:
                # Полная очистка — только при изменении подписок
                cache_patterns: List[str] = [
                    "cache:get_users_for_evening_notify:*",
                    "cache:get_users_for_morning_summary:*",
                    "cache:get_users_for_lesson_reminders:*",
                    "cache:get_users_for_lesson_reminders_with_type:*",
                ]

                for pattern in cache_patterns:
                    cursor: int = 0
                    while True:
                        cursor, keys = await self._redis_client.scan(cursor, match=pattern)
                        if keys:
                            await self._redis_client.delete(*keys)
                        if cursor == 0:
                            break

                logger.info("User cache cleared (full)")
        except Exception as e:
            logger.warning(f"Failed to clear user cache: {e}")

    async def register_user(
        self,
        user_id: int,
        username: Optional[str],
        acq_source: Optional[str] = None,
    ) -> None:
        """Регистрирует нового пользователя или обновляет дату последней активности."""
        clean_source = sanitize_acq_source(acq_source)
        async with self.async_session_maker() as session:
            user = await session.get(User, user_id)
            if user:
                user.last_active_date = now_msk_naive()
                if username is not None and user.username != username:
                    user.username = username
                if clean_source and not user.acq_source:
                    user.acq_source = clean_source
                if user.is_blocked:
                    user.is_blocked = False
                    user.blocked_date = None
            else:
                user = User(user_id=user_id, username=username, acq_source=clean_source)
                session.add(user)
            await session.commit()
        # НЕ очищаем кэш при простом обновлении last_active_date

    async def register_user_and_get(
        self,
        user_id: int,
        username: Optional[str],
        acq_source: Optional[str] = None,
    ) -> Optional["User"]:
        """Регистрирует/обновляет пользователя и возвращает его объект за одну сессию."""
        clean_source = sanitize_acq_source(acq_source)
        async with self.async_session_maker() as session:
            user = await session.get(User, user_id)
            if user:
                user.last_active_date = now_msk_naive()
                if username is not None and user.username != username:
                    user.username = username
                if clean_source and not user.acq_source:
                    user.acq_source = clean_source
                if user.is_blocked:
                    user.is_blocked = False
                    user.blocked_date = None
            else:
                user = User(user_id=user_id, username=username, acq_source=clean_source)
                session.add(user)
            await session.commit()
            await session.refresh(user)
            return user

    async def set_user_acq_source(self, user_id: int, acq_source: Optional[str]) -> bool:
        """Фиксирует источник привлечения (first-touch: только если ещё не задан)."""
        clean_source = sanitize_acq_source(acq_source)
        if not clean_source:
            return False
        async with self.async_session_maker() as session:
            stmt = update(User).where(User.user_id == user_id, User.acq_source.is_(None)).values(acq_source=clean_source)
            result: Any = await session.execute(stmt)
            await session.commit()
            return bool(getattr(result, "rowcount", 0))

    async def set_user_blocked(self, user_id: int, is_blocked: bool = True) -> None:
        """Устанавливает статус блокировки бота пользователем (отток)."""
        async with self.async_session_maker() as session:
            user = await session.get(User, user_id)
            if user:
                user.is_blocked = is_blocked
                user.blocked_date = now_msk_naive() if is_blocked else None
                await session.commit()
        await self.clear_user_cache(user_id)
        await self.clear_user_cache()

    async def set_user_group(self, user_id: int, group: str | None) -> None:
        """Устанавливает или обновляет учебную группу пользователя."""
        normalized = group.upper() if group else None
        async with self.async_session_maker() as session:
            stmt = update(User).where(User.user_id == user_id).values(group=normalized)
            await session.execute(stmt)
            await session.commit()

        # Очищаем кэш конкретного пользователя + broadcast кэш (группа влияет на рассылки)
        await self.clear_user_cache(user_id)
        await self.clear_user_cache()

    async def set_user_type(self, user_id: int, user_type: str) -> None:
        """Устанавливает тип пользователя (student/teacher)."""
        async with self.async_session_maker() as session:
            stmt = update(User).where(User.user_id == user_id).values(user_type=user_type)
            await session.execute(stmt)
            await session.commit()

        # Очищаем broadcast кэш (тип влияет на рассылки)
        await self.clear_user_cache()

    async def get_user_type(self, user_id: int) -> Optional[str]:
        """Возвращает тип пользователя (student/teacher)."""
        async with self.async_session_maker() as session:
            stmt = select(User.user_type).where(User.user_id == user_id)
            result = await session.scalar(stmt)
            return result

    @cached(ttl=300)
    async def get_user_group(self, user_id: int) -> Optional[str]:
        """Получает учебную группу пользователя (кэшируется на 5 минут)."""
        async with self.async_session_maker() as session:
            user = await session.get(User, user_id)
            return user.group if user else None

    async def get_user_settings(self, user_id: int) -> Dict[str, Any]:
        """Получает настройки уведомлений для пользователя."""
        async with self.async_session_maker() as session:
            user = await session.get(User, user_id)
            if user:
                return {
                    "evening_notify": user.evening_notify,
                    "morning_summary": user.morning_summary,
                    "lesson_reminders": user.lesson_reminders,
                    "schedule_diff_notify": getattr(user, "schedule_diff_notify", True),
                    "reminder_time_minutes": user.reminder_time_minutes,
                    "theme": user.theme,
                    "morning_time": user.morning_time,
                    "evening_time": user.evening_time,
                }
            return {
                "evening_notify": False,
                "morning_summary": False,
                "lesson_reminders": False,
                "schedule_diff_notify": False,
                "reminder_time_minutes": 20,
                "theme": "standard",
                "morning_time": "08:00",
                "evening_time": "20:00",
            }

    async def update_setting(self, user_id: int, setting_name: str, status: bool) -> None:
        """Обновляет конкретную настройку уведомлений для пользователя."""
        if setting_name not in [
            "evening_notify",
            "morning_summary",
            "lesson_reminders",
            "schedule_diff_notify",
        ]:
            logging.warning(f"Attempt to update invalid setting: {setting_name}")
            return
        async with self.async_session_maker() as session:
            stmt = update(User).where(User.user_id == user_id).values({setting_name: status})
            await session.execute(stmt)
            await session.commit()

        # Очищаем broadcast кэш (настройка подписки влияет на рассылки)
        await self.clear_user_cache()

    async def set_reminder_time(self, user_id: int, minutes: int) -> None:
        """Устанавливает время напоминания для пользователя."""
        async with self.async_session_maker() as session:
            stmt = update(User).where(User.user_id == user_id).values(reminder_time_minutes=minutes)
            await session.execute(stmt)
            await session.commit()

        # Очищаем broadcast кэш
        await self.clear_user_cache()

    async def set_morning_time(self, user_id: int, time_str: str) -> None:
        """Устанавливает время утренней рассылки."""
        async with self.async_session_maker() as session:
            stmt = update(User).where(User.user_id == user_id).values(morning_time=time_str)
            await session.execute(stmt)
            await session.commit()
        await self.clear_user_cache()

    async def set_evening_time(self, user_id: int, time_str: str) -> None:
        """Устанавливает время вечерней рассылки."""
        async with self.async_session_maker() as session:
            stmt = update(User).where(User.user_id == user_id).values(evening_time=time_str)
            await session.execute(stmt)
            await session.commit()
        await self.clear_user_cache()

    async def get_full_user_info(self, user_id: int) -> Optional[User]:
        """Возвращает полный объект User по его ID."""
        async with self.async_session_maker() as session:
            user = await session.get(User, user_id)
            return user

    @cached(ttl=300)
    async def get_user_theme(self, user_id: int) -> Optional[str]:
        """Возвращает тему пользователя (кэшируется на 5 минут)."""
        async with self.async_session_maker() as session:
            user = await session.get(User, user_id)
            return user.theme if user else "standard"

    VALID_THEMES = tuple(get_all_theme_ids())

    async def set_user_theme(self, user_id: int, theme: str) -> None:
        """Устанавливает тему пользователя."""
        if not is_valid_theme(theme):
            logger.warning(f"Invalid theme '{theme}' for user {user_id}. Using '{DEFAULT_THEME}'.")
            theme = DEFAULT_THEME

        async with self.async_session_maker() as session:
            stmt = update(User).where(User.user_id == user_id).values(theme=theme)
            await session.execute(stmt)
            await session.commit()

        # Очищаем кэш темы конкретного пользователя
        await self.clear_user_cache(user_id)

    @cached(ttl=300)
    async def get_user_language(self, user_id: int) -> str:
        """Возвращает язык пользователя (кэшируется на 5 минут)."""
        async with self.async_session_maker() as session:
            stmt = select(User.language).where(User.user_id == user_id)
            result = await session.scalar(stmt)
            return result or "ru"

    async def set_user_language(self, user_id: int, language: str) -> None:
        """Устанавливает язык пользователя."""
        if language not in ["ru", "en", "zh"]:
            language = "ru"

        async with self.async_session_maker() as session:
            stmt = update(User).where(User.user_id == user_id).values(language=language)
            await session.execute(stmt)
            await session.commit()

        await self.clear_user_cache(user_id)
        await self.clear_user_cache()

    # --- Методы для статистики ---
    async def get_total_users_count(self) -> int:
        async with self.async_session_maker() as session:
            stmt = select(func.count(User.user_id))
            result = await session.scalar(stmt)
            return result or 0

    async def get_new_users_count(self, days: int) -> int:
        async with self.async_session_maker() as session:
            start_date = now_msk_naive() - timedelta(days=days)
            stmt = select(func.count(User.user_id)).where(User.registration_date >= start_date)
            result = await session.scalar(stmt)
            return result or 0

    async def get_subscribed_users_count(self) -> int:
        async with self.async_session_maker() as session:
            stmt = select(func.count(User.user_id)).where(
                or_(User.evening_notify, User.morning_summary, User.lesson_reminders)
            )
            result = await session.scalar(stmt)
            return result or 0

    async def get_active_users_by_period(self, days: int) -> int:
        async with self.async_session_maker() as session:
            start_date = now_msk_naive() - timedelta(days=days)
            stmt = select(func.count(User.user_id)).where(User.last_active_date >= start_date)
            result = await session.scalar(stmt)
            return result or 0

    async def get_blocked_users_count(self, days: Optional[int] = None) -> int:
        """Возвращает количество пользователей, заблокировавших бота (всего или за указанное число дней)."""
        async with self.async_session_maker() as session:
            stmt = select(func.count(User.user_id)).where(User.is_blocked.is_(True))
            if days is not None:
                start_date = now_msk_naive() - timedelta(days=days)
                stmt = stmt.where(User.blocked_date >= start_date)
            result = await session.scalar(stmt)
            return result or 0

    async def get_users_without_group_count(self) -> int:
        """Возвращает количество пользователей, застрявших на онбординге (без выбранной группы)."""
        async with self.async_session_maker() as session:
            stmt = select(func.count(User.user_id)).where(User.group.is_(None))
            result = await session.scalar(stmt)
            return result or 0

    async def get_dau_previous_day(self) -> int:
        """Возвращает количество активных пользователей за позапрошлые сутки (от 24 до 48 часов назад)."""
        async with self.async_session_maker() as session:
            now = now_msk_naive()
            start_date = now - timedelta(days=2)
            end_date = now - timedelta(days=1)
            stmt = select(func.count(User.user_id)).where(
                User.last_active_date >= start_date,
                User.last_active_date < end_date,
            )
            result = await session.scalar(stmt)
            return result or 0

    async def get_daily_dynamics(
        self,
        total_users: int,
        dau: int,
        subscribed_total: int,
        new_users_day: int,
    ) -> Dict[str, Any]:
        """
        Рассчитывает дельты метрик по сравнению с предыдущим днём (+/-),
        сохраняет текущий снепшот в Redis.
        """
        redis_client = await self._get_redis_client()
        today = datetime.now(MOSCOW_TZ)
        yesterday = today - timedelta(days=1)
        today_key = f"timetable:stats:snapshot:{today.strftime('%Y%m%d')}"
        yesterday_key = f"timetable:stats:snapshot:{yesterday.strftime('%Y%m%d')}"

        delta_users_str = f"+{new_users_day}"
        delta_dau_pct_val: Optional[int] = None
        delta_subs_str = "+0"

        if redis_client:
            try:
                raw_yesterday = await redis_client.get(yesterday_key)
                if raw_yesterday:
                    y_data = json.loads(raw_yesterday)
                    y_total = y_data.get("total_users", total_users)
                    y_dau = y_data.get("dau", 0)
                    y_subs = y_data.get("subscribed_total", subscribed_total)

                    diff_total = total_users - y_total
                    delta_users_str = f"+{diff_total}" if diff_total >= 0 else str(diff_total)

                    if y_dau > 0:
                        delta_dau_pct_val = round(((dau - y_dau) / y_dau) * 100)

                    diff_subs = subscribed_total - y_subs
                    delta_subs_str = f"+{diff_subs}" if diff_subs >= 0 else str(diff_subs)
            except Exception as e:
                logger.warning(f"Error reading yesterday stats snapshot: {e}")

        # Если в Redis ещё нет вчерашнего снепшота, рассчитываем дельту DAU из базы
        if delta_dau_pct_val is None:
            dau_prev = await self.get_dau_previous_day()
            delta_dau_pct = round(((dau - dau_prev) / dau_prev) * 100) if dau_prev > 0 else 0
        else:
            delta_dau_pct = delta_dau_pct_val

        dau_pct_str = f"+{delta_dau_pct}%" if delta_dau_pct >= 0 else f"{delta_dau_pct}%"

        # Сохраняем текущий снепшот в Redis на 14 дней
        if redis_client:
            try:
                snapshot_data = {
                    "total_users": total_users,
                    "dau": dau,
                    "subscribed_total": subscribed_total,
                    "new_users": new_users_day,
                }
                await redis_client.set(today_key, json.dumps(snapshot_data), ex=86400 * 14)
            except Exception as e:
                logger.warning(f"Error saving today stats snapshot: {e}")

        return {
            "delta_users_str": delta_users_str,
            "delta_dau_pct_str": dau_pct_str,
            "delta_subs_str": delta_subs_str,
        }

    async def get_activity_history(self, days: int = 7) -> Tuple[List[datetime], List[int], List[int]]:
        """
        Возвращает историю активности по дням: (список дат, новые пользователи, активные DAU).
        Выполняет 2 агрегированных GROUP BY запроса вместо 2 * days запросов.
        """
        now = datetime.now(MOSCOW_TZ)
        dates = [now - timedelta(days=i) for i in reversed(range(days))]
        if not dates:
            return dates, [], []

        start_bound = datetime(dates[0].year, dates[0].month, dates[0].day, 0, 0, 0)
        end_bound = datetime(dates[-1].year, dates[-1].month, dates[-1].day, 23, 59, 59)

        async with self.async_session_maker() as session:
            reg_day = func.date(User.registration_date).label("day")
            stmt_new = (
                select(reg_day, func.count(User.user_id))
                .where(
                    User.registration_date >= start_bound,
                    User.registration_date <= end_bound,
                )
                .group_by(reg_day)
            )
            new_rows = {str(day)[:10]: int(cnt) for day, cnt in (await session.execute(stmt_new)).all() if day is not None}

            act_day = func.date(User.last_active_date).label("day")
            stmt_act = (
                select(act_day, func.count(User.user_id))
                .where(
                    User.last_active_date >= start_bound,
                    User.last_active_date <= end_bound,
                )
                .group_by(act_day)
            )
            act_rows = {str(day)[:10]: int(cnt) for day, cnt in (await session.execute(stmt_act)).all() if day is not None}

        try:
            event_rows = await get_daily_active_from_events(self.async_session_maker, start_bound, end_bound)
        except Exception as exc:
            logger.debug("Failed to fetch event-based DAU history: %s", exc)
            event_rows = {}

        new_users = [new_rows.get(d.strftime("%Y-%m-%d"), 0) for d in dates]
        active_users = [max(act_rows.get(d.strftime("%Y-%m-%d"), 0), event_rows.get(d.strftime("%Y-%m-%d"), 0)) for d in dates]
        return dates, new_users, active_users

    async def get_segment_user_ids(
        self,
        group_prefix: Optional[str] = None,
        days_active: Optional[int] = None,
        user_type: Optional[str] = None,
    ) -> List[int]:
        """Возвращает ID пользователей сегмента одним SQL-запросом."""
        group_prefix_up = (group_prefix or "").upper().strip()
        async with self.async_session_maker() as session:
            stmt = select(User.user_id)
            if user_type == "teacher":
                stmt = stmt.where(User.user_type == "teacher")
            elif user_type == "student":
                stmt = stmt.where(or_(User.user_type != "teacher", User.user_type.is_(None)))
            if group_prefix_up:
                stmt = stmt.where(
                    User.group.isnot(None),
                    func.upper(User.group).startswith(group_prefix_up, autoescape=True),
                )
            if days_active and days_active > 0:
                threshold = now_msk_naive() - timedelta(days=days_active)
                stmt = stmt.where(
                    User.last_active_date.isnot(None),
                    User.last_active_date >= threshold,
                )
            result = await session.scalars(stmt)
            return list(result)

    async def get_all_users_with_groups(self) -> List[Tuple[int, Optional[str]]]:
        """Получает всех пользователей с их группами."""
        async with self.async_session_maker() as session:
            stmt = select(User.user_id, User.group)
            result = await session.execute(stmt)
            return [(row.user_id, row.group) for row in result.fetchall()]

    async def get_students_with_groups_and_language(self) -> List[Tuple[int, Optional[str], str]]:
        """Студенты с группами и языком — для локализованных diff-уведомлений."""
        async with self.async_session_maker() as session:
            stmt = select(User.user_id, User.group, User.language).where(
                or_(User.user_type != "teacher", User.user_type.is_(None)),
                User.schedule_diff_notify.is_(True),
                User.is_blocked.is_(False),
                User.group.isnot(None),
            )
            result = await session.execute(stmt)
            return [(row.user_id, row.group, row.language or "ru") for row in result.fetchall()]

    async def get_alive_students_with_group_theme_lang(self) -> List[Tuple[int, str, str, str]]:
        """Все незаблокированные студенты с группой: (user_id, group, theme, language)."""
        async with self.async_session_maker() as session:
            stmt = select(User.user_id, User.group, User.theme, User.language).where(
                or_(User.user_type != "teacher", User.user_type.is_(None)),
                User.is_blocked.is_(False),
                User.group.isnot(None),
            )
            result = await session.execute(stmt)
            return [
                (row.user_id, row.group, row.theme or "standard", row.language or "ru")
                for row in result.fetchall()
                if row.group and row.group.strip()
            ]

    async def get_group_social_stats(self, group: str) -> Tuple[int, int]:
        """Возвращает (кол-во живых студентов группы в боте, место группы в рейтинге вуза)."""
        target = str(group or "").strip().upper()
        if not target:
            return 0, 0
        async with self.async_session_maker() as session:
            stmt = (
                select(func.upper(User.group).label("grp"), func.count(User.user_id).label("cnt"))
                .where(
                    User.is_blocked.is_(False),
                    User.group.isnot(None),
                    User.group != "",
                    or_(User.user_type != "teacher", User.user_type.is_(None)),
                )
                .group_by(func.upper(User.group))
                .order_by(func.count(User.user_id).desc(), func.upper(User.group).asc())
            )
            rows = (await session.execute(stmt)).all()
        for rank, row in enumerate(rows, 1):
            if str(row.grp) == target:
                return int(row.cnt), rank
        return 0, 0

    async def get_user_wrapped_personal(self, user_id: int, theme: str) -> Tuple[int, float]:
        """Возвращает (дней в боте, % живых пользователей на выбранной теме)."""
        safe_theme = theme or DEFAULT_THEME
        async with self.async_session_maker() as session:
            reg_date = await session.scalar(select(User.registration_date).where(User.user_id == user_id))
            total_alive = await session.scalar(select(func.count(User.user_id)).where(User.is_blocked.is_(False)))
            same_theme = await session.scalar(
                select(func.count(User.user_id)).where(
                    User.is_blocked.is_(False),
                    User.theme == safe_theme,
                )
            )
        days_in_bot = max(1, (now_msk_naive() - reg_date).days) if reg_date is not None else 0
        total_cnt = int(total_alive or 0)
        theme_pct = round(100.0 * int(same_theme or 0) / total_cnt, 1) if total_cnt > 0 else 0.0
        return days_in_bot, theme_pct

    async def get_alive_students_registration_days(self) -> Dict[int, int]:
        """Возвращает {user_id: дней в боте} одним запросом для массовой рассылки Wrapped."""
        now_dt = now_msk_naive()
        async with self.async_session_maker() as session:
            stmt = select(User.user_id, User.registration_date).where(
                User.is_blocked.is_(False),
                User.group.isnot(None),
                User.group != "",
                or_(User.user_type != "teacher", User.user_type.is_(None)),
            )
            rows = (await session.execute(stmt)).all()
        return {int(row.user_id): max(1, (now_dt - row.registration_date).days) for row in rows if row.registration_date}

    async def get_small_groups_students(self, max_group_size: int = 7) -> List[Tuple[int, str, int, str]]:
        """Возвращает живых студентов из небольших групп (<= max_group_size) для привязки бесед."""
        async with self.async_session_maker() as session:
            stmt = select(User.user_id, User.group, User.language).where(
                User.is_blocked.is_(False),
                User.group.isnot(None),
                User.group != "",
                or_(User.user_type != "teacher", User.user_type.is_(None)),
            )
            rows = (await session.execute(stmt)).all()
        counts: Dict[str, int] = {}
        cleaned: List[Tuple[int, str, str]] = []
        for uid, grp, lang in rows:
            clean_grp = str(grp).strip()
            counts[clean_grp] = counts.get(clean_grp, 0) + 1
            cleaned.append((int(uid), clean_grp, str(lang or "ru")))
        return [(uid, grp, counts[grp], lang) for uid, grp, lang in cleaned if counts[grp] <= max_group_size]

    async def get_top_student_groups(self, limit: int = 10) -> List[Tuple[str, int]]:
        """Возвращает топ групп по количеству живых студентов в боте."""
        async with self.async_session_maker() as session:
            stmt = (
                select(User.group, func.count(User.user_id).label("cnt"))
                .where(
                    User.is_blocked.is_(False),
                    User.group.isnot(None),
                    User.group != "",
                    or_(User.user_type != "teacher", User.user_type.is_(None)),
                )
                .group_by(User.group)
                .order_by(func.count(User.user_id).desc(), User.group.asc())
                .limit(limit)
            )
            rows = (await session.execute(stmt)).all()
            return [(str(row.group), int(row.cnt)) for row in rows]

    async def record_referral(self, invitee_id: int, inviter_id: int) -> Optional[int]:
        """Фиксирует первого пригласившего и разблокирует все темы при >= 1 реферале."""
        if inviter_id <= 0 or invitee_id == inviter_id:
            return None
        async with self.async_session_maker() as session:
            invitee = await session.get(User, invitee_id)
            if not invitee or invitee.referred_by is not None:
                return None
            inviter = await session.get(User, inviter_id)
            if not inviter:
                return None
            invitee.referred_by = inviter_id
            await session.flush()
            ref_count = int(
                (await session.scalar(select(func.count(User.user_id)).where(User.referred_by == inviter_id))) or 0
            )
            if ref_count >= 1 and not inviter.unlocked_all_themes:
                inviter.unlocked_all_themes = True
            await session.commit()
            return ref_count

    async def get_referral_stats(self, user_id: int) -> Dict[str, Any]:
        """Возвращает статистику рефералов и наград пользователя."""
        async with self.async_session_maker() as session:
            ref_count = int((await session.scalar(select(func.count(User.user_id)).where(User.referred_by == user_id))) or 0)
            unlocked_flag = bool(await session.scalar(select(User.unlocked_all_themes).where(User.user_id == user_id)))
        return {
            "count": ref_count,
            "unlocked_themes": unlocked_flag or ref_count >= 1,
            "gost_bonus_unlocked": ref_count >= 3,
        }

    async def has_unlocked_themes(self, user_id: int) -> bool:
        """Проверяет, открыты ли все темы пользователю по реферальной программе."""
        async with self.async_session_maker() as session:
            val = await session.scalar(select(User.unlocked_all_themes).where(User.user_id == user_id))
            return bool(val)

    async def get_passed_exams(self, user_id: int) -> List[str]:
        """Возвращает список отмеченных как сданные экзаменов."""
        async with self.async_session_maker() as session:
            raw = await session.scalar(select(User.passed_exams_json).where(User.user_id == user_id))
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except Exception:
            return []
        return [str(x) for x in data] if isinstance(data, list) else []

    async def toggle_passed_exam(self, user_id: int, exam_key: str) -> List[str]:
        """Переключает отметку «Сдал» для экзамена."""
        async with self.async_session_maker() as session:
            user = await session.get(User, user_id)
            if not user:
                return []
            try:
                raw_list = json.loads(user.passed_exams_json) if user.passed_exams_json else []
            except Exception:
                raw_list = []
            items = [str(x) for x in raw_list] if isinstance(raw_list, list) else []
            if exam_key in items:
                items = [x for x in items if x != exam_key]
            else:
                items.append(exam_key)
            user.passed_exams_json = json.dumps(items, ensure_ascii=False)
            await session.commit()
            return items

    async def get_users_for_onboarding_drip(
        self,
        target_stage: int,
        min_age_days: int,
        max_age_days: int,
    ) -> List[Tuple[int, str, str]]:
        """Возвращает недавних живых пользователей для мягкого онбординг-дрипа."""
        now_dt = now_msk_naive()
        older_bound = now_dt - timedelta(days=min_age_days)
        newer_bound = now_dt - timedelta(days=max_age_days)
        async with self.async_session_maker() as session:
            stmt = select(User.user_id, User.group, User.language).where(
                User.is_blocked.is_(False),
                User.group.isnot(None),
                User.group != "",
                User.drip_stage == target_stage - 1,
                User.registration_date <= older_bound,
                User.registration_date >= newer_bound,
            )
            rows = (await session.execute(stmt)).all()
            return [(int(uid), str(grp), str(lang or "ru")) for uid, grp, lang in rows]

    async def set_user_drip_stage(self, user_id: int, stage: int) -> None:
        """Обновляет стадию онбординг-дрипа пользователя."""
        async with self.async_session_maker() as session:
            await session.execute(update(User).where(User.user_id == user_id).values(drip_stage=stage))
            await session.commit()

    async def get_students_with_groups(self) -> List[Tuple[int, Optional[str]]]:
        """Получает только студентов с группами (без преподавателей)."""
        async with self.async_session_maker() as session:
            stmt = select(User.user_id, User.group).where(or_(User.user_type != "teacher", User.user_type.is_(None)))
            result = await session.execute(stmt)
            return [(row.user_id, row.group) for row in result.fetchall()]

    async def get_top_groups(self, limit: int = 5) -> List[Tuple[str, int]]:
        async with self.async_session_maker() as session:
            stmt = (
                select(User.group, func.count(User.user_id).label("user_count"))
                .where(User.group.isnot(None))
                .group_by(User.group)
                .order_by(func.count(User.user_id).desc())
                .limit(limit)
            )
            result = await session.execute(stmt)
            return [tuple(row) for row in result.all()]

    async def get_unsubscribed_count(self) -> int:
        """Считает количество пользователей, отписавшихся от ВСЕХ рассылок."""
        async with self.async_session_maker() as session:
            stmt = select(func.count(User.user_id)).where(
                User.evening_notify.is_(False),
                User.morning_summary.is_(False),
                User.lesson_reminders.is_(False),
            )
            result = await session.scalar(stmt)
            return result or 0

    async def get_subscription_breakdown(self) -> Dict[str, int]:
        """Возвращает разбивку по типам подписок."""
        async with self.async_session_maker() as session:
            stmt = select(
                func.count(User.user_id).filter(User.evening_notify.is_(True)).label("evening"),
                func.count(User.user_id).filter(User.morning_summary.is_(True)).label("morning"),
                func.count(User.user_id).filter(User.lesson_reminders.is_(True)).label("reminders"),
            )
            result = await session.execute(stmt)
            row = result.one_or_none()
            return dict(row._mapping) if row else {}

    async def get_group_distribution(self) -> Dict[str, int]:
        """Возвращает распределение пользователей по размеру групп."""
        async with self.async_session_maker() as session:
            subquery = (
                select(func.count(User.user_id).label("students_in_group"))
                .where(User.group.isnot(None))
                .group_by(User.group)
                .subquery()
            )
            stmt = (
                select(
                    case(
                        (subquery.c.students_in_group == 1, "1 студент"),
                        (subquery.c.students_in_group.between(2, 5), "2-5 студентов"),
                        (subquery.c.students_in_group.between(6, 10), "6-10 студентов"),
                        else_="11+ студентов",
                    ).label("group_size_category"),
                    func.count().label("number_of_groups"),
                )
                .group_by("group_size_category")
                .order_by("group_size_category")
            )

            result = await session.execute(stmt)
            return {row.group_size_category: row.number_of_groups for row in result}

    async def get_all_user_ids(self) -> List[int]:
        async with self.async_session_maker() as session:
            stmt = select(User.user_id)
            result = await session.scalars(stmt)
            return list(result)

    # --- Методы для рассылок ---
    @cached(ttl=3600)  # Кэшируем на 1 час
    async def get_users_for_evening_notify(
        self, target_hour: int | None = None, target_time: str | None = None
    ) -> List[Tuple[int, str, str, str]]:
        """
        Получает пользователей для вечерних уведомлений с кэшированием.
        Возвращает (user_id, group, language, user_type).
        Сравнивает полное `evening_time` (HH:MM), не только `{hour}:00`.
        """
        if target_time is None:
            hour = 20 if target_hour is None else target_hour
            target_time = f"{hour:02d}:00"
        async with self.async_session_maker() as session:
            stmt = select(User.user_id, User.group, User.language, User.user_type).where(
                User.evening_notify.is_(True),
                User.group.isnot(None),
                User.is_blocked.is_(False),
                User.evening_time == target_time,
            )
            result = await session.execute(stmt)
            return [tuple(row) for row in result.all()]

    @cached(ttl=3600)  # Кэшируем на 1 час
    async def get_users_for_morning_summary(
        self, target_hour: int | None = None, target_time: str | None = None
    ) -> List[Tuple[int, str, str, str]]:
        """
        Получает пользователей для утренних уведомлений с кэшированием.
        Возвращает (user_id, group, language, user_type).
        Сравнивает полное `morning_time` (HH:MM), не только `{hour}:00`.
        """
        if target_time is None:
            hour = 8 if target_hour is None else target_hour
            target_time = f"{hour:02d}:00"
        async with self.async_session_maker() as session:
            stmt = select(User.user_id, User.group, User.language, User.user_type).where(
                User.morning_summary.is_(True),
                User.group.isnot(None),
                User.is_blocked.is_(False),
                User.morning_time == target_time,
            )
            result = await session.execute(stmt)
            return [tuple(row) for row in result.all()]

    @cached(ttl=3600)  # Кэшируем на 1 час
    async def get_users_for_lesson_reminders(self) -> List[Tuple[int, str, int, str]]:
        """Получает пользователей для напоминаний о парах (только студентов), включая время напоминания с кэшированием."""
        async with self.async_session_maker() as session:
            stmt = select(User.user_id, User.group, User.reminder_time_minutes, User.language).where(
                User.lesson_reminders.is_(True),
                User.group.isnot(None),
                User.is_blocked.is_(False),
                or_(User.user_type != "teacher", User.user_type.is_(None)),
            )
            result = await session.execute(stmt)
            rows = result.all()
            adjusted: List[Tuple[int, str, int, str]] = []
            for row in rows:
                user_id, group, minutes, lang = row
                if minutes is None:
                    minutes = 20
                adjusted.append((user_id, group, minutes, lang))
            return adjusted

    @cached(ttl=3600)
    async def get_users_for_lesson_reminders_with_type(self) -> List[Tuple[int, str, int, str, str]]:
        """То же, что get_users_for_lesson_reminders, но с типом пользователя.

        Нужно, чтобы напоминания работали и для преподавателей: для них
        расписание берётся из teacher-индекса, а не из групп.
        """
        async with self.async_session_maker() as session:
            stmt = select(
                User.user_id,
                User.group,
                User.reminder_time_minutes,
                User.language,
                User.user_type,
            ).where(
                User.lesson_reminders == True,  # noqa: E712
                User.group.isnot(None),
                User.is_blocked.is_(False),
            )
            result = await session.execute(stmt)
            adjusted: List[Tuple[int, str, int, str, str]] = []
            for user_id, group, minutes, lang, user_type in result.all():
                adjusted.append((user_id, group, minutes if minutes is not None else 20, lang, user_type or "student"))
            return adjusted

    async def get_admin_users(self) -> List[int]:
        """Получает список ID администраторов бота."""
        from core.config import ADMIN_IDS

        return ADMIN_IDS

    async def gather_stats(self) -> tuple:
        """Собирает всю статистику для отчётов."""
        import asyncio

        (
            total_users,
            dau,
            wau,
            mau,
            subscribed_total,
            unsubscribed_total,
            subs_breakdown,
            top_groups,
            group_dist,
        ) = await asyncio.gather(
            self.get_total_users_count(),
            self.get_active_users_by_period(days=1),
            self.get_active_users_by_period(days=7),
            self.get_active_users_by_period(days=30),
            self.get_subscribed_users_count(),
            self.get_unsubscribed_count(),
            self.get_subscription_breakdown(),
            self.get_top_groups(limit=5),
            self.get_group_distribution(),
        )

        return (
            total_users,
            dau,
            wau,
            mau,
            subscribed_total,
            unsubscribed_total,
            subs_breakdown,
            top_groups,
            group_dist,
        )

    # --- Методы для истории просмотров ---
    async def add_to_history(
        self,
        user_id: int,
        item_type: str,
        item_value: str,
    ) -> None:
        """
        Добавляет элемент в историю просмотров пользователя.

        Args:
            user_id: ID пользователя
            item_type: Тип элемента ("group", "teacher", "room")
            item_value: Значение (название группы/преподавателя/аудитории)
        """
        redis = await self._get_redis_client()
        if not redis:
            return

        key = f"history:{user_id}:{item_type}"
        try:
            # Удаляем дубликат, если уже есть
            await redis.lrem(key, 0, item_value)
            # Добавляем в начало списка
            await redis.lpush(key, item_value)
            # Оставляем только последние 10
            await redis.ltrim(key, 0, 9)
            # TTL 7 дней
            await redis.expire(key, 86400 * 7)
            logger.debug(f"Added {item_type}:{item_value} to history for user {user_id}")
        except Exception as e:
            logger.warning(f"Failed to add to history: {e}")

    async def get_history(
        self,
        user_id: int,
        item_type: str,
        limit: int = 5,
    ) -> List[str]:
        """
        Получает историю просмотров пользователя.

        Args:
            user_id: ID пользователя
            item_type: Тип элемента ("group", "teacher", "room")
            limit: Максимальное количество элементов

        Returns:
            Список недавно просмотренных элементов
        """
        if limit <= 0:
            return []
        redis = await self._get_redis_client()
        if not redis:
            return []

        key = f"history:{user_id}:{item_type}"
        try:
            items = await redis.lrange(key, 0, limit - 1)
            return [i.decode("utf-8") if isinstance(i, bytes) else str(i) for i in items]
        except Exception as e:
            logger.warning(f"Failed to get history: {e}")
            return []

    async def clear_history(
        self,
        user_id: int,
        item_type: Optional[str] = None,
    ) -> None:
        """
        Очищает историю просмотров пользователя.

        Args:
            user_id: ID пользователя
            item_type: Тип элемента (если None - очищает все типы)
        """
        redis = await self._get_redis_client()
        if not redis:
            return

        if item_type:
            keys = [f"history:{user_id}:{item_type}"]
        else:
            keys = [
                f"history:{user_id}:group",
                f"history:{user_id}:teacher",
                f"history:{user_id}:room",
            ]

        try:
            for key in keys:
                await redis.delete(key)
            logger.debug(f"Cleared history for user {user_id}")
        except Exception as e:
            logger.warning(f"Failed to clear history: {e}")
