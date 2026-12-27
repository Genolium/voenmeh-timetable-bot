import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.filters import CommandObject
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.dialogs.admin_menu import (
    get_growth_dashboard_data,
    get_small_groups_broadcast_data,
    on_growth_period_selected,
    on_small_groups_confirm_send,
    on_small_groups_test_self,
)
from bot.dialogs.constants import DialogDataKeys
from bot.dialogs.schedule_view import get_exam_checklist_data, get_referral_hub_data, on_toggle_exam_passed
from bot.dialogs.settings_menu import _is_theme_subscribed
from bot.scheduler import _should_show_theme_teaser, evening_broadcast, onboarding_drip_job
from core.admin_reports import build_growth_virality_report
from core.bot_identity import (
    build_referral_deeplink,
    build_referral_share_url,
    decode_referral_deeplink_payload,
    encode_referral_deeplink_payload,
)
from core.db.models import Base, GroupChat, User, UserEvent
from core.time_utils import now_msk_naive
from core.user_data import UserDataManager
from main import start_command_handler


@pytest.fixture
async def udm_mem():
    udm = UserDataManager(db_url="sqlite+aiosqlite:///:memory:")
    await udm.init_db()
    try:
        yield udm
    finally:
        await udm.close()


class TestReferralDeeplinksAndUserData:
    def test_referral_encode_decode_and_urls(self):
        assert encode_referral_deeplink_payload(0, "О735Б") == ""
        assert encode_referral_deeplink_payload(123, None) == "ref_123"
        payload = encode_referral_deeplink_payload(123, "О735Б")
        assert payload.startswith("ref_123_")
        # Payload exceeding 64 chars strips the group suffix
        huge_uid = int("9" * 60)
        assert encode_referral_deeplink_payload(huge_uid, "О735Б") == f"ref_{huge_uid}"

        assert decode_referral_deeplink_payload(None, ["О735Б"]) is None
        assert decode_referral_deeplink_payload("grp_123", ["О735Б"]) is None
        assert decode_referral_deeplink_payload("ref_", ["О735Б"]) is None
        assert decode_referral_deeplink_payload("ref_abc", ["О735Б"]) is None
        assert decode_referral_deeplink_payload("ref_0", ["О735Б"]) is None
        assert decode_referral_deeplink_payload("ref_123", ["О735Б"]) == (123, None)
        assert decode_referral_deeplink_payload(payload, ["О735Б"]) == (123, "О735Б")

        assert build_referral_deeplink(0, username="tb") == "https://t.me/tb"
        assert build_referral_deeplink(42, "О735Б", username="tb").startswith("https://t.me/tb?start=ref_42_")
        assert build_referral_share_url(42, "О735Б", lang="ru", username="tb").startswith("https://t.me/share/url?")

    @pytest.mark.asyncio
    async def test_referral_top_groups_checklist_and_drip_db(self, udm_mem):
        await udm_mem.register_user(1, "inviter")
        await udm_mem.set_user_group(1, "О735Б")
        assert await udm_mem.has_unlocked_themes(1) is False

        # Self/invalid/unknown referral cases
        assert await udm_mem.record_referral(1, 1) is None
        assert await udm_mem.record_referral(1, 0) is None
        assert await udm_mem.record_referral(999, 1) is None
        await udm_mem.register_user(2, "u2")
        assert await udm_mem.record_referral(2, 8888) is None

        # 1st referral -> unlocks all themes
        assert await udm_mem.record_referral(2, 1) == 1
        assert await udm_mem.has_unlocked_themes(1) is True
        # Duplicate referral on same invitee ignored
        assert await udm_mem.record_referral(2, 1) is None

        # 2nd & 3rd referrals -> GOST bonus unlocked
        await udm_mem.register_user(3, "u3")
        await udm_mem.set_user_group(3, "С162Б")
        assert await udm_mem.record_referral(3, 1) == 2
        await udm_mem.register_user(4, "u4")
        await udm_mem.set_user_group(4, "С162Б")
        assert await udm_mem.record_referral(4, 1) == 3

        stats = await udm_mem.get_referral_stats(1)
        assert stats == {"count": 3, "unlocked_themes": True, "gost_bonus_unlocked": True}
        top = await udm_mem.get_top_student_groups(10)
        assert top[0] == ("С162Б", 2) and top[1] == ("О735Б", 1)

        # Exam checklist storage edge cases
        assert await udm_mem.get_passed_exams(1) == []
        assert await udm_mem.toggle_passed_exam(9999, "k1") == []
        async with udm_mem.async_session_maker() as sess:
            u = await sess.get(User, 1)
            u.passed_exams_json = "{broken"
            await sess.commit()
        assert await udm_mem.get_passed_exams(1) == []
        assert await udm_mem.toggle_passed_exam(1, "2027-01-19:ЗИ") == ["2027-01-19:ЗИ"]
        assert await udm_mem.toggle_passed_exam(1, "2027-01-19:ЗИ") == []
        async with udm_mem.async_session_maker() as sess:
            u = await sess.get(User, 1)
            u.passed_exams_json = json.dumps({"not": "a_list"})
            await sess.commit()
        assert await udm_mem.get_passed_exams(1) == []

        # Onboarding drip queries & stage update
        async with udm_mem.async_session_maker() as sess:
            u2 = await sess.get(User, 2)
            u2.group = "О735Б"
            u2.registration_date = now_msk_naive() - timedelta(days=3)
            u2.drip_stage = 0
            await sess.commit()
        due = await udm_mem.get_users_for_onboarding_drip(1, 2, 4)
        assert [row[0] for row in due] == [2]
        await udm_mem.set_user_drip_stage(2, 1)
        assert await udm_mem.get_users_for_onboarding_drip(1, 2, 4) == []


class TestStartReferralAttributionAndThemeUnlock:
    @pytest.mark.asyncio
    async def test_start_command_referral_milestones(self):
        tm = MagicMock(_schedules={"О735Б": {}})
        udm = MagicMock(spec=UserDataManager)
        udm.register_user = AsyncMock()
        udm.set_user_acq_source = AsyncMock()
        udm.set_user_language = AsyncMock()
        udm.get_user_group = AsyncMock(return_value=None)
        udm.get_user_language = AsyncMock(return_value="ru")

        dm = MagicMock()
        dm.middleware_data = {"manager": tm, "user_data_manager": udm}
        dm.start = AsyncMock()
        msg = AsyncMock()
        msg.from_user = SimpleNamespace(id=500, username="newbie", language_code="ru")

        # 1st referral -> notifies inviter of all public themes unlocked & sends invitee to 1-click group confirm
        from core.themes import PUBLIC_THEMES_COUNT

        payload = encode_referral_deeplink_payload(100, "О735Б")
        udm.record_referral = AsyncMock(return_value=1)
        with patch("bot.tasks.send_message_task") as mock_send:
            await start_command_handler(msg, dm, CommandObject(prefix="/", command="start", args=payload))
            mock_send.send.assert_called_once()
            assert str(PUBLIC_THEMES_COUNT) in mock_send.send.call_args.args[1]

        # 2nd referral -> no milestone notification
        udm.record_referral = AsyncMock(return_value=2)
        with patch("bot.tasks.send_message_task") as mock_send:
            await start_command_handler(msg, dm, CommandObject(prefix="/", command="start", args="ref_100"))
            mock_send.send.assert_not_called()

        # 3rd referral -> notifies inviter with GOST bonus button
        udm.record_referral = AsyncMock(return_value=3)
        with patch("bot.tasks.send_message_task") as mock_send:
            await start_command_handler(msg, dm, CommandObject(prefix="/", command="start", args="ref_100"))
            mock_send.send.assert_called_once()
            assert "auditorium_404_bot" in mock_send.send.call_args.args[2]

        # Exception in record_referral handled gracefully; self-referral skipped
        udm.record_referral = AsyncMock(side_effect=RuntimeError("db err"))
        await start_command_handler(msg, dm, CommandObject(prefix="/", command="start", args="ref_100"))
        await start_command_handler(msg, dm, CommandObject(prefix="/", command="start", args="ref_500"))

    @pytest.mark.asyncio
    async def test_theme_subscription_bypass_via_referral(self):
        udm = AsyncMock()
        udm.has_unlocked_themes = AsyncMock(return_value=True)
        dm = MagicMock(middleware_data={"user_data_manager": udm, "bot": None})
        assert await _is_theme_subscribed(1, dm) is True

        udm.has_unlocked_themes = AsyncMock(side_effect=RuntimeError("db fail"))
        with patch("core.config.SUBSCRIPTION_CHANNEL", None):
            assert await _is_theme_subscribed(1, dm) is True


class TestDialogsHubChecklistAndSchedulerDrip:
    @pytest.mark.asyncio
    async def test_referral_hub_and_exam_checklist_windows(self):
        ctx = SimpleNamespace(dialog_data={DialogDataKeys.GROUP: "О735Б"})
        dm = MagicMock()
        dm.current_context = MagicMock(return_value=ctx)
        dm.event = SimpleNamespace(from_user=SimpleNamespace(id=10))

        # 1. Empty hub data
        udm_empty = SimpleNamespace(get_user_language=AsyncMock(return_value="ru"))
        dm.middleware_data = {"user_data_manager": udm_empty}
        hub_empty = await get_referral_hub_data(dm)
        assert "0 / 3" in hub_empty["referral_hub_text"] and "собирается" in hub_empty["referral_hub_text"]

        # 2. Full hub data with group rank & GOST bonus unlocked
        udm_full = AsyncMock()
        udm_full.get_user_language = AsyncMock(return_value="ru")
        udm_full.get_referral_stats = AsyncMock(
            return_value={"count": 3, "unlocked_themes": True, "gost_bonus_unlocked": True}
        )
        udm_full.get_group_social_stats = AsyncMock(return_value=(23, 2))
        udm_full.get_top_student_groups = AsyncMock(return_value=[("С162Б", 33), ("О735Б", 23)])
        dm.middleware_data = {"user_data_manager": udm_full}
        hub_full = await get_referral_hub_data(dm)
        assert "3 / 3" in hub_full["referral_hub_text"] and "👈 вы" in hub_full["referral_hub_text"]
        assert hub_full["gost_bonus_unlocked"] is True
        assert hub_full["show_share_group"] is True and "startgroup=" in hub_full["startgroup_url"]

        # Non-matching mock/return types hit the safe fallback branches in get_referral_hub_data
        udm_fallback = AsyncMock()
        udm_fallback.get_user_language = AsyncMock(return_value="ru")
        udm_fallback.get_referral_stats = AsyncMock(return_value=None)
        udm_fallback.get_group_social_stats = AsyncMock(return_value=(1,))
        udm_fallback.get_top_student_groups = AsyncMock(return_value=None)
        dm.middleware_data = {"user_data_manager": udm_fallback}
        hub_fb = await get_referral_hub_data(dm)
        assert "Приглашено друзей: <b>0 / 3</b>" in hub_fb["referral_hub_text"]
        assert "Рейтинг собирается" in hub_fb["referral_hub_text"]

        # 3. Exam checklist: no exams, partial passed, all passed, toggle handlers
        tm = MagicMock()
        tm.get_exam_schedule = AsyncMock(return_value=None)
        dm.middleware_data = {"user_data_manager": udm_full, "manager": tm}
        chk_none = await get_exam_checklist_data(dm)
        assert chk_none["has_exams_checklist"] is False

        exam_data = {
            "groups": {
                "О735Б": {
                    "exams": [
                        {"date_iso": "2027-01-19", "date_label": "19.01", "subject": "ЗИ"},
                        {"date_iso": "2027-01-23", "date_label": "23.01", "subject": "ТФ"},
                    ]
                }
            }
        }
        tm.get_exam_schedule = AsyncMock(return_value=exam_data)
        udm_full.get_passed_exams = AsyncMock(return_value=["2027-01-19:ЗИ"])
        chk_part = await get_exam_checklist_data(dm)
        assert "1 / 2" in chk_part["exam_checklist_text"] and chk_part["all_exams_passed"] is False
        assert chk_part["btn_exams_card"]

        udm_full.get_passed_exams = AsyncMock(return_value=["2027-01-19:ЗИ", "2027-01-23:ТФ"])
        chk_done = await get_exam_checklist_data(dm)
        assert chk_done["all_exams_passed"] is True and "Сессия закрыта" in chk_done["exam_checklist_text"]

        cb = AsyncMock(from_user=SimpleNamespace(id=10))
        await on_toggle_exam_passed(cb, MagicMock(), dm, "99")
        udm_full.toggle_passed_exam = AsyncMock(return_value=["2027-01-19:ЗИ"])
        await on_toggle_exam_passed(cb, MagicMock(), dm, "0")
        assert "Отмечено" in cb.answer.await_args.args[0]
        udm_full.toggle_passed_exam = AsyncMock(return_value=[])
        await on_toggle_exam_passed(cb, MagicMock(), dm, "0")
        assert "снята" in cb.answer.await_args.args[0]
        dm.middleware_data = {}
        await on_toggle_exam_passed(cb, MagicMock(), dm, "0")

    @pytest.mark.asyncio
    async def test_theme_teaser_evening_and_onboarding_drip_job(self):
        # _should_show_theme_teaser branches
        assert await _should_show_theme_teaser(MagicMock(), AsyncMock(), -1, "student") is False
        assert await _should_show_theme_teaser(MagicMock(), AsyncMock(), 1, "teacher") is False
        assert await _should_show_theme_teaser(SimpleNamespace(redis=None), AsyncMock(), 1, "student") is False

        udm = AsyncMock()
        r = AsyncMock()
        tm = MagicMock(redis=r, get_exam_schedule=AsyncMock(return_value=None))
        udm.get_user_theme = AsyncMock(return_value="dark")
        assert await _should_show_theme_teaser(tm, udm, 1, "student") is False

        udm.get_user_theme = AsyncMock(return_value="standard")
        r.set = AsyncMock(return_value=True)
        assert await _should_show_theme_teaser(tm, udm, 1, "student") is True
        r.set = AsyncMock(side_effect=RuntimeError("redis err"))
        assert await _should_show_theme_teaser(tm, udm, 1, "student") is False

        # Integration inside evening_broadcast
        udm.get_users_for_evening_notify = AsyncMock(return_value=[(10, "О735Б", "ru", "student")])
        udm.async_session_maker = None
        tm.get_schedule_for_day = AsyncMock(return_value={"error": None, "lessons": []})
        r.set = AsyncMock(return_value=True)
        with (
            patch("bot.scheduler._safe_group_chat_rows", new=AsyncMock(return_value=[])),
            patch("bot.scheduler._fetch_window_weather", new=AsyncMock(return_value=None)),
            patch("bot.scheduler.send_message_task") as mock_send,
        ):
            from core.i18n import i18n
            from core.themes import PUBLIC_THEMES_COUNT

            await evening_broadcast(udm, tm)
            assert f"{PUBLIC_THEMES_COUNT} тем" in mock_send.send.call_args.args[1]
            for lng in ("ru", "en", "zh"):
                assert "84%" not in i18n.get("drip_day4_themes", lang=lng, count=PUBLIC_THEMES_COUNT)
                assert str(PUBLIC_THEMES_COUNT) in i18n.get("drip_day4_themes", lang=lng, count=PUBLIC_THEMES_COUNT)

        # onboarding_drip_job branches
        assert await onboarding_drip_job(SimpleNamespace()) == 0
        udm_drip = AsyncMock()
        udm_drip.get_users_for_onboarding_drip = AsyncMock(
            side_effect=[
                RuntimeError("query fail"),
                [(1, "О735Б", "ru"), (2, "О735Б", "en")],
            ]
        )
        udm_drip.set_user_drip_stage = AsyncMock()
        with patch("bot.scheduler.send_message_task") as mock_send:
            mock_send.send.side_effect = [None, RuntimeError("rabbit err")]
            sent = await onboarding_drip_job(udm_drip)
        assert sent == 1
        udm_drip.set_user_drip_stage.assert_awaited_once_with(1, 2)


class TestAdminGrowthDashboardAndSmallGroupsBroadcast:
    @pytest.mark.asyncio
    async def test_growth_virality_report_and_admin_dialogs(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)

        try:
            empty_rep = await build_growth_virality_report(session_factory, days=7)
            assert "Живых в базе: <b>0</b>" in empty_rep

            async with session_factory() as sess:
                sess.add(User(user_id=1, username="u1", group="О735Б", acq_source="grp:О735Б"))
                sess.add(User(user_id=2, username="u2", group="О735Б", referred_by=1, acq_source="ref:1"))
                sess.add(GroupChat(chat_id=-1001, title="Chat", target_group="О735Б", is_active=True))
                sess.add(UserEvent(user_id=1, event_type="domain", feature="share_group", action="deep_link_group_opened"))
                sess.add(
                    UserEvent(
                        user_id=1,
                        event_type="domain",
                        feature="search",
                        action="search_executed",
                        meta_json='{"search_type": "teacher", "found": false, "results": 0}',
                    )
                )
                await sess.commit()

            rep = await build_growth_virality_report(session_factory, days=7)
            assert "Живых в базе: <b>2</b>" in rep and "Бесед: <b>1</b>" in rep and "Неполных групп" in rep

            # Admin growth dashboard dialog handlers
            dm_no_db = MagicMock(middleware_data={}, dialog_data={})
            d_no = await get_growth_dashboard_data(dm_no_db)
            assert "недоступна" in d_no["growth_text"]

            dm_ok = MagicMock(middleware_data={"session_factory": session_factory}, dialog_data={})
            await on_growth_period_selected(AsyncMock(), MagicMock(), dm_ok, "30")
            assert dm_ok.dialog_data["growth_period"] == 30
            d_ok = await get_growth_dashboard_data(dm_ok)
            assert "30 дн." in d_ok["growth_text"]

            # Small groups broadcast flow
            udm = AsyncMock()
            udm.get_user_group = AsyncMock(return_value="О735Б")
            udm.get_user_language = AsyncMock(return_value="ru")
            udm.get_small_groups_students = AsyncMock(return_value=[])
            bot = AsyncMock()
            mgr = MagicMock(middleware_data={"user_data_manager": udm, "bot": bot})
            mgr.switch_to = AsyncMock()

            sg_empty = await get_small_groups_broadcast_data(mgr)
            assert sg_empty["has_small_groups"] is False
            cb = AsyncMock(from_user=SimpleNamespace(id=999))
            with patch("bot.dialogs.admin_menu.send_message_task") as mock_send:
                await on_small_groups_test_self(cb, MagicMock(), mgr)
                mock_send.send.assert_called_once()
            await on_small_groups_confirm_send(cb, MagicMock(), mgr)

            udm.get_small_groups_students = AsyncMock(return_value=[(i + 1, "О735Б", 2, "ru") for i in range(51)])
            sg_full = await get_small_groups_broadcast_data(mgr)
            assert sg_full["has_small_groups"] is True and sg_full["matched_count"] == 51
            with patch("bot.dialogs.admin_menu.send_message_task") as mock_send:
                await on_small_groups_confirm_send(cb, MagicMock(), mgr)
                await asyncio.sleep(0.05)
                assert mock_send.send.call_count == 51
                bot.send_message.assert_awaited()

            with patch("bot.dialogs.admin_menu.send_message_task") as mock_send:
                mock_send.send.side_effect = RuntimeError("rabbit err")
                await on_small_groups_confirm_send(cb, MagicMock(), mgr)
                await asyncio.sleep(0.05)
                assert "Ошибка рассылки" in bot.send_message.await_args.args[1]
        finally:
            await engine.dispose()
