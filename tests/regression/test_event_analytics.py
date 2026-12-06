"""Tests for product event tracking, ActivityLoggingMiddleware bugfix, acq_source, and Admin.analytics."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.dialogs.admin_menu import (
    format_event_analytics_text,
    get_analytics_data,
    on_analytics_period_selected,
    on_confirm_broadcast_send,
)
from bot.middlewares.activity_logging_middleware import ActivityLoggingMiddleware
from bot.scheduler import cleanup_old_user_events
from core.event_tracker import (
    EventTracker,
    classify_widget_feature,
    cleanup_old_events,
    extract_widget_id,
    get_daily_active_from_events,
    get_event_analytics,
    sanitize_acq_source,
    track_event,
)
from core.time_utils import now_msk_naive
from core.user_data import UserDataManager


@pytest.fixture
async def udm():
    manager = UserDataManager(db_url="sqlite+aiosqlite:///:memory:")
    await manager.init_db()
    manager._redis_client = AsyncMock()
    manager._redis_client.get = AsyncMock(return_value=None)
    manager._redis_client.setex = AsyncMock(return_value=True)
    manager._redis_client.delete = AsyncMock(return_value=1)
    manager._redis_client.scan = AsyncMock(return_value=(0, []))
    try:
        yield manager
    finally:
        await manager.close()


class TestEventHelpers:
    def test_sanitize_acq_source(self):
        assert sanitize_acq_source(None) is None
        assert sanitize_acq_source("   ") is None
        assert sanitize_acq_source("!!!") is None
        assert sanitize_acq_source("  voenmeh404_post?a=1 ") == "voenmeh404_post_a_1"
        long_val = "x" * 200
        assert len(sanitize_acq_source(long_val) or "") == 128

    def test_extract_widget_id(self):
        assert extract_widget_id("Qr33r6\x1dexport_ics") == "export_ics"
        assert extract_widget_id("plain_btn") == "plain_btn"
        assert extract_widget_id("") == "unknown"
        assert len(extract_widget_id("a" * 100)) == 64

    @pytest.mark.parametrize(
        ("widget_id", "expected"),
        [
            ("export_ics", "export_ics"),
            ("full_week_image_btn", "week_image"),
            ("send_original_file", "week_image"),
            ("full_week_text", "schedule_week"),
            ("cust_hide_subject", "lesson_rules"),
            ("theme_select:winter", "themes"),
            ("sub_filter_check", "sub_gate"),
            ("stats_send_chart", "admin_panel"),
            ("find_teacher", "search"),
            ("feedback_btn", "feedback"),
            ("about_next", "about"),
            ("user_type_student", "onboarding"),
            ("settings_morning", "settings"),
            ("next_day", "schedule_day"),
            ("back_btn", "navigation"),
            ("completely_unknown_xyz", "other"),
        ],
    )
    def test_classify_widget_feature(self, widget_id, expected):
        assert classify_widget_feature(widget_id) == expected

    def test_track_event_variants(self):
        tracker = EventTracker(MagicMock(), batch_size=100)
        track_event(tracker, None, "domain", "onboarding", "onboarding_start")
        track_event(tracker, 0, "domain", "onboarding", "onboarding_start")
        track_event(tracker, -5, "domain", "onboarding", "onboarding_start")
        track_event(tracker, True, "domain", "onboarding", "onboarding_start")
        track_event(tracker, MagicMock(), "domain", "onboarding", "onboarding_start")
        assert tracker.pending_count == 0

        track_event(tracker, 10, "domain", "onboarding", "onboarding_start", {"source": "tg"})
        assert tracker.pending_count == 1

        track_event({"event_tracker": tracker}, 11, "domain", "themes", "theme_selected", {"to": "orbit"})
        assert tracker.pending_count == 2

        track_event({}, 12, "domain", "themes", "theme_selected")
        track_event("not_a_tracker", 13, "domain", "themes", "theme_selected")
        assert tracker.pending_count == 2


class TestEventTrackerPersistence:
    def test_record_sync_without_running_loop_and_max_buffer(self):
        tracker = EventTracker(MagicMock(), batch_size=2, max_buffer=3)
        tracker.record(0, "button", "themes", "x")
        assert tracker.pending_count == 0
        for i in range(5):
            tracker.record(i + 1, "button", "themes", f"btn_{i}")
        assert tracker.pending_count == 3

    @pytest.mark.asyncio
    async def test_flush_batch_and_shutdown(self, udm):
        tracker = EventTracker(udm.async_session_maker, flush_interval=0.2, batch_size=2, max_buffer=10)
        assert await tracker.flush() == 0

        tracker.record(101, "button", "export_ics", "export_ics")
        tracker.record(102, "domain", "themes", "theme_selected", {"to": "winter"})
        # Second event reached batch_size=2 and scheduled a flush task; third hits already-scheduled branch
        tracker.record(103, "command", "onboarding", "/start")
        flushed_tail = await tracker.shutdown()
        assert flushed_tail >= 0
        assert tracker.pending_count == 0
        # Calling shutdown again covers empty _flush_tasks branch
        assert await tracker.shutdown() == 0

        stats = await get_event_analytics(udm.async_session_maker, days=7)
        assert stats["total_events"] == 3
        assert stats["unique_users"] == 3

    @pytest.mark.asyncio
    async def test_flush_error_requeues_bounded_by_max_buffer(self):
        failing_factory = MagicMock(side_effect=RuntimeError("db down"))
        tracker = EventTracker(failing_factory, batch_size=10, max_buffer=2)
        tracker.record(1, "button", "themes", "a")
        tracker.record(2, "button", "themes", "b")
        assert await tracker.flush() == 0
        assert tracker.pending_count == 2

        # Force combined overflow branch (> max_buffer) during failed flush
        tracker2 = EventTracker(failing_factory, batch_size=2, max_buffer=2)
        ts = now_msk_naive()
        tracker2._buffer = [
            {"user_id": 1, "event_type": "b", "feature": "f", "action": "a1", "meta_json": None, "created_at": ts},
            {"user_id": 2, "event_type": "b", "feature": "f", "action": "a2", "meta_json": None, "created_at": ts},
            {"user_id": 3, "event_type": "b", "feature": "f", "action": "a3", "meta_json": None, "created_at": ts},
        ]
        assert await tracker2.flush() == 0
        assert tracker2.pending_count == 2

    @pytest.mark.asyncio
    async def test_run_flush_loop_flushes_periodically_and_on_cancel(self, udm):
        tracker = EventTracker(udm.async_session_maker, flush_interval=0.2, batch_size=50)
        loop_task = asyncio.create_task(tracker.run_flush_loop())
        tracker.record(201, "button", "schedule_day", "next_day")
        await asyncio.sleep(0.3)
        assert tracker.pending_count == 0

        tracker.record(202, "button", "schedule_day", "prev_day")
        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task
        assert tracker.pending_count == 0

        stats = await get_event_analytics(udm.async_session_maker, days=7)
        assert stats["total_events"] == 2

    @pytest.mark.asyncio
    async def test_analytics_funnels_sources_and_cleanup(self, udm):
        await udm.register_user(1, "u1", acq_source="voenmeh404_post")
        await udm.register_user(1, "u1", acq_source="should_not_overwrite")
        await udm.register_user_and_get(2, "u2", acq_source="freshmen_qr")
        await udm.register_user_and_get(3, "u3")
        assert await udm.set_user_acq_source(3, None) is False
        assert await udm.set_user_acq_source(3, "voenmeh404_post") is True
        assert await udm.set_user_acq_source(3, "other_source") is False
        # Existing user with acq_source=None updated via register_user / register_user_and_get
        await udm.register_user(4, "u4")
        await udm.register_user(4, "u4", acq_source="late_utm")
        await udm.register_user(5, "u5")
        u5 = await udm.register_user_and_get(5, "u5", acq_source="late_utm_2")
        assert u5 is not None and u5.acq_source == "late_utm_2"
        u5_again = await udm.register_user_and_get(5, "u5", acq_source="ignored")
        assert u5_again is not None and u5_again.acq_source == "late_utm_2"

        now = now_msk_naive()
        tracker = EventTracker(udm.async_session_maker, batch_size=100)
        tracker.record(1, "domain", "onboarding", "onboarding_start", created_at=now)
        tracker.record(1, "domain", "onboarding", "role_selected", {"role": "student"}, created_at=now)
        tracker.record(1, "domain", "onboarding", "group_selected", {"role": "student"}, created_at=now)
        tracker.record(2, "domain", "onboarding", "onboarding_start", created_at=now)
        tracker.record(1, "domain", "sub_gate", "sub_gate_shown", {"gate": "global"}, created_at=now)
        tracker.record(1, "domain", "sub_gate", "sub_gate_passed", {"gate": "global"}, created_at=now)
        tracker.record(2, "domain", "sub_gate", "sub_gate_shown", {"gate": "theme"}, created_at=now)
        tracker.record(2, "domain", "sub_gate", "sub_gate_failed", {"gate": "theme"}, created_at=now)
        tracker.record(1, "domain", "search", "search_executed", {"search_type": "group", "found": True}, created_at=now)
        tracker.record(2, "domain", "search", "search_executed", {"search_type": "teacher", "found": False}, created_at=now)
        tracker.record(1, "domain", "themes", "theme_selected", {"to": "winter"}, created_at=now)
        tracker.record(1, "button", "admin_panel", "stats_send_chart", created_at=now)
        tracker.record(9, "button", "schedule_day", "old_btn", created_at=now - timedelta(days=200))
        assert await tracker.flush() == 13

        stats = await get_event_analytics(udm.async_session_maker, days=7)
        assert stats["total_events"] == 12
        assert stats["unique_users"] == 2
        assert stats["onboarding"] == {"started": 2, "role_selected": 1, "group_selected": 1}
        assert stats["sub_gate"] == {"shown": 2, "passed": 1, "failed": 1}
        assert stats["search"] == {"total": 2, "not_found": 1}
        assert stats["theme_changes"] == 1
        assert all(code != "admin_panel" for code, _, _, _ in stats["top_features"])
        assert ("voenmeh404_post", 2) in stats["top_sources"]

        daily = await get_daily_active_from_events(
            udm.async_session_maker,
            now - timedelta(days=1),
            now + timedelta(days=1),
        )
        assert daily[now.strftime("%Y-%m-%d")] == 2

        dates, _, active = await udm.get_activity_history(days=3)
        assert len(dates) == 3
        assert active[-1] >= 2

        # Cover fallback branch in get_activity_history when event query fails
        with patch("core.user_data.get_daily_active_from_events", side_effect=RuntimeError("boom")):
            _, _, active_fallback = await udm.get_activity_history(days=2)
            assert len(active_fallback) == 2

        deleted = await cleanup_old_user_events(udm, retention_days=180)
        assert deleted == 1
        assert await cleanup_old_events(udm.async_session_maker, retention_days=180) == 0


class TestActivityLoggingMiddleware:
    @pytest.mark.asyncio
    async def test_callback_with_message_text_is_classified_as_button_not_text(self, udm):
        tracker = EventTracker(udm.async_session_maker, batch_size=100)
        mw = ActivityLoggingMiddleware(event_tracker=tracker)
        handler = AsyncMock(return_value="ok")

        user = SimpleNamespace(id=501, username="student1")
        cb_msg = SimpleNamespace(chat=SimpleNamespace(id=501), text="⚙️ Ещё\nВыберите действие")
        cb = SimpleNamespace(from_user=user, data="Qr33r6\x1dexport_ics", message=cb_msg)
        event = SimpleNamespace(message=None, edited_message=None, callback_query=cb, inline_query=None)

        dialog_mgr = SimpleNamespace(
            current_dialog=SimpleNamespace(__name__="ScheduleDialog"),
            current_context=lambda: SimpleNamespace(state="Schedule:more"),
        )
        data = {
            "user_info": SimpleNamespace(user_type="student", group="И464С"),
            "dialog_manager": dialog_mgr,
        }

        res = await mw(handler, event, data)
        assert res == "ok"
        assert data["event_tracker"] is tracker
        assert await tracker.flush() == 1

        stats = await get_event_analytics(udm.async_session_maker, days=1)
        assert stats["total_events"] == 1
        assert stats["top_features"][0][0] == "export_ics"

    @pytest.mark.asyncio
    async def test_callback_dialog_manager_edge_cases(self):
        mw = ActivityLoggingMiddleware()
        handler = AsyncMock(return_value="ok")
        user = SimpleNamespace(id=502, username="u")
        cb = SimpleNamespace(from_user=user, data="btn_theme", message=None)
        event = SimpleNamespace(message=None, edited_message=None, callback_query=cb, inline_query=None)

        # No dialog_manager
        await mw(handler, event, {})

        # dialog_manager with non-callable context and without current_dialog
        dm1 = SimpleNamespace(current_context=SimpleNamespace(state="SettingsMenu:choose_theme"))
        await mw(handler, event, {"dialog_manager": dm1})

        # dialog_manager whose current_context raises
        def _boom():
            raise RuntimeError("no ctx")

        dm2 = SimpleNamespace(current_dialog=SimpleNamespace(__name__="D"), current_context=_boom)
        await mw(handler, event, {"dialog_manager": dm2})

        # dialog_manager without current_context at all
        dm3 = SimpleNamespace()
        await mw(handler, event, {"dialog_manager": dm3})

    @pytest.mark.asyncio
    async def test_commands_text_inline_unknown_and_errors(self, udm):
        tracker = EventTracker(udm.async_session_maker, batch_size=100)
        mw = ActivityLoggingMiddleware(event_tracker=tracker)
        handler = AsyncMock(return_value="ok")
        user = SimpleNamespace(id=601, username="u601")

        for cmd in ["/start utm_test", "/help", "/about", "/admin", "/feedback", "/find", "/settings", "/weird", "/"]:
            msg = SimpleNamespace(from_user=user, text=cmd, chat=SimpleNamespace(id=601))
            ev = SimpleNamespace(message=msg, edited_message=None, callback_query=None, inline_query=None)
            await mw(handler, ev, {})

        # Plain text message
        txt_msg = SimpleNamespace(from_user=user, text="О735Б", chat=SimpleNamespace(id=601))
        await mw(handler, SimpleNamespace(message=txt_msg, edited_message=None, callback_query=None, inline_query=None), {})

        # Inline query
        iq = SimpleNamespace(from_user=user, query="О735Б")
        await mw(handler, SimpleNamespace(message=None, edited_message=None, callback_query=None, inline_query=iq), {})

        # Unknown empty event & non-int user_id
        await mw(handler, SimpleNamespace(message=None, edited_message=None, callback_query=None, inline_query=None), {})
        str_user_msg = SimpleNamespace(
            from_user=SimpleNamespace(id="abc", username="x"),
            text="hi",
            chat=SimpleNamespace(id=1),
        )
        await mw(
            handler,
            SimpleNamespace(message=str_user_msg, edited_message=None, callback_query=None, inline_query=None),
            {},
        )

        # MagicMock text / callback skipped
        mm_msg = SimpleNamespace(from_user=user, text="<MagicMock name='t'>", chat=SimpleNamespace(id=601))
        await mw(handler, SimpleNamespace(message=mm_msg, edited_message=None, callback_query=None, inline_query=None), {})

        # Handler error with event_tracker
        failing = AsyncMock(side_effect=ValueError("bad input"))
        txt_ev = SimpleNamespace(message=txt_msg, edited_message=None, callback_query=None, inline_query=None)
        with pytest.raises(ValueError, match="bad input"):
            await mw(failing, txt_ev, {})

        # Handler error without event_tracker
        mw_no_tracker = ActivityLoggingMiddleware()
        with pytest.raises(ValueError, match="bad input"):
            await mw_no_tracker(failing, txt_ev, {})

        assert await tracker.flush() > 0

    @pytest.mark.asyncio
    async def test_memory_pruning_branches(self):
        mw = ActivityLoggingMiddleware()
        handler = AsyncMock(return_value="ok")
        now_wall = time.time()
        mw.last_user_actions = {str(i): now_wall for i in range(10001)}
        now_mono = time.monotonic()
        mw.active_sessions = {str(i): now_mono - 7200 for i in range(1001)}
        mw._last_session_cleanup = now_mono - 120.0

        user = SimpleNamespace(id=99999, username="prune")
        msg = SimpleNamespace(from_user=user, text="/start", chat=SimpleNamespace(id=99999))
        ev = SimpleNamespace(message=msg, edited_message=None, callback_query=None, inline_query=None)
        await mw(handler, ev, {})
        assert len(mw.active_sessions) == 1

        # Cleanup skipped when < 60s elapsed
        mw.active_sessions = {str(i): now_mono for i in range(1001)}
        await mw(handler, ev, {})
        assert len(mw.active_sessions) >= 1001


class TestAdminAnalyticsScreen:
    @pytest.mark.asyncio
    async def test_period_selected_and_formatting(self):
        mgr = MagicMock()
        mgr.dialog_data = {}
        await on_analytics_period_selected(MagicMock(), MagicMock(), mgr, "30")
        assert mgr.dialog_data["analytics_period"] == 30

        empty_text = format_event_analytics_text({}, "Неделя")
        assert "Пока нет событий за период" in empty_text
        assert "Нет UTM-источников за период" in empty_text

        rich_text = format_event_analytics_text(
            {
                "total_events": 42,
                "unique_users": 10,
                "dau_1d": 5,
                "wau_7d": 10,
                "mau_30d": 20,
                "top_features": [("themes", "Темы оформления", 15, 7)],
                "onboarding": {"started": 10, "role_selected": 8, "group_selected": 6},
                "sub_gate": {"shown": 10, "passed": 5, "failed": 2},
                "search": {"total": 10, "not_found": 2},
                "theme_changes": 4,
                "top_sources": [("voenmeh404", 5)],
            },
            "Месяц",
        )
        assert "Темы оформления" in rich_text
        assert "60.0%" in rich_text
        assert "50.0%" in rich_text
        assert "20.0%" in rich_text
        assert "voenmeh404" in rich_text

    @pytest.mark.asyncio
    async def test_get_analytics_data_variants(self, udm):
        # Missing session_factory
        mgr_no_db = MagicMock()
        mgr_no_db.middleware_data = {"user_data_manager": SimpleNamespace()}
        mgr_no_db.dialog_data = {}
        res_no_db = await get_analytics_data(mgr_no_db)
        assert "недоступна" in res_no_db["analytics_text"]

        # Valid DB
        mgr_ok = MagicMock()
        mgr_ok.middleware_data = {"user_data_manager": udm}
        mgr_ok.dialog_data = {"analytics_period": 7}
        res_ok = await get_analytics_data(mgr_ok)
        assert res_ok["period"] == 7
        assert "Продуктовая аналитика" in res_ok["analytics_text"]

        # Query error
        with patch("bot.dialogs.admin_menu.get_event_analytics", side_effect=RuntimeError("sql err")):
            res_err = await get_analytics_data(mgr_ok)
            assert "Не удалось загрузить" in res_err["analytics_text"]

    @pytest.mark.asyncio
    async def test_broadcast_records_domain_event(self, udm):
        tracker = EventTracker(udm.async_session_maker, batch_size=100)
        cb = AsyncMock()
        cb.from_user = SimpleNamespace(id=777)
        mgr = MagicMock()
        mgr.middleware_data = {"bot": AsyncMock(), "user_data_manager": udm, "event_tracker": tracker}
        mgr.dialog_data = {
            "broadcast_payload": {"kind": "text", "text": "Hello"},
            "broadcast_user_ids": [1, 2],
            "broadcast_target": "all",
        }
        mgr.switch_to = AsyncMock()
        with patch("bot.dialogs.admin_menu.send_message_task") as mock_task:
            await on_confirm_broadcast_send(cb, MagicMock(), mgr)
            await asyncio.sleep(0.05)
            assert mock_task.send.call_count == 2
        assert tracker.pending_count == 1
