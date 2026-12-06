"""Асинхронный событийный трекер и запросы продуктовой аналитики поверх user_events."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, delete, func, insert, select

from core.db.models import User, UserEvent
from core.time_utils import now_msk_naive

logger = logging.getLogger(__name__)

_ACQ_SAFE_RE = re.compile(r"[^\w.\-:@/+]+", re.UNICODE)

EVENT_FEATURE_LABELS: dict[str, str] = {
    "schedule_day": "Расписание на день",
    "schedule_week": "Расписание на неделю (текст)",
    "week_image": "Картинка недели",
    "export_ics": "Экспорт в календарь (.ics)",
    "exams": "Расписание экзаменов",
    "share_group": "Поделиться с группой",
    "search": "Поиск (группа / препод / ауд.)",
    "inline_search": "Inline-поиск",
    "themes": "Темы оформления",
    "lesson_rules": "Настройка пар (правки)",
    "settings": "Настройки и уведомления",
    "onboarding": "Онбординг",
    "sub_gate": "Проверка подписки",
    "feedback": "Обратная связь",
    "about": "О боте / помощь",
    "broadcast": "Рассылки",
    "admin_panel": "Админ-панель",
    "navigation": "Навигация",
    "text_input": "Текстовый ввод",
    "other": "Прочие действия",
}


def sanitize_acq_source(raw: str | None) -> str | None:
    """Очищает и ограничивает значение UTM / deep-link источника привлечения."""
    if not raw:
        return None
    cleaned = _ACQ_SAFE_RE.sub("_", str(raw).strip()).strip("_")
    return cleaned[:128] or None


def extract_widget_id(callback_data: str) -> str:
    """Извлекает стабильный widget_id из callback_data aiogram_dialog без intent_id."""
    raw = str(callback_data or "").strip()
    if "\x1d" in raw:
        raw = raw.rsplit("\x1d", 1)[-1]
    return raw[:64] or "unknown"


def classify_widget_feature(widget_id: str) -> str:
    """Преобразует widget_id кнопки в нормализованное название продуктовой фичи."""
    wid = widget_id.lower()
    if "export_ics" in wid or "ics" in wid:
        return "export_ics"
    if "exam" in wid:
        return "exams"
    if "share_group" in wid:
        return "share_group"
    if any(k in wid for k in ("week_image", "full_week_img", "image_week", "original_file", "back_to_day_img")):
        return "week_image"
    if "full_week" in wid or "week_text" in wid:
        return "schedule_week"
    if any(k in wid for k in ("cust", "hide_subj", "custom_rule", "reset_rules", "lesson_rule")):
        return "lesson_rules"
    if "theme" in wid:
        return "themes"
    if any(k in wid for k in ("sub_filter", "check_sub", "sub_check")):
        return "sub_gate"
    if any(k in wid for k in ("admin", "broadcast", "stats", "backup", "cache", "segment", "override", "graduated")):
        return "admin_panel"
    if any(k in wid for k in ("find", "search", "history")):
        return "search"
    if any(k in wid for k in ("feedback", "фидбек")):
        return "feedback"
    if any(k in wid for k in ("about", "help", "tutorial")):
        return "about"
    if any(k in wid for k in ("user_type", "group_suggest", "teacher_suggest", "invited_group", "other_group")):
        return "onboarding"
    if any(k in wid for k in ("setting", "evening", "morning", "reminder", "diff_notify", "lang_", "change_role")):
        return "settings"
    if any(
        k in wid
        for k in (
            "schedule",
            "day",
            "today",
            "tomorrow",
            "prev",
            "next",
            "my_group",
            "make_my_group",
            "more",
            "weather",
        )
    ):
        return "schedule_day"
    if any(k in wid for k in ("back", "cancel", "menu", "close")):
        return "navigation"
    return "other"


class EventTracker:
    """Неблокирующий буферизованный сборщик продуктовых событий в PostgreSQL."""

    def __init__(
        self,
        session_factory: Any,
        *,
        flush_interval: float = 4.0,
        batch_size: int = 50,
        max_buffer: int = 5000,
    ) -> None:
        self._session_factory = session_factory
        self._flush_interval = max(0.2, float(flush_interval))
        self._batch_size = max(1, int(batch_size))
        self._max_buffer = max(self._batch_size, int(max_buffer))
        self._buffer: list[dict[str, Any]] = []
        self._flush_tasks: set[asyncio.Task[Any]] = set()

    @property
    def pending_count(self) -> int:
        return len(self._buffer)

    def record(
        self,
        user_id: int,
        event_type: str,
        feature: str,
        action: str,
        meta: dict[str, Any] | None = None,
        created_at: datetime | None = None,
    ) -> None:
        """Добавляет событие в буфер без блокировки обработчика."""
        if user_id <= 0:
            return
        meta_json = json.dumps(meta, ensure_ascii=False, default=str)[:2000] if meta else None
        self._buffer.append(
            {
                "user_id": int(user_id),
                "event_type": str(event_type or "unknown")[:32],
                "feature": str(feature or "other")[:64],
                "action": str(action or "unknown")[:64],
                "meta_json": meta_json,
                "created_at": created_at or now_msk_naive(),
            }
        )
        if len(self._buffer) > self._max_buffer:
            del self._buffer[: len(self._buffer) - self._max_buffer]
        if len(self._buffer) >= self._batch_size:
            self._schedule_flush()

    def _schedule_flush(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._flush_tasks:
            return
        task: asyncio.Task[Any] = loop.create_task(self.flush())
        self._flush_tasks.add(task)
        task.add_done_callback(self._flush_tasks.discard)

    async def flush(self) -> int:
        """Сбрасывает накопленный буфер событий в БД одним bulk INSERT."""
        if not self._buffer:
            return 0
        batch = self._buffer
        self._buffer = []
        try:
            async with self._session_factory() as session:
                await session.execute(insert(UserEvent), batch)
                await session.commit()
            return len(batch)
        except Exception as exc:
            logger.warning("Failed to flush %d user_events: %s", len(batch), exc)
            combined = batch + self._buffer
            if len(combined) > self._max_buffer:
                combined = combined[-self._max_buffer :]
            self._buffer = combined
            return 0

    async def run_flush_loop(self) -> None:
        """Фоновый цикл периодического сброса событий."""
        try:
            while True:
                await asyncio.sleep(self._flush_interval)
                await self.flush()
        except asyncio.CancelledError:
            await self.flush()
            raise

    async def shutdown(self) -> int:
        """Дожидается активных сбросов и записывает оставшиеся события перед остановкой."""
        if self._flush_tasks:
            await asyncio.gather(*list(self._flush_tasks), return_exceptions=True)
        return await self.flush()


def track_event(
    source: Any,
    user_id: int | None,
    event_type: str,
    feature: str,
    action: str,
    meta: dict[str, Any] | None = None,
) -> None:
    """Безопасный хелпер для записи доменных событий из хендлеров и middleware."""
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        return
    tracker: Any
    if isinstance(source, EventTracker):
        tracker = source
    elif isinstance(source, dict):
        tracker = source.get("event_tracker")
    else:
        tracker = None
    if isinstance(tracker, EventTracker):
        tracker.record(user_id, event_type, feature, action, meta=meta)


async def get_daily_active_from_events(
    session_factory: Any,
    start_bound: datetime,
    end_bound: datetime,
) -> dict[str, int]:
    """Возвращает реальный DAU по дням (COUNT DISTINCT user_id) из таблицы user_events."""
    async with session_factory() as session:
        day_col = func.date(UserEvent.created_at).label("day")
        stmt = (
            select(day_col, func.count(func.distinct(UserEvent.user_id)))
            .where(UserEvent.created_at >= start_bound, UserEvent.created_at <= end_bound)
            .group_by(day_col)
        )
        rows = (await session.execute(stmt)).all()
    return {str(day)[:10]: int(cnt) for day, cnt in rows if day is not None}


async def get_event_analytics(session_factory: Any, days: int = 7) -> dict[str, Any]:
    """Агрегирует продуктовую аналитику из user_events и acq_source за указанный период."""
    now = now_msk_naive()
    period_days = max(1, int(days))
    since = now - timedelta(days=period_days)

    async with session_factory() as session:
        summary_stmt = select(
            func.count(UserEvent.id),
            func.count(func.distinct(UserEvent.user_id)),
        ).where(UserEvent.created_at >= since)
        total_events_raw, unique_users_raw = (await session.execute(summary_stmt)).one()

        dau_1d = int(
            await session.scalar(
                select(func.count(func.distinct(UserEvent.user_id))).where(UserEvent.created_at >= now - timedelta(days=1))
            )
            or 0
        )
        wau_7d = int(
            await session.scalar(
                select(func.count(func.distinct(UserEvent.user_id))).where(UserEvent.created_at >= now - timedelta(days=7))
            )
            or 0
        )
        mau_30d = int(
            await session.scalar(
                select(func.count(func.distinct(UserEvent.user_id))).where(UserEvent.created_at >= now - timedelta(days=30))
            )
            or 0
        )

        feat_stmt = (
            select(
                UserEvent.feature,
                func.count(UserEvent.id).label("events_cnt"),
                func.count(func.distinct(UserEvent.user_id)).label("users_cnt"),
            )
            .where(
                UserEvent.created_at >= since,
                UserEvent.feature != "admin_panel",
            )
            .group_by(UserEvent.feature)
            .order_by(func.count(UserEvent.id).desc())
            .limit(8)
        )
        top_features = [
            (str(code), EVENT_FEATURE_LABELS.get(str(code), str(code)), int(ev_cnt), int(u_cnt))
            for code, ev_cnt, u_cnt in (await session.execute(feat_stmt)).all()
        ]

        funnel_stmt = (
            select(UserEvent.action, func.count(func.distinct(UserEvent.user_id)))
            .where(
                UserEvent.created_at >= since,
                UserEvent.event_type == "domain",
                UserEvent.action.in_(
                    [
                        "onboarding_start",
                        "role_selected",
                        "group_selected",
                        "sub_gate_shown",
                        "sub_gate_passed",
                        "sub_gate_failed",
                    ]
                ),
            )
            .group_by(UserEvent.action)
        )
        funnel_counts = {str(act): int(cnt) for act, cnt in (await session.execute(funnel_stmt)).all()}

        search_stmt = select(
            func.count(UserEvent.id),
            func.sum(case((UserEvent.meta_json.like('%"found": false%'), 1), else_=0)),
        ).where(
            UserEvent.created_at >= since,
            UserEvent.event_type == "domain",
            UserEvent.action == "search_executed",
        )
        search_total_raw, search_empty_raw = (await session.execute(search_stmt)).one()

        theme_changes = int(
            await session.scalar(
                select(func.count(UserEvent.id)).where(
                    UserEvent.created_at >= since,
                    UserEvent.event_type == "domain",
                    UserEvent.action == "theme_selected",
                )
            )
            or 0
        )

        sources_stmt = (
            select(User.acq_source, func.count(User.user_id))
            .where(User.acq_source.isnot(None), User.registration_date >= since)
            .group_by(User.acq_source)
            .order_by(func.count(User.user_id).desc())
            .limit(5)
        )
        top_sources = [(str(src), int(cnt)) for src, cnt in (await session.execute(sources_stmt)).all()]

    return {
        "days": period_days,
        "total_events": int(total_events_raw or 0),
        "unique_users": int(unique_users_raw or 0),
        "dau_1d": dau_1d,
        "wau_7d": wau_7d,
        "mau_30d": mau_30d,
        "top_features": top_features,
        "onboarding": {
            "started": funnel_counts.get("onboarding_start", 0),
            "role_selected": funnel_counts.get("role_selected", 0),
            "group_selected": funnel_counts.get("group_selected", 0),
        },
        "sub_gate": {
            "shown": funnel_counts.get("sub_gate_shown", 0),
            "passed": funnel_counts.get("sub_gate_passed", 0),
            "failed": funnel_counts.get("sub_gate_failed", 0),
        },
        "search": {
            "total": int(search_total_raw or 0),
            "not_found": int(search_empty_raw or 0),
        },
        "theme_changes": theme_changes,
        "top_sources": top_sources,
    }


async def cleanup_old_events(session_factory: Any, retention_days: int = 180) -> int:
    """Удаляет сырые события старше retention_days для удержания компактного размера БД."""
    cutoff = now_msk_naive() - timedelta(days=max(1, int(retention_days)))
    async with session_factory() as session:
        result: Any = await session.execute(delete(UserEvent).where(UserEvent.created_at < cutoff))
        await session.commit()
        deleted = int(getattr(result, "rowcount", 0) or 0)
    if deleted > 0:
        logger.info("Cleaned up %d user_events older than %d days", deleted, retention_days)
    return deleted
