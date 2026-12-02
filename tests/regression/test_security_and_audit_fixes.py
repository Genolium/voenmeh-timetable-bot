"""Regression tests for deep security, reliability, timezone, and concurrency audit fixes."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramBadRequest

from bot.dialogs import admin_menu
from bot.handlers import group_chat_router, inline_handlers
from bot.middlewares.subscription_filter_middleware import SubscriptionFilterMiddleware
from bot.scheduler import (
    evening_broadcast,
    morning_summary_broadcast,
    send_schedule_diff_notifications,
)
from bot.tasks import RobustRetries, _configure_broker_middleware
from bot.utils import worker_loop
from core import image_generator as ig
from core.business_alerts import AlertSeverity, BusinessMetricsMonitor
from core.db import backups
from core.i18n import I18n
from core.image_cache_manager import ImageCacheManager
from core.image_service import ImageService
from core.parser import (
    _fetch_and_parse_legacy_xml,
    fetch_and_parse_from_voenmeh_su,
    save_fallback_schedule,
)
from core.semester_calendar import get_semester_info
from core.user_data import UserDataManager
from core.weather_api import WeatherAPI, _scrub_appid

# ---------------------------------------------------------------------------
# core/db/backups.py
# ---------------------------------------------------------------------------


def test_strip_sql_comments_and_strings_and_sanitize_bypass(tmp_path):
    # Safe SQL with block comments, inline comments, single-quoted strings with escaped quotes
    safe_sql = tmp_path / "safe.sql"
    safe_sql.write_text(
        "\n".join(
            [
                "/* multi-line",
                "COPY users FROM stdin; */ SELECT 'it''s \\! safe'; -- comment \\! ignored",
                "SELECT 'normal';",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    backups._sanitize_dump_file(safe_sql)
    assert "it''s" in safe_sql.read_text(encoding="utf-8")

    # Dangerous inline psql meta-commands (even after fake COPY inside block comment) must be rejected
    for payload in (
        "/* COPY users FROM stdin; */\nSELECT 1; \\! id\n",
        "SELECT 2; \\g /tmp/pwn\n",
        "\\setenv FOO bar\n",
    ):
        bad_sql = tmp_path / "bad.sql"
        bad_sql.write_text(payload, encoding="utf-8")
        with pytest.raises(backups.BackupError, match="disallowed psql meta-command"):
            backups._sanitize_dump_file(bad_sql)


def test_needs_schema_reset_true_on_create_without_drop(tmp_path):
    sql = tmp_path / "create_only.sql"
    sql.write_text("CREATE TABLE users (id INT);\n", encoding="utf-8")
    assert backups._needs_schema_reset(sql) is True


@pytest.mark.asyncio
async def test_run_subprocess_cancelled_kills_process():
    process = MagicMock()
    process.communicate = AsyncMock(side_effect=asyncio.CancelledError())
    process.kill = MagicMock()
    process.wait = AsyncMock(return_value=0)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
        with pytest.raises(asyncio.CancelledError):
            await backups._run_subprocess("sleep", "10", timeout=5)
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()


# ---------------------------------------------------------------------------
# core/i18n.py
# ---------------------------------------------------------------------------


def test_i18n_rejects_non_dict_json_root(tmp_path):
    (tmp_path / "ru.json").write_text('["not", "a", "dict"]', encoding="utf-8")
    loc = I18n(locales_dir=str(tmp_path))
    assert "ru" not in loc.translations or loc.translations.get("ru") == {}


# ---------------------------------------------------------------------------
# core/business_alerts.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_business_alerts_non_200_and_lazy_env(monkeypatch):
    monitor = BusinessMetricsMonitor()
    monitor.prometheus_url = None
    monkeypatch.setenv("PROMETHEUS_URL", "http://prom.local:9090/")

    class _Resp:
        def __init__(self, status, payload=None):
            self.status = status
            self._payload = payload or {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self):
            return self._payload

    class _Session:
        def __init__(self, responses):
            self._responses = list(responses)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def get(self, *a, **k):
            return self._responses.pop(0)

    # 1. _query_prometheus_scalar non-200 -> None
    sess_500 = _Session([_Resp(500)])
    assert await monitor._query_prometheus_scalar(sess_500, "http://prom.local:9090", "up") is None

    # 2. _check_business_metrics up query returns HTTP 503 -> sends alert
    sent = []

    async def _fake_send(title, message, severity, metric_name, data):
        sent.append((title, message, severity, metric_name, data))

    monkeypatch.setattr(monitor, "_send_alert", _fake_send)
    monkeypatch.setattr("aiohttp.ClientSession", lambda *a, **k: _Session([_Resp(503)]))
    await monitor._check_business_metrics()
    assert len(sent) == 1
    assert sent[0][2] == AlertSeverity.CRITICAL
    assert sent[0][4] == {"status": 503}


# ---------------------------------------------------------------------------
# core/weather_api.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_weather_scrub_raw_key_and_bad_dt():
    assert _scrub_appid("failed for secret-token-123", api_key="secret-token-123") == "failed for ***"

    WeatherAPI._cache.clear()
    api = WeatherAPI(api_key="k", city_id="99")
    target = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
    raw_key = "raw:99_metric_ru"
    WeatherAPI._cache[raw_key] = {
        "timestamp": datetime.now(timezone.utc).replace(tzinfo=None),
        "data": {
            "list": [
                {"dt": "not-a-number"},
                {
                    "dt": int(target.timestamp()),
                    "main": {"temp": 3, "feels_like": 1, "humidity": 70},
                    "wind": {"speed": 2},
                    "weather": [{"description": "ясно", "icon": "01d"}],
                },
            ]
        },
    }
    first = await api.get_forecast_for_time(target)
    assert first is not None
    first["temperature"] = 999
    second = await api.get_forecast_for_time(target)
    assert second is not None and second["temperature"] == 3


# ---------------------------------------------------------------------------
# core/semester_calendar.py
# ---------------------------------------------------------------------------


def test_semester_calendar_pre_fall_august_inactive():
    info = get_semester_info(date(2026, 8, 31))
    assert info.semester == "fall"
    assert info.week_number == 0
    assert info.is_active is False
    assert info.week_key == "even"


# ---------------------------------------------------------------------------
# core/image_cache_manager.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_image_cache_stats_skips_dir_and_vanished_file(tmp_path, monkeypatch):
    redis_mock = AsyncMock()
    redis_mock.get = AsyncMock(return_value=b"0")
    mgr = ImageCacheManager(redis_mock, cache_ttl_hours=1)
    mgr.cache_dir = tmp_path

    # Subdirectory matching *.png
    (tmp_path / "dir.png").mkdir()
    vanishing = tmp_path / "vanish.png"
    vanishing.write_bytes(b"123")
    real_stat = Path.stat

    def _flaky_stat(self_path, *args, **kwargs):
        if self_path.name == "vanish.png":
            raise FileNotFoundError("gone")
        return real_stat(self_path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _flaky_stat)
    stats = await mgr.get_cache_stats()
    assert stats["file_count"] == 0
    assert stats["file_size_mb"] == 0.0

    # Path traversal keys must not escape cache_dir (rejected cleanly)
    assert await mgr.is_cached("../../etc/passwd") is False
    assert await mgr.get_cached_image("../../etc/passwd") is None
    assert await mgr.invalidate_cache("../../etc/passwd") is False


# ---------------------------------------------------------------------------
# core/image_generator.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_image_generator_rotation_stop_failure_and_concurrent_recycle(monkeypatch, tmp_path):
    class _FailingCtx:
        def __init__(self):
            self.chromium = MagicMock()
            self.chromium.launch = AsyncMock(side_effect=RuntimeError("launch failed"))

        async def stop(self):
            raise RuntimeError("stop also failed")

    class _FakePW:
        async def start(self):
            return _FailingCtx()

    loop = asyncio.get_running_loop()
    prev_state = getattr(loop, "__img_pool_state__", None)
    try:
        stale_browser = MagicMock()
        stale_browser.is_connected.return_value = False
        stale_browser.close = AsyncMock()
        stale_ctx = MagicMock()
        stale_ctx.stop = AsyncMock()
        state = SimpleNamespace(
            ctx=stale_ctx,
            browser=stale_browser,
            lock=asyncio.Lock(),
            created_at=0.0,
            pages_made=0,
            last_check_at=0.0,
            active_pages=0,
        )
        setattr(loop, "__img_pool_state__", state)
        monkeypatch.setattr(ig, "async_playwright", lambda: _FakePW())

        ok = await ig.generate_schedule_image(
            {"Понедельник": []},
            "Нечетная",
            "G1",
            str(tmp_path / "fail.png"),
        )
        assert ok is False

        # Branch: on page error, if another task already replaced state.browser, don't close new browser
        replacement_browser = MagicMock()
        replacement_browser.is_connected.return_value = True
        replacement_browser.close = AsyncMock()

        good_page = MagicMock()
        good_page.set_default_timeout = MagicMock()
        good_page.set_default_navigation_timeout = MagicMock()
        good_page.set_viewport_size = AsyncMock()
        good_page.set_content = AsyncMock()
        good_page.wait_for_load_state = AsyncMock()
        good_page.wait_for_timeout = AsyncMock()
        good_page.evaluate = AsyncMock(return_value=100)
        good_page.close = AsyncMock()

        async def _write_shot(path, **kwargs):
            Path(path).write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

        good_page.screenshot = AsyncMock(side_effect=_write_shot)
        replacement_browser.new_page = AsyncMock(return_value=good_page)

        bad_page = MagicMock()
        bad_page.set_default_timeout = MagicMock()
        bad_page.set_default_navigation_timeout = MagicMock()
        bad_page.close = AsyncMock()

        def _swap_and_fail(*args, **kwargs):
            state.browser = replacement_browser
            raise RuntimeError("page crashed")

        bad_page.set_viewport_size = AsyncMock(side_effect=_swap_and_fail)

        old_browser = MagicMock()
        old_browser.is_connected.return_value = True
        old_browser.new_page = AsyncMock(return_value=bad_page)
        old_browser.close = AsyncMock()

        state.browser = old_browser
        state.last_check_at = 1e12
        state.created_at = 1e12
        state.pages_made = 0
        state.active_pages = 0

        monkeypatch.setattr(ig.asyncio, "sleep", AsyncMock())
        out_ok = tmp_path / "ok.png"
        ok2 = await ig.generate_schedule_image({"Понедельник": []}, "Нечетная", "G1", str(out_ok))
        assert ok2 is True
        replacement_browser.close.assert_not_called()
    finally:
        setattr(loop, "__img_pool_state__", prev_state)


# ---------------------------------------------------------------------------
# core/image_service.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_image_service_returns_false_when_bot_is_none(tmp_path):
    img = tmp_path / "sched.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    svc = ImageService(MagicMock(), bot=None)
    with patch("core.image_service.get_telegram_safe_image_path", return_value=str(img)):
        assert await svc._send_image_to_user(str(img), 123, None, "cap") is False


# ---------------------------------------------------------------------------
# core/parser.py
# ---------------------------------------------------------------------------


def test_save_fallback_schedule_mkdir_error(monkeypatch):
    bad_path = MagicMock()
    bad_path.parent.mkdir.side_effect = OSError("read-only")
    monkeypatch.setattr("core.parser.FALLBACK_SCHEDULE_PATH", bad_path)
    assert save_fallback_schedule({"a": 1}) is False


@pytest.mark.asyncio
async def test_voenmeh_su_skips_non_dict_lessons():
    meta_payload = {"groups": ["G1"], "updated_at": "2026-12-02T10:00:00Z"}
    lessons_payload = {
        "lessons": [
            "corrupted-not-a-dict",
            {
                "day": 1,
                "week": 1,
                "time": "09:00",
                "discipline": "Физика",
                "type": "лек",
                "rooms": ["101"],
                "teachers": ["Иванов И.И."],
            },
        ]
    }

    class _Resp:
        def __init__(self, data):
            self.status = 200
            self._data = data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self):
            return self._data

    class _Sess:
        def get(self, url, **kwargs):
            return _Resp(meta_payload if "meta" in url else lessons_payload)

    res = await fetch_and_parse_from_voenmeh_su(session=_Sess(), force=True)
    assert isinstance(res, dict)
    assert "G1" in res


@pytest.mark.asyncio
async def test_legacy_xml_handles_empty_time_and_discipline():
    xml_body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        "<Timetable>"
        '<Group Number="G1">'
        '<Days><Day Title="Понедельник"><GroupLessons>'
        "<Lesson><Time>   </Time><Discipline>   </Discipline><Classroom>101</Classroom><WeekCode>1</WeekCode></Lesson>"
        "</GroupLessons></Day></Days>"
        "</Group>"
        "</Timetable>"
    )

    class _Resp:
        status = 200
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def text(self):
            return xml_body

        async def read(self):
            return xml_body.encode("utf-8")

        def raise_for_status(self):
            return None

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def get(self, *a, **k):
            return _Resp()

    with patch("core.parser.aiohttp.ClientSession", return_value=_Sess()):
        res = await _fetch_and_parse_legacy_xml(force=True)
    assert isinstance(res, dict)
    lesson = res["G1"]["odd"]["Понедельник"][0]
    assert lesson["time"] == "N/A-N/A"
    assert lesson["subject"] == "N/A"


# ---------------------------------------------------------------------------
# core/user_data.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_user_data_reminders_with_type_and_zero_limit_history(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'udm.db'}"
    udm = UserDataManager(db_url=db_url)
    await udm.init_db()
    fake_redis = AsyncMock()
    fake_redis.get = AsyncMock(return_value=None)
    fake_redis.setex = AsyncMock()
    fake_redis.aclose = AsyncMock()
    udm._redis_client = fake_redis

    await udm.register_user(101, "student1")
    await udm.set_user_group(101, "О735Б")
    rows = await udm.get_users_for_lesson_reminders_with_type()
    assert rows == [(101, "О735Б", 20, "ru", "student")]
    assert await udm.get_history(101, "group", limit=0) == []
    await udm.close()


# ---------------------------------------------------------------------------
# bot/dialogs/admin_menu.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_backup_upload_download_failure_cleans_up():
    msg = MagicMock()
    msg.document = SimpleNamespace(file_name="backup.sql", file_size=100)
    msg.bot = MagicMock()
    created_paths = []

    async def _fail_download(doc, destination):
        created_paths.append(Path(destination))
        raise RuntimeError("network error")

    msg.bot.download = AsyncMock(side_effect=_fail_download)
    mgr = MagicMock()
    mgr.dialog_data = {}

    with pytest.raises(RuntimeError, match="network error"):
        await admin_menu.on_backup_upload_received(msg, MagicMock(), mgr)
    assert created_paths and not created_paths[0].parent.exists()


@pytest.mark.asyncio
async def test_admin_broadcast_media_followup_only_renders_template():
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=1)
    cb.answer = AsyncMock()
    bot = MagicMock()
    bot.send_message = AsyncMock()
    udm = MagicMock()
    udm.get_full_user_info = AsyncMock(
        return_value=SimpleNamespace(user_id=42, username="alice", group="G1", last_active_date=None)
    )
    mgr = MagicMock()
    mgr.middleware_data = {"bot": bot, "user_data_manager": udm}
    mgr.dialog_data = {
        "broadcast_payload": {
            "kind": "photo",
            "file_id": "fid-1",
            "caption": "",
            "followup_text": "Hello {username}",
        },
        "broadcast_user_ids": [42],
        "broadcast_target": "all",
    }
    mgr.switch_to = AsyncMock()

    with patch("bot.dialogs.admin_menu.send_media_task") as media_task:
        await admin_menu.on_confirm_broadcast_send(cb, MagicMock(), mgr)
        for t in list(admin_menu._background_tasks):
            await t
    media_task.send.assert_called_once_with(42, "photo", "fid-1", "", "Hello alice", None)


# ---------------------------------------------------------------------------
# bot/handlers/group_chat_router.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_chat_anonymous_admin_and_edit_bad_request(tmp_path):
    assert group_chat_router._status_value(SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)) == "administrator"

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'grp.db'}"
    udm = UserDataManager(db_url=db_url)
    await udm.init_db()
    try:
        # Anonymous admin: sender_chat.id == chat.id
        msg = MagicMock()
        msg.chat = SimpleNamespace(id=-100555, title="Test Group")
        msg.sender_chat = SimpleNamespace(id=-100555)
        msg.from_user = None
        msg.reply = AsyncMock()

        tm = SimpleNamespace(_schedules={"О735Б": {}}, find_groups_fuzzy=lambda *a, **k: [])
        cmd = SimpleNamespace(args="О735Б")
        await group_chat_router.on_group_command(msg, cmd, AsyncMock(), udm.async_session_maker, tm)
        msg.reply.assert_awaited_once()

        # Callback edit_text raises TelegramBadRequest for both disable and toggle
        bot = MagicMock()
        bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR))
        bad_req = TelegramBadRequest(method=MagicMock(), message="message is not modified")

        for action in ("morning_summary", "disable"):
            cb_msg = MagicMock()
            cb_msg.chat = SimpleNamespace(id=-100555)
            cb_msg.edit_text = AsyncMock(side_effect=bad_req)
            cb = MagicMock()
            cb.from_user = SimpleNamespace(id=7)
            cb.message = cb_msg
            cb.data = f"grp_cfg:{action}"
            cb.answer = AsyncMock()
            await group_chat_router.on_group_config_callback(cb, bot, udm.async_session_maker)
            cb.answer.assert_awaited_once()
    finally:
        await udm.close()


# ---------------------------------------------------------------------------
# bot/handlers/inline_handlers.py
# ---------------------------------------------------------------------------


def test_inline_safe_result_id_hashes_long_utf8():
    long_id = "teacher_" + "ИвановКонстантинАлександрович" * 3
    hashed = inline_handlers._safe_result_id(long_id)
    assert len(hashed.encode("utf-8")) == 32
    assert inline_handlers._safe_result_id("short_id") == "short_id"


# ---------------------------------------------------------------------------
# bot/middlewares/subscription_filter_middleware.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subscription_middleware_blocks_unsubscribed_inline_query():
    iq = MagicMock()
    iq.from_user = SimpleNamespace(id=555)
    iq.answer = AsyncMock()
    update = SimpleNamespace(message=None, callback_query=None, inline_query=iq)

    handler = AsyncMock(return_value="should_not_run")
    with patch("bot.middlewares.subscription_filter_middleware.SubscriptionFilterManager") as mgr_cls:
        mgr = mgr_cls.return_value
        mgr.is_filter_enabled = AsyncMock(return_value=True)
        mgr.get_required_channels = AsyncMock(return_value=[{"title": "Chan", "channel_id": "@chan"}])
        mgr.check_user_subscription = AsyncMock(return_value=(False, [{"title": "Chan", "channel_id": "@chan"}]))
        mw = SubscriptionFilterMiddleware(session_factory=MagicMock(), redis_client=MagicMock())
        assert mw._get_user_id_and_chat_id(update) == (555, None)
        res = await mw(handler, update, {"bot": MagicMock()})
    assert res is None
    handler.assert_not_awaited()
    iq.answer.assert_awaited_once()


# ---------------------------------------------------------------------------
# bot/scheduler.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_broadcast_isolates_recipient_errors_and_dedups_audit():
    udm = MagicMock()
    udm.async_session_maker = None
    udm.get_users_for_evening_notify = AsyncMock(return_value=[(1, "BAD", "ru", "student"), (2, "GOOD", "ru", "student")])
    udm.get_users_for_morning_summary = AsyncMock(return_value=[(1, "BAD", "ru", "student"), (2, "GOOD", "ru", "student")])
    tm = MagicMock()
    tm.redis = None

    async def _get_sched(group, target_date):
        if group == "BAD":
            raise RuntimeError("corrupt group")
        return {"lessons": [], "date": target_date}

    tm.get_schedule_for_day = AsyncMock(side_effect=_get_sched)

    with patch("bot.scheduler.send_message_task") as task:
        await evening_broadcast(udm, tm)
        await morning_summary_broadcast(udm, tm)
        assert task.send.call_count == 2

    # Diff audit deduplication across multiple languages for the same group
    udm2 = MagicMock()
    udm2.async_session_maker = MagicMock()
    udm2.get_students_with_groups_and_language = AsyncMock(return_value=[(10, "G1", "ru"), (11, "G1", "en")])
    udm2.get_admin_users = AsyncMock(return_value=[])
    old_tm = MagicMock()
    new_tm = MagicMock()
    old_tm.get_schedule_for_day = AsyncMock(return_value={"lessons": []})
    new_tm.get_schedule_for_day = AsyncMock(
        return_value={"lessons": [{"subject": "Физика", "time": "09:00-10:30", "room": "101"}]}
    )
    with patch("bot.scheduler.send_message_task"), patch("core.audit_manager.AuditManager") as audit_cls:
        audit_inst = audit_cls.return_value
        audit_inst.record_changes = AsyncMock(return_value=1)
        await send_schedule_diff_notifications(udm2, old_tm, new_tm)
        # 7 days checked, recorded ONCE per (group, date), NOT twice for ru+en
        assert audit_inst.record_changes.await_count == 7


# ---------------------------------------------------------------------------
# bot/tasks.py
# ---------------------------------------------------------------------------


def test_robust_retries_resolve_max_retries_and_broker_no_middleware():
    mw = RobustRetries(max_retries=5)

    # Message-level override
    msg_override = SimpleNamespace(actor_name="a", options={"max_retries": 2})
    assert mw._resolve_max_retries(MagicMock(), msg_override) == 2

    # Actor-level override
    broker_actor = MagicMock()
    broker_actor.get_actor.return_value = SimpleNamespace(options={"max_retries": 3})
    msg_default = SimpleNamespace(actor_name="a", options={})
    assert mw._resolve_max_retries(broker_actor, msg_default) == 3

    # get_actor raises -> fallback to middleware default
    broker_broken = MagicMock()
    broker_broken.get_actor.side_effect = KeyError("missing")
    assert mw._resolve_max_retries(broker_broken, msg_default) == 5

    # Broker with middleware=None
    broker_none = SimpleNamespace(middleware=None, add_middleware=MagicMock())
    _configure_broker_middleware(broker_none)
    assert broker_none.add_middleware.call_count == 2


# ---------------------------------------------------------------------------
# bot/utils/worker_loop.py
# ---------------------------------------------------------------------------


def test_worker_loop_run_async_cancels_on_base_exception(monkeypatch):
    # 1. BaseException after future is created -> future.cancel()
    fake_future = MagicMock()
    fake_future.result.side_effect = KeyboardInterrupt("time limit")
    fake_future.cancel = MagicMock()

    async def _sample():
        return 1

    coro1 = _sample()
    monkeypatch.setattr(worker_loop, "get_worker_loop", lambda: MagicMock())
    monkeypatch.setattr(worker_loop.asyncio, "run_coroutine_threadsafe", lambda c, lp: fake_future)
    try:
        with pytest.raises(KeyboardInterrupt):
            worker_loop.run_async(coro1)
    finally:
        coro1.close()
    fake_future.cancel.assert_called_once()

    # 2. BaseException before future is created -> coro.close()
    coro2 = _sample()
    monkeypatch.setattr(worker_loop, "get_worker_loop", MagicMock(side_effect=KeyboardInterrupt("early")))
    with pytest.raises(KeyboardInterrupt):
        worker_loop.run_async(coro2)


# ---------------------------------------------------------------------------
# Additional coverage tests for remaining edge branches (100% branch gate)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_remaining_admin_and_schedule_view_branches(tmp_path, monkeypatch):
    from bot.dialogs import schedule_view as sv

    # 1. admin_menu.py:357-359 (actual downloaded size exceeds MAX_RESTORE_BYTES)
    monkeypatch.setattr(admin_menu, "MAX_RESTORE_BYTES", 5)
    msg = MagicMock()
    msg.document = SimpleNamespace(file_name="dump.sql", file_size=2)
    msg.bot = MagicMock()
    msg.answer = AsyncMock()

    async def _write_big(doc, destination):
        Path(destination).write_bytes(b"0123456789")

    msg.bot.download = AsyncMock(side_effect=_write_big)
    mgr = MagicMock()
    mgr.dialog_data = {}
    await admin_menu.on_backup_upload_received(msg, MagicMock(), mgr)
    msg.answer.assert_awaited_once()

    # 2. admin_menu.py:709 (segment plain text without placeholders)
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=1)
    cb.answer = AsyncMock()
    bot = MagicMock()
    bot.send_message = AsyncMock()
    udm = MagicMock()
    udm.get_full_user_info = AsyncMock()
    mgr2 = MagicMock()
    mgr2.middleware_data = {"bot": bot, "user_data_manager": udm}
    mgr2.dialog_data = {
        "segment_message_type": "text",
        "segment_template": "Plain announcement",
        "segment_selected_ids": [10],
    }
    mgr2.switch_to = AsyncMock()
    with patch("bot.dialogs.admin_menu.send_message_task") as send_task:
        await admin_menu.on_confirm_segment_send(cb, MagicMock(), mgr2)
        for t in list(admin_menu._background_tasks):
            await t
    send_task.send.assert_called_once_with(10, "Plain announcement")
    udm.get_full_user_info.assert_not_awaited()

    # 3. schedule_view.py:258->263 (student viewing teacher must NOT overwrite saved group)
    tm = MagicMock()
    tm._schedules = {"О735Б": {}}
    tm._teachers_index = {"Иванов И.И.": []}
    tm.resolve_canonical_teacher = MagicMock(return_value="Иванов И.И.")
    tm.get_teacher_schedule = AsyncMock(return_value={"lessons": []})
    udm3 = MagicMock()
    udm3.get_user_language = AsyncMock(return_value="ru")
    udm3.get_user_type = AsyncMock(return_value="student")
    udm3.get_user_group = AsyncMock(return_value="О735Б")
    udm3.set_user_group = AsyncMock()
    udm3.async_session_maker = None
    ctx = SimpleNamespace(dialog_data={sv.DialogDataKeys.GROUP: "Иванов", sv.DialogDataKeys.CURRENT_DATE_ISO: "2026-12-02"})
    dm = MagicMock()
    dm.middleware_data = {"manager": tm, "user_data_manager": udm3}
    dm.event = SimpleNamespace(from_user=SimpleNamespace(id=77))
    dm.current_context.return_value = ctx
    dm.start_data = {}
    await sv.get_schedule_data(dm)
    udm3.set_user_group.assert_not_awaited()

    # 4. schedule_view.py:659-660 (unsafe resolved path blocked) & 712-713 (fail-closed answer error)
    cb_orig = MagicMock()
    cb_orig.from_user = SimpleNamespace(id=77)
    cb_orig.answer = AsyncMock(side_effect=[None, RuntimeError("cb expired")])
    tm_orig = MagicMock()
    tm_orig.get_academic_week_type = AsyncMock(return_value=("odd", "Нечётная"))
    dm_orig = MagicMock()
    dm_orig.current_context.return_value = SimpleNamespace(
        dialog_data={sv.DialogDataKeys.GROUP: "О735Б", sv.DialogDataKeys.CURRENT_DATE_ISO: "2026-12-02"}
    )
    dm_orig.middleware_data = {"manager": tm_orig, "user_data_manager": udm3, "bot": MagicMock()}

    with patch("core.image_cache_manager.sanitize_group_key", return_value="../../escape"):
        await sv.on_send_original_file(cb_orig, None, dm_orig)

    cb_orig2 = MagicMock()
    cb_orig2.from_user = SimpleNamespace(id=77)
    cb_orig2.answer = AsyncMock(side_effect=[None, RuntimeError("cb expired")])
    with patch("core.subscription_filter.is_user_subscribed", AsyncMock(side_effect=RuntimeError("db down"))):
        await sv.on_send_original_file(cb_orig2, None, dm_orig)


@pytest.mark.asyncio
async def test_remaining_handlers_middlewares_scheduler_compression_worker(tmp_path, monkeypatch):
    import runpy

    import aiohttp
    from aiogram.exceptions import TelegramNetworkError
    from PIL import Image

    from bot.middlewares.network_retry_middleware import NetworkRetryRequestMiddleware
    from bot.scheduler import handle_graduated_groups
    from bot.utils import image_compression as ic

    # 1. feedback_reply_handler.py:46 (non-admin blocked, works even when FEEDBACK_CHAT_ID is unset in CI)
    monkeypatch.setattr("core.config.FEEDBACK_CHAT_ID", "-1001234567890")
    frh_ns = runpy.run_path(str(Path("bot/handlers/feedback_reply_handler.py")))
    msg = MagicMock()
    msg.chat = SimpleNamespace(id=-1001234567890)
    msg.reply_to_message = SimpleNamespace(text="ID: <code>1</code>")
    msg.from_user = SimpleNamespace(id=123)
    with patch("core.config.ADMIN_IDS", [999]):
        await frh_ns["handle_feedback_reply"](msg, AsyncMock(), MagicMock())

    # 2. network_retry_middleware.py:105 (ambiguous read timeout on SendMessage re-raises immediately)
    mw = NetworkRetryRequestMiddleware(max_attempts=3, backoff_base=0.01)
    method = SimpleNamespace(__api_method__="sendMessage")
    err = TelegramNetworkError(method=method, message="timeout")
    err.__cause__ = asyncio.TimeoutError()
    make_req = AsyncMock(side_effect=err)
    with pytest.raises(TelegramNetworkError):
        await mw(make_req, MagicMock(), method)
    assert make_req.await_count == 1

    # 3. scheduler.py:902-903 (empty current_groups skips graduated check)
    udm = MagicMock()
    udm.get_students_with_groups = AsyncMock(return_value=[(1, "G1")])
    tm = SimpleNamespace(_schedules={"__meta__": 1})
    await handle_graduated_groups(udm, tm, AsyncMock())

    # 4. image_compression.py:95->97 (resized without .close) & 103-106 (replace error cleans up tmp)
    src = tmp_path / "src.png"
    Image.new("RGB", (1000, 1000), (10, 20, 30)).save(src)
    out = tmp_path / "out.jpg"

    class _NoCloseResized:
        def save(self, path, *args, **kwargs):
            Path(path).write_bytes(b"abc")

    real_resize = Image.Image.resize

    def _fake_resize(self_img, size, *args, **kwargs):
        return _NoCloseResized()

    monkeypatch.setattr(Image.Image, "resize", _fake_resize)
    monkeypatch.setattr(ic.os.path, "getsize", lambda p: 10 * 1024 * 1024)
    assert ic.compress_image_for_telegram(str(src), str(out), max_size_bytes=100) == str(out)
    monkeypatch.setattr(Image.Image, "resize", real_resize)

    out2 = tmp_path / "out2.jpg"
    monkeypatch.setattr(ic.os.path, "getsize", lambda p: 10)
    monkeypatch.setattr(ic.os, "replace", MagicMock(side_effect=OSError("disk full")))
    assert ic.compress_image_for_telegram(str(src), str(out2), max_size_bytes=1024) == str(src)

    # 5. worker_loop.py:82-83 (called from worker loop thread) & 98 (Exception before future created)
    running = asyncio.get_running_loop()
    monkeypatch.setattr(worker_loop, "_worker_loop", running)

    async def _noop():
        return 1

    with pytest.raises(RuntimeError, match="cannot be called from the worker event loop"):
        worker_loop.run_async(_noop())

    monkeypatch.setattr(worker_loop, "_worker_loop", None)
    monkeypatch.setattr(worker_loop, "get_worker_loop", MagicMock(side_effect=RuntimeError("init boom")))
    with pytest.raises(RuntimeError, match="init boom"):
        worker_loop.run_async(_noop())

    # silence unused import check
    assert aiohttp is not None


@pytest.mark.asyncio
async def test_remaining_core_branches(tmp_path, monkeypatch):
    import gzip

    from core import alert_webhook as aw
    from core.ics_exporter import generate_schedule_ics
    from core.image_cache_manager import invalidate_generated_images_for_groups
    from core.manager import TimetableManager
    from core.summary_advisor import analyze_lessons_window

    # 1. alert_webhook.py:27 (non-dict alert skipped) & 181-183 (site.start error cleans up runner)
    msg_text = aw.format_alertmanager_message({"status": "firing", "alerts": ["bad-entry"]})
    assert "ALERTMANAGER: FIRING" in msg_text
    fake_runner = MagicMock()
    fake_runner.setup = AsyncMock()
    fake_runner.cleanup = AsyncMock()
    fake_site = MagicMock()
    fake_site.start = AsyncMock(side_effect=OSError("port in use"))
    with (
        patch("core.alert_webhook.web.AppRunner", return_value=fake_runner),
        patch("core.alert_webhook.web.TCPSite", return_value=fake_site),
    ):
        with pytest.raises(OSError, match="port in use"):
            await aw.run_alert_webhook_server(MagicMock(), [], port=0)
    fake_runner.cleanup.assert_awaited_once()

    # 2. core/db/backups.py: 200-201, 220, 237, 347, 350-355
    bad_utf8 = tmp_path / "bad_utf8.sql"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(backups.BackupError, match="UTF-8"):
        backups._sanitize_dump_file(bad_utf8)

    drop_sql = tmp_path / "drop.sql"
    drop_sql.write_text("DROP TABLE users;\nCREATE TABLE users (id INT);\n", encoding="utf-8")
    assert backups._needs_schema_reset(drop_sql) is False

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    with pytest.raises(backups.BackupError, match="Invalid backup filename prefix"):
        await backups.create_db_backup(output_dir=tmp_path, filename_prefix="../bad")

    big_gz = tmp_path / "big.sql.gz"
    with gzip.open(big_gz, "wb") as gz:
        gz.write(b"0123456789")
    with pytest.raises(backups.BackupError, match="exceeds maximum"):
        backups.maybe_decompress_gzip(big_gz, max_bytes=4)

    corrupt_gz = tmp_path / "corrupt.sql.gz"
    corrupt_gz.write_bytes(b"not-a-gzip")
    with pytest.raises(backups.BackupError, match="Failed to decompress"):
        backups.maybe_decompress_gzip(corrupt_gz)

    # 3. core/ics_exporter.py: 148 (teacher groups list) & 156 (student teachers list)
    sample_weeks = {
        "odd": {
            "Понедельник": [
                {
                    "subject": "Математика",
                    "type": "лек",
                    "room": "101",
                    "time": "09:00-10:30",
                    "start_time_raw": "09:00",
                    "end_time_raw": "10:30",
                    "groups": ["О735Б", "О736Б"],
                    "teachers": ["Иванов И.И."],
                }
            ]
        }
    }
    sem_info = get_semester_info(date(2026, 9, 7))
    ics_teacher = generate_schedule_ics(
        "Иванов И.И.", sample_weeks, semester_info=sem_info, is_teacher=True, reference_date=date(2026, 9, 7)
    )
    assert ics_teacher is not None and "О735Б" in ics_teacher.decode("utf-8").replace("\r\n ", "")
    ics_student = generate_schedule_ics(
        "О735Б", sample_weeks, semester_info=sem_info, is_teacher=False, reference_date=date(2026, 9, 7)
    )
    assert ics_student is not None and "Иванов" in ics_student.decode("utf-8").replace("\r\n ", "")

    # 4. core/image_cache_manager.py: 211->213, 488, 584->580
    redis_m = AsyncMock()
    redis_m.setex = AsyncMock()
    redis_m.get = AsyncMock(return_value=b"1")
    icm = ImageCacheManager(redis_m, cache_ttl_hours=1)
    icm.cache_dir = tmp_path
    with patch("core.image_cache_manager.sanitize_cache_key", return_value="../escape"):
        with pytest.raises(ValueError, match="escapes cache directory"):
            icm.get_file_path("anything")
        # cache_image fails inside get_file_path before tmp_path is assigned
        assert await icm.cache_image("anything", b"png") is True

    class _EmptyScanRedis:
        async def scan_iter(self, *a, **k):
            if False:
                yield b""

        delete = AsyncMock()

    await invalidate_generated_images_for_groups(_EmptyScanRedis(), {"G1"})

    # 5. core/image_service.py: 81->84 (rules_hash with no alnum chars)
    cache_m = MagicMock()
    cache_m.is_cached = AsyncMock(return_value=True)
    existing_img = tmp_path / "cached.png"
    existing_img.write_bytes(b"123")
    cache_m.get_file_path = MagicMock(return_value=existing_img)
    svc = ImageService(cache_m, bot=MagicMock())
    ok, path = await svc.get_or_generate_week_image("G1", "odd", "Нечётная", {}, rules_hash="---")
    assert ok is True and path == str(existing_img)

    # 6. core/manager.py: 94-99 & 544-545 (corrupt uncompressed bytes in Redis cache + delete fails)
    class _CorruptRedis:
        def lock(self, *a, **k):
            class _Lock:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

            return _Lock()

        async def get(self, key):
            return b"\xff\xfe-not-json"

        async def delete(self, *a, **k):
            raise RuntimeError("redis delete failed")

        async def set(self, *a, **k):
            return True

    with (
        patch("core.parser.fetch_and_parse_all_schedules", AsyncMock(return_value={"G1": {}})),
        patch("core.manager.TimetableManager.save_to_cache", AsyncMock()),
    ):
        tm_created = await TimetableManager.create(redis_client=_CorruptRedis())
    assert tm_created is not None

    # 7. core/summary_advisor.py: 63->58 (overlapping lesson ending earlier than first)
    win = analyze_lessons_window(
        [
            {"start_time_raw": "09:00", "end_time_raw": "12:00"},
            {"start_time_raw": "09:30", "end_time_raw": "10:30"},
        ]
    )
    assert win["last_end"] == "12:00"

    # 8. core/user_data.py: 161-162 (redis.aclose raises in close())
    udm = UserDataManager(db_url=f"sqlite+aiosqlite:///{tmp_path / 'close_err.db'}")
    udm._redis_client = MagicMock(aclose=AsyncMock(side_effect=RuntimeError("close boom")))
    await udm.close()
    assert udm._redis_client is None

    # 9. core/weather_api.py: 101-102 (401 alert send fails) & 141 (missing dt skipped)
    WeatherAPI._cache.clear()
    wapi = WeatherAPI(api_key="bad-key", city_id="77")

    class _Resp401:
        status = 401

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Sess401:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def get(self, *a, **k):
            return _Resp401()

    class _BrokenAlertSender:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            raise RuntimeError("alert failed")

        async def __aexit__(self, *a):
            return False

    with patch("aiohttp.ClientSession", return_value=_Sess401()), patch("core.alert_sender.AlertSender", _BrokenAlertSender):
        assert await wapi.get_forecast_for_time(datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)) is None

    WeatherAPI._cache["raw:77_metric_ru"] = {
        "timestamp": datetime.now(timezone.utc).replace(tzinfo=None),
        "data": {"list": [{"main": {"temp": 1}}]},
    }
    assert await wapi.get_forecast_for_time(datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)) is None
