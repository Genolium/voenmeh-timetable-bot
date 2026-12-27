from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.dialogs.constants import DialogDataKeys
from bot.dialogs.find_menu import get_find_data, on_teacher_input
from bot.dialogs.main_menu import get_main_menu_data
from bot.dialogs.schedule_view import (
    get_customize_data,
    get_schedule_data,
    on_custom_note_input,
    on_open_themes_click,
    on_select_note_subject,
)
from bot.dialogs.states import FindMenu, Schedule, SettingsMenu
from bot.handlers.group_chat_router import on_group_start_command
from bot.handlers.smart_search_router import on_smart_chat_search, resolve_smart_query
from bot.scheduler import morning_summary_broadcast
from bot.text_formatters import (
    _clean_room_label,
    _parse_lesson_time_range,
    format_teacher_now_banner,
    format_teacher_schedule_text,
)
from core.bot_identity import build_startgroup_url, build_teacher_share_url, encode_group_deeplink_payload
from core.config import MOSCOW_TZ
from core.db.models import Base
from core.manager import TimetableManager
from core.summary_advisor import build_morning_vibe
from core.user_data import UserDataManager


@pytest.fixture
async def udm_mem():
    udm = UserDataManager(db_url="sqlite+aiosqlite:///:memory:")
    await udm.init_db()
    try:
        yield udm
    finally:
        await udm.close()


class TestBotIdentityAndStartgroup:
    def test_startgroup_and_teacher_share_urls(self):
        url_valid = build_startgroup_url("О735Б", username="test_bot")
        assert url_valid.startswith("https://t.me/test_bot?startgroup=grp_")
        url_empty = build_startgroup_url("", username="test_bot")
        assert url_empty == "https://t.me/test_bot?startgroup=start"

        t_url = build_teacher_share_url("Иванов И.И.", "ауд. 322*", lang="ru", username="test_bot")
        assert t_url.startswith("https://t.me/share/url?")
        assert "test_bot" in t_url

    @pytest.mark.asyncio
    async def test_on_group_start_command(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)

        try:
            tm = MagicMock()
            tm._schedules = {"О735Б": {}, "КВ52": {}}
            bot = MagicMock()

            # 1. Missing from_user and not anonymous admin -> silent return
            msg_no_user = MagicMock(chat=SimpleNamespace(id=-1001, title="Chat"), from_user=None, sender_chat=None)
            msg_no_user.reply = AsyncMock()
            await on_group_start_command(msg_no_user, SimpleNamespace(args=""), bot, session_factory, tm)
            msg_no_user.reply.assert_not_awaited()

            # 2. Encoded grp_ payload as non-anonymous chat admin -> auto-binds group
            bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="administrator"))
            msg_admin = MagicMock(
                chat=SimpleNamespace(id=-1002, title="О735Б чат"),
                from_user=SimpleNamespace(id=10),
                sender_chat=None,
            )
            msg_admin.reply = AsyncMock()
            payload = encode_group_deeplink_payload("О735Б")
            with patch("bot.handlers.group_chat_router.ADMIN_IDS", []):
                await on_group_start_command(msg_admin, SimpleNamespace(args=payload), bot, session_factory, tm)
            assert "О735Б" in msg_admin.reply.await_args.args[0]

            # 3. Direct group name (non-grp_ arg) as anonymous admin -> binds group
            msg_anon = MagicMock(
                chat=SimpleNamespace(id=-1003, title="КВ52 чат"),
                from_user=None,
                sender_chat=SimpleNamespace(id=-1003),
            )
            msg_anon.reply = AsyncMock()
            await on_group_start_command(msg_anon, SimpleNamespace(args="кв52"), bot, session_factory, tm)
            assert "КВ52" in msg_anon.reply.await_args.args[0]

            # 4. Empty or unknown payload -> sends hint
            msg_hint = MagicMock(
                chat=SimpleNamespace(id=-1004, title="Чат"),
                from_user=None,
                sender_chat=SimpleNamespace(id=-1004),
            )
            msg_hint.reply = AsyncMock()
            await on_group_start_command(msg_hint, SimpleNamespace(args="UNKNOWN"), bot, session_factory, tm)
            assert "/group О735Б" in msg_hint.reply.await_args.args[0]
        finally:
            await engine.dispose()


class TestTeacherSearchAndNowBanner:
    def test_manager_find_teachers_yo_dotless_and_fuzzy(self):
        tm = TimetableManager(
            {
                "__teachers_index__": {
                    "Артёмов А.А.": [],
                    "Иванов И.И.": [],
                }
            },
            redis_client=MagicMock(),
        )
        assert tm.find_teachers("Артем") == ["Артёмов А.А."]
        assert tm.find_teachers("ИвановИИ") == ["Иванов И.И."]
        assert tm.find_teachers("  я  ") == []
        assert tm.find_teachers_fuzzy("А", limit=3) == []
        assert "Иванов И.И." in tm.find_teachers_fuzzy("Ивонов", limit=3, score_cutoff=65)

    def test_parse_time_clean_room_and_now_banner(self):
        assert _parse_lesson_time_range({"time": "09:00–10:30"}) is not None
        assert _parse_lesson_time_range({"time": "bad"}) is None
        assert _clean_room_label("Кабинет не указан", "ru") == ""
        assert _clean_room_label("322*", "ru") == "322*"

        today_d = date(2026, 12, 14)
        lessons = [
            {"start_time_raw": "bad", "end_time_raw": "bad"},
            {"start_time_raw": "09:00", "end_time_raw": "10:30", "room": "322*"},
            {"start_time_raw": "10:45", "end_time_raw": "12:15", "room": ""},
        ]
        assert format_teacher_now_banner([], today_d) == ""
        assert (
            format_teacher_now_banner(lessons, date(2026, 12, 13), now=MOSCOW_TZ.localize(datetime(2026, 12, 14, 9, 30))) == ""
        )

        # Currently in first class (with room)
        in_room = format_teacher_now_banner(lessons, today_d, lang="ru", now=MOSCOW_TZ.localize(datetime(2026, 12, 14, 9, 30)))
        assert "322*" in in_room and "10:30" in in_room
        # Currently in second class (no room)
        no_room = format_teacher_now_banner(lessons, today_d, lang="en", now=MOSCOW_TZ.localize(datetime(2026, 12, 14, 11, 0)))
        assert "12:15" in no_room and "In class" in no_room
        # Upcoming class with room & without room
        next_room = format_teacher_now_banner(
            lessons, today_d, lang="ru", now=MOSCOW_TZ.localize(datetime(2026, 12, 14, 8, 15))
        )
        assert "09:00" in next_room and "322*" in next_room
        next_no_room = format_teacher_now_banner(
            lessons, today_d, lang="zh", now=MOSCOW_TZ.localize(datetime(2026, 12, 14, 10, 35))
        )
        assert "10:45" in next_no_room
        # After all classes
        assert (
            format_teacher_now_banner(lessons, today_d, lang="ru", now=MOSCOW_TZ.localize(datetime(2026, 12, 14, 20, 0))) == ""
        )

        # format_teacher_schedule_text injects banner when banner is non-empty
        with patch("bot.text_formatters.format_teacher_now_banner", return_value="📍 <b>Сейчас на паре:</b> ауд. 322*"):
            rendered = format_teacher_schedule_text(
                {
                    "teacher": "Иванов И.И.",
                    "date": today_d,
                    "lessons": [{"time": "09:00-10:30", "subject": "МАТЕМАТИКА", "room": "322*", "groups": ["О735Б"]}],
                },
                lang="ru",
            )
            assert "Сейчас на паре" in rendered

    @pytest.mark.asyncio
    async def test_find_menu_fuzzy_and_share_data(self):
        tm = TimetableManager(
            {
                "О735Б": {},
                "__teachers_index__": {"Артёмов А.А.": [], "Иванов И.И.": []},
                "__classrooms_index__": {},
            },
            redis_client=MagicMock(),
        )
        tm.get_teacher_schedule = AsyncMock(return_value={"teacher": "Иванов И.И.", "date": date(2026, 12, 14), "lessons": []})
        udm = AsyncMock()
        udm.get_user_language = AsyncMock(return_value="ru")
        udm.add_to_history = AsyncMock()

        dm = MagicMock()
        dm.event = SimpleNamespace(from_user=SimpleNamespace(id=5))
        dm.dialog_data = {"find_date_iso": "2026-12-14", DialogDataKeys.TEACHER_NAME: "Иванов И.И."}
        dm.middleware_data = {"manager": tm, "user_data_manager": udm, "_": lambda k, **kw: k}
        dm.switch_to = AsyncMock()

        f_data = await get_find_data(dm)
        assert f_data["teacher_share_url"].startswith("https://t.me/share/url?")
        assert f_data["inline_query_text"] == "Иванов И.И."

        # Cyrillic fuzzy match in on_teacher_input
        dm.dialog_data = {}
        msg_cy = AsyncMock(text="Ивонов")
        msg_cy.from_user = SimpleNamespace(id=5)
        await on_teacher_input(msg_cy, MagicMock(), dm)
        assert dm.dialog_data[DialogDataKeys.TEACHER_NAME] == "Иванов И.И."
        dm.switch_to.assert_awaited_with(FindMenu.view_result)

        # ASCII fuzzy match in on_teacher_input
        dm.dialog_data = {}
        msg_lat = AsyncMock(text="Ivonov")
        msg_lat.from_user = SimpleNamespace(id=5)
        await on_teacher_input(msg_lat, MagicMock(), dm)
        assert dm.dialog_data[DialogDataKeys.TEACHER_NAME] == "Иванов И.И."
        dm.switch_to.assert_awaited_with(FindMenu.view_result)

        # ASCII total miss -> not found
        dm.dialog_data = {}
        msg_lat_miss = AsyncMock(text="Zzzqqq")
        msg_lat_miss.from_user = SimpleNamespace(id=5)
        await on_teacher_input(msg_lat_miss, MagicMock(), dm)
        msg_lat_miss.answer.assert_awaited_once_with("find_teacher_not_found")


class TestSmartSearchRouter:
    def test_resolve_smart_query(self):
        tm = TimetableManager(
            {
                "О735Б": {},
                "__teachers_index__": {
                    "Иванов И.И.": [],
                    "Сидоров С.С.": [],
                    "Сидорова М.П.": [],
                },
                "__classrooms_index__": {
                    "322*": [],
                    "322*а": [],
                    "202*а(К.кл)": [],
                    "418": [],
                    "418а": [],
                    "101": [],
                    "102": [],
                },
            },
            redis_client=MagicMock(),
        )
        assert resolve_smart_query("/start", tm) is None
        assert resolve_smart_query("x", tm) is None
        assert resolve_smart_query("о735б", tm) == ("group", ["О735Б"])
        assert resolve_smart_query("322", tm) == ("classroom", ["322*"])
        assert resolve_smart_query("ауд. 322", tm) == ("classroom", ["322*"])
        assert resolve_smart_query("УЛК 322*", tm) == ("classroom", ["322*"])
        assert resolve_smart_query("202а", tm) == ("classroom", ["202*а(К.кл)"])
        assert resolve_smart_query("418", tm) == ("classroom", ["418"])
        assert resolve_smart_query("10", tm) is None
        assert resolve_smart_query("999", tm) is None
        assert resolve_smart_query("Иванов", tm) == ("teacher", ["Иванов И.И."])
        assert resolve_smart_query("Ivanov", tm) == ("teacher", ["Иванов И.И."])
        assert resolve_smart_query("Ивонов", tm) == ("teacher", ["Иванов И.И."])
        assert resolve_smart_query("Сидор", tm) == ("teacher", ["Сидоров С.С.", "Сидорова М.П."])
        assert resolve_smart_query("привет как дела", tm) is None

    @pytest.mark.asyncio
    async def test_on_smart_chat_search(self):
        tm = TimetableManager(
            {
                "О735Б": {},
                "ТЕСТ 1": {},
                "__teachers_index__": {"Иванов И.И.": [], "Петров П.П.": [], "Петрова О.О.": []},
                "__classrooms_index__": {"322*": []},
            },
            redis_client=MagicMock(),
        )
        tm.get_schedule_for_day = AsyncMock(return_value={"date": date(2026, 12, 14), "group": "О735Б", "lessons": []})
        tm.get_classroom_schedule = AsyncMock(return_value={"date": date(2026, 12, 14), "classroom": "322*", "lessons": []})
        tm.get_teacher_schedule = AsyncMock(return_value={"date": date(2026, 12, 14), "teacher": "Иванов И.И.", "lessons": []})

        udm = AsyncMock()
        udm.get_user_language = AsyncMock(side_effect=RuntimeError("db down"))

        # Guard: missing manager or no match -> no reply
        m_none = AsyncMock(text="О735Б", from_user=SimpleNamespace(id=1))
        await on_smart_chat_search(m_none, manager=None, user_data_manager=udm)
        m_none.answer.assert_not_awaited()

        m_miss = AsyncMock(text="просто текст", from_user=SimpleNamespace(id=1))
        await on_smart_chat_search(m_miss, manager=tm, user_data_manager=udm)
        m_miss.answer.assert_not_awaited()

        # Group match (even when get_user_language fails -> fallback ru)
        m_grp = AsyncMock(text="О735Б", from_user=SimpleNamespace(id=1))
        await on_smart_chat_search(m_grp, manager=tm, user_data_manager=udm)
        assert m_grp.answer.await_args.kwargs["reply_markup"] is not None

        # Non-shareable group -> reply_markup=None
        m_nonshare = AsyncMock(text="О735Б", from_user=SimpleNamespace(id=1))
        with patch("bot.handlers.smart_search_router.is_shareable_group", return_value=False):
            await on_smart_chat_search(m_nonshare, manager=tm, user_data_manager=None)
        assert m_nonshare.answer.await_args.kwargs["reply_markup"] is None

        # Classroom match
        m_room = AsyncMock(text="322*", from_user=SimpleNamespace(id=1))
        await on_smart_chat_search(m_room, manager=tm, user_data_manager=udm)
        assert "322*" in m_room.answer.await_args.args[0]

        # Single teacher match
        udm_ok = AsyncMock()
        udm_ok.get_user_language = AsyncMock(return_value="ru")
        m_t1 = AsyncMock(text="Иванов", from_user=SimpleNamespace(id=1))
        await on_smart_chat_search(m_t1, manager=tm, user_data_manager=udm_ok)
        assert m_t1.answer.await_args.kwargs["reply_markup"] is not None

        # Multi teacher match
        m_tmulti = AsyncMock(text="Петров", from_user=SimpleNamespace(id=1))
        await on_smart_chat_search(m_tmulti, manager=tm, user_data_manager=udm_ok)
        assert "Петров П.П." in m_tmulti.answer.await_args.args[0]


class TestSocialProofVibesAndUxImprovements:
    @pytest.mark.asyncio
    async def test_user_data_social_stats_and_small_groups(self, udm_mem):
        assert await udm_mem.get_group_social_stats("") == (0, 0)
        assert await udm_mem.get_group_social_stats("NONE") == (0, 0)

        for uid in (1, 2, 3):
            await udm_mem.register_user(uid, f"u{uid}")
            await udm_mem.set_user_group(uid, "С162Б")
        await udm_mem.register_user(4, "u4")
        await udm_mem.set_user_group(4, "О735Б")
        await udm_mem.register_user(5, "u5")
        await udm_mem.set_user_group(5, "О735Б")
        # Teacher & blocked users ignored
        await udm_mem.register_user(6, "t1")
        await udm_mem.set_user_group(6, "О735Б")
        await udm_mem.set_user_type(6, "teacher")
        await udm_mem.register_user(7, "blk")
        await udm_mem.set_user_group(7, "О735Б")
        await udm_mem.set_user_blocked(7, True)

        assert await udm_mem.get_group_social_stats("с162б") == (3, 1)
        assert await udm_mem.get_group_social_stats("О735Б") == (2, 2)

        small = await udm_mem.get_small_groups_students(max_group_size=2)
        assert sorted(uid for uid, _g, _c, _l in small) == [4, 5]

    @pytest.mark.asyncio
    async def test_main_menu_social_proof_variants(self):
        tm = MagicMock(_schedules={"О735Б": {}, "__x__": {}})
        udm = AsyncMock()
        udm.get_user_language = AsyncMock(return_value="ru")

        dm = MagicMock()
        dm.event = SimpleNamespace(from_user=SimpleNamespace(id=1))
        dm.start_data = {"invited_group": "О735Б"}
        dm.dialog_data = {}
        dm.middleware_data = {"manager": tm, "user_data_manager": udm}

        udm.get_group_social_stats = AsyncMock(return_value=(12, 5))
        d_rank = await get_main_menu_data(dm)
        assert "#5" in d_rank["social_proof_line"]

        udm.get_group_social_stats = AsyncMock(return_value=(3, 25))
        d_norank = await get_main_menu_data(dm)
        assert "3" in d_norank["social_proof_line"] and "#" not in d_norank["social_proof_line"]

        udm.get_group_social_stats = AsyncMock(return_value=(1, 40))
        d_one = await get_main_menu_data(dm)
        assert d_one["has_social_proof"] is False

        udm.get_group_social_stats = AsyncMock(side_effect=RuntimeError("boom"))
        d_err = await get_main_menu_data(dm)
        assert d_err["social_proof_line"] == ""

    @pytest.mark.asyncio
    async def test_schedule_view_ux_and_button_note(self):
        cb = AsyncMock(from_user=SimpleNamespace(id=10))
        dm = MagicMock()
        ctx = SimpleNamespace(dialog_data={DialogDataKeys.GROUP: "О735Б", "customize_subjects": ["Физика"]})
        dm.current_context = MagicMock(return_value=ctx)
        dm.start = AsyncMock()
        dm.switch_to = AsyncMock()

        await on_open_themes_click(cb, MagicMock(), dm)
        dm.start.assert_awaited_once_with(SettingsMenu.choose_theme)

        await on_select_note_subject(cb, MagicMock(), dm, "99")
        cb.answer.assert_awaited()

        await on_select_note_subject(cb, MagicMock(), dm, "0")
        assert ctx.dialog_data["customize_note_subject"] == "Физика"
        dm.switch_to.assert_awaited_with(Schedule.customize_note_input)

        # Save note directly without '|' when customize_note_subject is set
        udm = AsyncMock()
        udm.async_session_maker = None
        dm.middleware_data = {"user_data_manager": udm, "manager": MagicMock(_schedules={"О735Б": {"odd": {}, "even": {}}})}
        rules_mgr = AsyncMock()
        msg_direct = AsyncMock(text="2 подгруппа, лаба 3", from_user=SimpleNamespace(id=10))
        with patch("bot.dialogs.schedule_view._rules_manager_from", return_value=rules_mgr):
            await on_custom_note_input(msg_direct, MagicMock(), dm)
        rules_mgr.add_note.assert_awaited_once_with(10, "О735Б", "Физика", "2 подгруппа, лаба 3")
        assert "customize_note_subject" not in ctx.dialog_data

        # Empty note with pipe -> validation error
        msg_empty = AsyncMock(text="Физика | ", from_user=SimpleNamespace(id=10))
        await on_custom_note_input(msg_empty, MagicMock(), dm)
        assert "Укажите" in msg_empty.reply.await_args.args[0]

        ctx.dialog_data["customize_note_subject"] = "Физика"
        cust_ctx = await get_customize_data(dm)
        assert cust_ctx["note_subject_suffix"] == ": Физика"

        # Verify get_schedule_data exposes new Schedule.more keys
        dm.event = SimpleNamespace(from_user=SimpleNamespace(id=10))
        dm.start_data = None
        ctx.dialog_data = {DialogDataKeys.GROUP: "О735Б", DialogDataKeys.CURRENT_DATE_ISO: "2026-12-14"}
        udm.get_user_language = AsyncMock(return_value="ru")
        udm.get_user_group = AsyncMock(return_value="О735Б")
        udm.get_user_type = AsyncMock(return_value="student")
        tm = dm.middleware_data["manager"]
        tm.get_schedule_for_day = AsyncMock(return_value={"lessons": [], "week_number": 15, "week_name": "Нечетная"})
        s_data = await get_schedule_data(dm)
        assert "startgroup=grp_" in s_data["startgroup_url"]
        assert s_data["btn_themes_short"]

    @pytest.mark.asyncio
    async def test_morning_vibe_and_scheduler_integration(self):
        d = date(2026, 12, 14)
        assert build_morning_vibe(d, exam_data=None, group="О735Б", lang="ru")
        ex_data = {
            "groups": {
                "О735Б": {
                    "exams": [
                        {"date_iso": ""},
                        {"date_iso": "bad-date"},
                        {"date_iso": "2026-12-01"},
                    ]
                }
            }
        }
        assert "До ближайшего" not in build_morning_vibe(d, exam_data=ex_data, group="О735Б", lang="ru")
        ex_data["groups"]["О735Б"]["exams"].append({"date_iso": "2026-12-29"})
        assert "15 дн." in build_morning_vibe(d, exam_data=ex_data, group="О735Б", lang="ru")
        assert "15 d." in build_morning_vibe(d, exam_data=ex_data, group="О735Б", lang="en")
        assert "15 天" in build_morning_vibe(d, exam_data=ex_data, group="О735Б", lang="zh")

        assert "завтра" in build_morning_vibe(date(2026, 12, 28), exam_data=ex_data, group="О735Б", lang="ru")
        assert "tomorrow" in build_morning_vibe(date(2026, 12, 28), exam_data=ex_data, group="О735Б", lang="en")
        assert "明天" in build_morning_vibe(date(2026, 12, 28), exam_data=ex_data, group="О735Б", lang="zh")

        assert "сегодня" in build_morning_vibe(date(2026, 12, 29), exam_data=ex_data, group="О735Б", lang="ru")
        assert "0 дн." not in build_morning_vibe(date(2026, 12, 29), exam_data=ex_data, group="О735Б", lang="ru")
        assert "today" in build_morning_vibe(date(2026, 12, 29), exam_data=ex_data, group="О735Б", lang="en")
        assert "今天" in build_morning_vibe(date(2026, 12, 29), exam_data=ex_data, group="О735Б", lang="zh")

        # Scheduler morning_summary_broadcast safely handles dict and raising get_exam_schedule
        udm = AsyncMock()
        udm.get_users_for_morning_summary = AsyncMock(return_value=[(1, "О735Б", "ru", "student")])
        udm.async_session_maker = None
        tm = MagicMock()
        tm.redis = None
        tm.get_exam_schedule = AsyncMock(return_value=ex_data)
        tm.get_schedule_for_day = AsyncMock(
            return_value={
                "date": d,
                "week_number": 15,
                "week_name": "Нечетная",
                "lessons": [{"time": "09:00-10:30", "subject": "X"}],
            }
        )
        with (
            patch("bot.scheduler._safe_group_chat_rows", new=AsyncMock(return_value=[])),
            patch("bot.scheduler._fetch_window_weather", new=AsyncMock(return_value=None)),
            patch("bot.scheduler.send_message_task") as mock_send,
        ):
            await morning_summary_broadcast(udm, tm)
            assert "15 дн." in mock_send.send.call_args.args[1] or "осталось" in mock_send.send.call_args.args[1]

        tm.get_exam_schedule = AsyncMock(side_effect=RuntimeError("redis err"))
        with (
            patch("bot.scheduler._safe_group_chat_rows", new=AsyncMock(return_value=[])),
            patch("bot.scheduler._fetch_window_weather", new=AsyncMock(return_value=None)),
            patch("bot.scheduler.send_message_task") as mock_send2,
        ):
            await morning_summary_broadcast(udm, tm)
            mock_send2.send.assert_called_once()

        # get_exam_schedule returns None -> skipped cleanly
        tm.get_exam_schedule = AsyncMock(return_value=None)
        with (
            patch("bot.scheduler._safe_group_chat_rows", new=AsyncMock(return_value=[])),
            patch("bot.scheduler._fetch_window_weather", new=AsyncMock(return_value=None)),
            patch("bot.scheduler.send_message_task") as mock_send3,
        ):
            await morning_summary_broadcast(udm, tm)
            mock_send3.send.assert_called_once()

        # manager without get_exam_schedule attribute
        tm_no_exams = SimpleNamespace(redis=None, get_schedule_for_day=tm.get_schedule_for_day)
        with (
            patch("bot.scheduler._safe_group_chat_rows", new=AsyncMock(return_value=[])),
            patch("bot.scheduler._fetch_window_weather", new=AsyncMock(return_value=None)),
            patch("bot.scheduler.send_message_task") as mock_send4,
        ):
            await morning_summary_broadcast(udm, tm_no_exams)
            mock_send4.send.assert_called_once()
