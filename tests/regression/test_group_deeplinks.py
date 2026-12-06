"""Tests for Telegram-safe group deep-links (?start=grp_...), 1-click confirm, and Share button."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import main
from bot.dialogs.constants import DialogDataKeys
from bot.dialogs.main_menu import (
    get_main_menu_data,
    on_choose_other_group,
    on_confirm_invited_group,
)
from bot.dialogs.schedule_view import _when_show_share_group, on_share_group_click
from bot.dialogs.states import MainMenu, Schedule
from core.bot_identity import (
    build_group_deeplink,
    build_group_share_url,
    decode_group_deeplink_payload,
    encode_group_deeplink_payload,
    get_bot_username,
    has_cached_bot_username,
    is_shareable_group,
    set_bot_username,
)
from core.event_tracker import EventTracker, classify_widget_feature
from core.image_service import ImageService
from core.user_data import UserDataManager


class TestGroupDeeplinkCodec:
    def teardown_method(self):
        set_bot_username(None)

    def test_is_shareable_group(self):
        assert is_shareable_group("О735Б") is True
        assert is_shareable_group("Е461С") is True
        assert is_shareable_group("КВ52") is True
        assert is_shareable_group("Иванов И.И.") is False
        assert is_shareable_group("N/A") is False
        assert is_shareable_group("") is False
        assert is_shareable_group(None) is False

    def test_encode_decode_roundtrip_and_variants(self):
        schedules = ["О735Б", "Е461С", "КВ52", "__meta__"]
        assert encode_group_deeplink_payload("") == ""

        payload = encode_group_deeplink_payload("Е461С")
        assert payload.startswith("grp_")
        assert payload.isascii()
        assert len(payload) <= 64
        assert decode_group_deeplink_payload(payload, schedules) == "Е461С"

        # Hand-typed Latin / Cyrillic
        assert decode_group_deeplink_payload("grp_O735B", schedules) == "О735Б"
        assert decode_group_deeplink_payload("grp_О735Б", schedules) == "О735Б"

        # Invalid inputs
        assert decode_group_deeplink_payload(None, schedules) is None
        assert decode_group_deeplink_payload("group_О735Б", schedules) is None
        assert decode_group_deeplink_payload("grp_", schedules) is None
        assert decode_group_deeplink_payload("grp_!!!not_b64!!!", schedules) is None
        bad_utf8 = "grp_" + base64.urlsafe_b64encode(b"\xff\xfe").decode("ascii").rstrip("=")
        assert decode_group_deeplink_payload(bad_utf8, schedules) is None
        assert decode_group_deeplink_payload(encode_group_deeplink_payload("Я999Я"), schedules) is None

    def test_build_deeplink_and_share_url(self):
        set_bot_username(None)
        assert has_cached_bot_username() is False
        set_bot_username("@bstu_timetable_bot")
        assert has_cached_bot_username() is True
        assert get_bot_username() == "bstu_timetable_bot"

        link = build_group_deeplink("Е461С")
        assert link.startswith("https://t.me/bstu_timetable_bot?start=grp_")
        assert build_group_deeplink("") == "https://t.me/bstu_timetable_bot"

        share_url = build_group_share_url("Е461С", lang="ru")
        assert share_url.startswith("https://t.me/share/url?")
        assert "bstu_timetable_bot" in share_url
        assert "grp_" in share_url

    def test_widget_classification(self):
        assert classify_widget_feature("share_group_btn") == "share_group"
        assert classify_widget_feature("confirm_invited_group") == "onboarding"
        assert classify_widget_feature("choose_other_group") == "onboarding"


class TestInvitedGroupOnboarding:
    @pytest.mark.asyncio
    async def test_get_main_menu_data_includes_invited_group(self):
        udm = AsyncMock()
        udm.get_user_language = AsyncMock(return_value="ru")
        dm = MagicMock()
        dm.middleware_data = {"manager": SimpleNamespace(_schedules={"Е461С": {}}), "user_data_manager": udm}
        dm.event = SimpleNamespace(from_user=SimpleNamespace(id=10))
        dm.start_data = {"invited_group": "Е461С"}
        dm.dialog_data = {}

        data = await get_main_menu_data(dm)
        assert data["invited_group"] == "Е461С"
        assert "Е461С" in data["invited_group_title"]
        assert "Е461С" in data["btn_confirm_invited_group"]

    @pytest.mark.asyncio
    async def test_on_confirm_invited_group_success_and_missing(self):
        udm = AsyncMock()
        tracker = EventTracker(MagicMock(), batch_size=100)
        cb = SimpleNamespace(from_user=SimpleNamespace(id=42, username="freshman"))

        dm = MagicMock()
        dm.start_data = {"invited_group": "Е461С"}
        dm.dialog_data = {}
        dm.middleware_data = {"user_data_manager": udm, "event_tracker": tracker}
        dm.start = AsyncMock()
        dm.switch_to = AsyncMock()

        await on_confirm_invited_group(cb, MagicMock(), dm)
        udm.register_user.assert_awaited_once_with(user_id=42, username="freshman", acq_source="grp:Е461С")
        udm.set_user_group.assert_awaited_once_with(user_id=42, group="Е461С")
        udm.set_user_type.assert_awaited_once_with(user_id=42, user_type="student")
        dm.start.assert_awaited_once()
        assert tracker.pending_count == 1

        # Missing invited_group falls back to choose_user_type
        dm_empty = MagicMock()
        dm_empty.start_data = None
        dm_empty.dialog_data = {}
        dm_empty.switch_to = AsyncMock()
        await on_confirm_invited_group(cb, MagicMock(), dm_empty)
        dm_empty.switch_to.assert_awaited_once_with(MainMenu.choose_user_type)

    @pytest.mark.asyncio
    async def test_on_choose_other_group(self):
        dm = MagicMock()
        dm.switch_to = AsyncMock()
        await on_choose_other_group(MagicMock(), MagicMock(), dm)
        dm.switch_to.assert_awaited_once_with(MainMenu.choose_user_type)

    @pytest.mark.asyncio
    async def test_start_command_grp_deeplink_new_and_existing_user(self):
        payload = encode_group_deeplink_payload("Е461С")
        command = SimpleNamespace(args=payload)

        # Case 1: new user (no saved group) -> confirm_invited_group
        udm = MagicMock(spec=UserDataManager)
        udm.get_user_group = AsyncMock(return_value=None)
        udm.set_user_acq_source = AsyncMock(return_value=True)
        udm.register_user = AsyncMock()
        udm.set_user_language = AsyncMock()
        dm = MagicMock()
        dm.middleware_data = {"user_data_manager": udm, "manager": SimpleNamespace(_schedules={"Е461С": {}})}
        dm.start = AsyncMock()
        msg = SimpleNamespace(from_user=SimpleNamespace(id=100, username="newbie", language_code="ru"))

        await main.start_command_handler(msg, dm, command)
        udm.set_user_acq_source.assert_awaited_once_with(100, "grp:Е461С")
        dm.start.assert_awaited_once_with(
            MainMenu.confirm_invited_group,
            data={"invited_group": "Е461С"},
            mode=main.StartMode.RESET_STACK,
        )

        # Case 2: existing user with saved group -> Schedule.view directly
        udm2 = MagicMock(spec=UserDataManager)
        udm2.get_user_group = AsyncMock(return_value="А164Б")
        udm2.set_user_acq_source = AsyncMock(return_value=False)
        dm2 = MagicMock()
        dm2.middleware_data = {"user_data_manager": udm2, "manager": SimpleNamespace(_schedules={"Е461С": {}})}
        dm2.start = AsyncMock()
        await main.start_command_handler(msg, dm2, command)
        dm2.start.assert_awaited_once_with(
            Schedule.view,
            data={"group": "Е461С"},
            mode=main.StartMode.RESET_STACK,
        )


class TestShareGroupUI:
    def teardown_method(self):
        set_bot_username(None)

    def test_when_show_share_group(self):
        assert _when_show_share_group({"show_share_group": True}, None, None) is True
        assert _when_show_share_group({"show_share_group": False}, None, None) is False

    @pytest.mark.asyncio
    async def test_on_share_group_click_variants(self):
        set_bot_username("bstu_timetable_bot")
        tracker = EventTracker(MagicMock(), batch_size=100)
        udm = AsyncMock()
        udm.get_user_language = AsyncMock(return_value="ru")

        cb = AsyncMock()
        cb.from_user = SimpleNamespace(id=77)
        cb.message = AsyncMock()
        dm = MagicMock()
        dm.current_context.return_value = SimpleNamespace(dialog_data={DialogDataKeys.GROUP: "Е461С"})
        dm.middleware_data = {"user_data_manager": udm, "event_tracker": tracker}

        await on_share_group_click(cb, MagicMock(), dm)
        cb.answer.assert_awaited_once()
        cb.message.answer.assert_awaited_once()
        sent_text = cb.message.answer.await_args.args[0]
        sent_kb = cb.message.answer.await_args.kwargs["reply_markup"]
        assert "Е461С" in sent_text
        assert "bstu_timetable_bot?start=grp_" in sent_text
        assert sent_kb.inline_keyboard[0][0].url.startswith("https://t.me/share/url?")
        assert tracker.pending_count == 1

        # Without user_data_manager / from_user
        cb2 = AsyncMock()
        cb2.from_user = None
        cb2.message = AsyncMock()
        dm2 = MagicMock()
        dm2.current_context.return_value = SimpleNamespace(dialog_data={DialogDataKeys.GROUP: "О735Б"})
        dm2.middleware_data = {}
        await on_share_group_click(cb2, MagicMock(), dm2)
        cb2.message.answer.assert_awaited_once()

        # Non-shareable teacher target -> just answers callback
        cb3 = AsyncMock()
        cb3.message = AsyncMock()
        dm3 = MagicMock()
        dm3.current_context.return_value = SimpleNamespace(dialog_data={DialogDataKeys.GROUP: "Иванов И.И."})
        dm3.middleware_data = {}
        await on_share_group_click(cb3, MagicMock(), dm3)
        cb3.answer.assert_awaited_once()
        cb3.message.answer.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_image_service_share_button_and_username_resolution(self, tmp_path):
        img = tmp_path / "week.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 100)

        cache_mgr = MagicMock()
        bot = AsyncMock()
        bot.get_me = AsyncMock(return_value=SimpleNamespace(username="bstu_timetable_bot"))
        bot.send_photo = AsyncMock()
        svc = ImageService(cache_mgr, bot=bot)

        # Uncached username -> resolves via get_me() and attaches share row
        set_bot_username(None)
        ok = await svc._send_image_to_user(str(img), 123, None, "cap", lang="ru", share_group="Е461С")
        assert ok is True
        bot.get_me.assert_awaited_once()
        kb = bot.send_photo.await_args.kwargs["reply_markup"]
        assert len(kb.inline_keyboard) == 2
        assert "bstu_timetable_bot" in kb.inline_keyboard[1][0].url

        # Cached username -> does not call get_me() again
        bot.get_me.reset_mock()
        ok2 = await svc._send_image_to_user(str(img), 123, None, "cap", lang="ru", share_group="Е461С")
        assert ok2 is True
        bot.get_me.assert_not_awaited()

        # Non-string username from get_me() -> safe fallback
        set_bot_username(None)
        bot.get_me = AsyncMock(return_value=SimpleNamespace(username=None))
        assert await svc._send_image_to_user(str(img), 123, None, "cap", lang="ru", share_group="Е461С") is True
        assert has_cached_bot_username() is False

        # get_me() exception -> caught safely
        set_bot_username(None)
        bot.get_me = AsyncMock(side_effect=RuntimeError("net"))
        assert await svc._send_image_to_user(str(img), 123, None, "cap", lang="ru", share_group="Е461С") is True

        # Non-shareable teacher name -> only 1 keyboard row
        bot.send_photo.reset_mock()
        assert await svc._send_image_to_user(str(img), 123, None, "cap", lang="ru", share_group="Иванов И.И.") is True
        kb_teacher = bot.send_photo.await_args.kwargs["reply_markup"]
        assert len(kb_teacher.inline_keyboard) == 1
