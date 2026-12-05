"""Tests for media_group (album) broadcast collection, preview, confirmation, and worker delivery."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import ContentType, InlineKeyboardButton, InlineKeyboardMarkup
from dramatiq.errors import RateLimitExceeded

from bot import tasks
from bot.dialogs import admin_menu as am
from bot.dialogs.states import Admin


def _msg(
    *,
    content_type: ContentType = ContentType.PHOTO,
    message_id: int = 1,
    chat_id: int = 100,
    file_id: str = "file_1",
    caption: str = "",
    media_group_id: str | None = "mg_1",
) -> MagicMock:
    m = MagicMock()
    m.content_type = content_type
    m.message_id = message_id
    m.chat = SimpleNamespace(id=chat_id)
    m.media_group_id = media_group_id
    m.caption = caption
    m.text = None
    m.caption_entities = []
    m.entities = []
    m.photo = [SimpleNamespace(file_id=file_id)] if content_type == ContentType.PHOTO else None
    m.video = SimpleNamespace(file_id=file_id) if content_type == ContentType.VIDEO else None
    m.document = SimpleNamespace(file_id=file_id) if content_type == ContentType.DOCUMENT else None
    m.audio = SimpleNamespace(file_id=file_id) if content_type == ContentType.AUDIO else None
    m.animation = None
    m.voice = None
    m.video_note = None
    m.sticker = SimpleNamespace(file_id=file_id) if content_type == ContentType.STICKER else None
    m.answer_media_group = AsyncMock()
    m.answer = AsyncMock()
    m.reply = AsyncMock()
    return m


# ---------------------------------------------------------------------------
# bot.tasks: build_input_media_group, _send_media_group, send_media_group_task
# ---------------------------------------------------------------------------


def test_build_input_media_group_all_types_and_errors():
    items = [
        {"kind": "photo", "file_id": "p1"},
        {"kind": "video", "file_id": "v1"},
        {"kind": "document", "file_id": "d1"},
        {"kind": "audio", "file_id": "a1"},
    ]
    media = tasks.build_input_media_group(items, caption="<b>Hi</b>")
    assert len(media) == 4
    assert media[0].caption == "<b>Hi</b>"
    assert media[0].parse_mode == "HTML"
    assert media[1].caption is None

    media_no_cap = tasks.build_input_media_group([{"kind": "photo", "file_id": "p1"}], caption="")
    assert media_no_cap[0].caption is None

    with pytest.raises(ValueError, match="Unsupported media_group item"):
        tasks.build_input_media_group([{"kind": "sticker", "file_id": "s1"}])

    with pytest.raises(ValueError, match="Unsupported media_group item"):
        tasks.build_input_media_group([{"kind": "photo", "file_id": ""}])

    with pytest.raises(ValueError, match="must not be empty"):
        tasks.build_input_media_group([])


@pytest.mark.asyncio
async def test_send_media_group_success_plain_and_followup():
    bot = AsyncMock()
    items = [{"kind": "photo", "file_id": "p1"}, {"kind": "photo", "file_id": "p2"}]
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Open", url="https://example.com")]])

    with patch.object(tasks, "get_worker_bot", AsyncMock(return_value=bot)):
        await tasks._send_media_group(123, items, caption="<b>Cap</b>")
        bot.send_media_group.assert_awaited_once()
        bot.send_message.assert_not_awaited()

        bot.reset_mock()
        await tasks._send_media_group(
            123,
            items,
            caption="",
            followup_text="<b>Followup</b>",
            reply_markup_json=markup.model_dump_json(),
        )
        bot.send_media_group.assert_awaited_once()
        bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_media_group_error_branches():
    items = [{"kind": "photo", "file_id": "p1"}, {"kind": "photo", "file_id": "p2"}]
    method = MagicMock()

    # TelegramForbiddenError -> mark blocked
    bot = AsyncMock()
    bot.send_media_group.side_effect = TelegramForbiddenError(method=method, message="blocked")
    with (
        patch.object(tasks, "get_worker_bot", AsyncMock(return_value=bot)),
        patch.object(tasks, "_mark_user_as_blocked", AsyncMock()) as mark,
    ):
        await tasks._send_media_group(1, items)
        mark.assert_awaited_once_with(1)

    # TelegramBadRequest (blocked / chat not found) -> mark blocked
    bot.send_media_group.side_effect = TelegramBadRequest(method=method, message="Bad Request: chat not found")
    with (
        patch.object(tasks, "get_worker_bot", AsyncMock(return_value=bot)),
        patch.object(tasks, "_mark_user_as_blocked", AsyncMock()) as mark,
    ):
        await tasks._send_media_group(2, items)
        mark.assert_awaited_once_with(2)

    # TelegramBadRequest (other) -> re-raise
    bot.send_media_group.side_effect = TelegramBadRequest(method=method, message="Bad Request: invalid media")
    with (
        patch.object(tasks, "get_worker_bot", AsyncMock(return_value=bot)),
        pytest.raises(TelegramBadRequest),
    ):
        await tasks._send_media_group(3, items)

    # RetryAfter -> RateLimitExceeded
    bot.send_media_group.side_effect = TelegramRetryAfter(method=method, message="flood", retry_after=5)
    with (
        patch.object(tasks, "get_worker_bot", AsyncMock(return_value=bot)),
        pytest.raises(RateLimitExceeded),
    ):
        await tasks._send_media_group(4, items)

    # Connect error -> re-raise
    bot.send_media_group.side_effect = RuntimeError("Cannot connect to host")
    with (
        patch.object(tasks, "get_worker_bot", AsyncMock(return_value=bot)),
        pytest.raises(RuntimeError),
    ):
        await tasks._send_media_group(5, items)

    # Timeout -> swallow without raising
    bot.send_media_group.side_effect = asyncio.TimeoutError("read timeout")
    with patch.object(tasks, "get_worker_bot", AsyncMock(return_value=bot)):
        await tasks._send_media_group(6, items)

    # Unknown error -> re-raise
    bot.send_media_group.side_effect = RuntimeError("unexpected failure")
    with (
        patch.object(tasks, "get_worker_bot", AsyncMock(return_value=bot)),
        pytest.raises(RuntimeError),
    ):
        await tasks._send_media_group(7, items)


def test_send_media_group_task_actor():
    called = {}

    def fake_run_async(coro):
        called["coro"] = coro
        coro.close()

    with patch.object(tasks, "run_async", side_effect=fake_run_async):
        tasks.send_media_group_task(42, [{"kind": "photo", "file_id": "p1"}], "cap", "fol", None)
    assert "coro" in called


# ---------------------------------------------------------------------------
# bot.dialogs.admin_menu: album extraction, collector, preview, confirm, send
# ---------------------------------------------------------------------------


def test_extract_media_group_payload_variants():
    # Ordered by message_id, supports photo/video/document/audio, skips unsupported
    m2 = _msg(content_type=ContentType.VIDEO, message_id=20, file_id="v1")
    m1 = _msg(content_type=ContentType.PHOTO, message_id=10, file_id="p1", caption="<b>Album</b>")
    m3 = _msg(content_type=ContentType.DOCUMENT, message_id=30, file_id="d1")
    m4 = _msg(content_type=ContentType.AUDIO, message_id=40, file_id="a1")
    m5 = _msg(content_type=ContentType.STICKER, message_id=50, file_id="s1")

    payload = am.extract_media_group_payload([m2, m1, m3, m4, m5])
    assert payload["kind"] == "media_group"
    assert [i["kind"] for i in payload["items"]] == ["photo", "video", "document", "audio"]
    assert payload["caption"] == "<b>Album</b>"

    # Fallback to single payload when fewer than 2 supported items
    single = am.extract_media_group_payload([m1, m5])
    assert single["kind"] == "photo"
    assert single["file_id"] == "p1"

    # Caption > 1024 moves to followup_text
    long_m1 = _msg(message_id=1, file_id="p1", caption="A" * 1030)
    long_m2 = _msg(message_id=2, file_id="p2", caption="")
    long_payload = am.extract_media_group_payload([long_m1, long_m2])
    assert long_payload["caption"] == ""
    assert long_payload["followup_text"] == "A" * 1030

    # Inline URL button with caption moves caption + button to followup_text
    btn_m1 = _msg(message_id=1, file_id="p1", caption="Hello\n[Site | https://example.com]")
    btn_m2 = _msg(message_id=2, file_id="p2", caption="")
    btn_payload = am.extract_media_group_payload([btn_m1, btn_m2])
    assert btn_payload["caption"] == ""
    assert btn_payload["followup_text"] == "Hello"
    assert btn_payload["button"] == {"text": "Site", "url": "https://example.com"}

    # Inline URL button with empty body uses button text as followup_text
    btn_only_m1 = _msg(message_id=1, file_id="p1", caption="[Go | https://example.com]")
    btn_only_payload = am.extract_media_group_payload([btn_only_m1, btn_m2])
    assert btn_only_payload["followup_text"] == "Go"

    # No caption on any item
    nocap_payload = am.extract_media_group_payload([_msg(message_id=1, file_id="p1"), _msg(message_id=2, file_id="p2")])
    assert nocap_payload["caption"] == ""
    assert "followup_text" not in nocap_payload


@pytest.mark.asyncio
async def test_send_broadcast_preview_media_group():
    msg = _msg()
    items = [{"kind": "photo", "file_id": "p1"}, {"kind": "photo", "file_id": "p2"}]

    # Plain album preview
    await am.send_broadcast_preview(msg, {"kind": "media_group", "items": items, "caption": "<b>Hi</b>"})
    msg.answer_media_group.assert_awaited_once()
    msg.answer.assert_not_awaited()

    # Album with followup_text without button
    msg.reset_mock()
    await am.send_broadcast_preview(msg, {"kind": "media_group", "items": items, "caption": "", "followup_text": "Long"})
    msg.answer_media_group.assert_awaited_once()
    assert msg.answer.await_count == 2

    # Album with followup_text + button
    msg.reset_mock()
    await am.send_broadcast_preview(
        msg,
        {
            "kind": "media_group",
            "items": items,
            "caption": "",
            "followup_text": "Text",
            "button": {"text": "Go", "url": "https://example.com"},
        },
    )
    msg.answer_media_group.assert_awaited_once()
    assert msg.answer.await_count == 2
    assert msg.answer.await_args_list[0].kwargs.get("reply_markup") is not None


@pytest.mark.asyncio
async def test_on_broadcast_received_collects_media_group_concurrently(monkeypatch):
    monkeypatch.setattr(am, "_MEDIA_GROUP_COLLECT_DELAY", 0.02)
    am._MEDIA_GROUP_BUFFERS.clear()

    udm = AsyncMock()
    udm.get_all_user_ids.return_value = [10, 20]
    dm = MagicMock()
    dm.middleware_data = {"user_data_manager": udm}
    dm.dialog_data = {"broadcast_target": "all"}
    dm.switch_to = AsyncMock()

    m1 = _msg(message_id=1, file_id="p1", caption="<b>Two photos</b>", media_group_id="grp_42")
    m2 = _msg(message_id=2, file_id="p2", caption="", media_group_id="grp_42")

    t1 = asyncio.create_task(am.on_broadcast_received(m1, dm))
    await asyncio.sleep(0.005)
    await am.on_broadcast_received(m2, dm)
    await t1

    assert dm.dialog_data["broadcast_payload"]["kind"] == "media_group"
    assert len(dm.dialog_data["broadcast_payload"]["items"]) == 2
    m1.answer_media_group.assert_awaited_once()
    m2.answer_media_group.assert_not_awaited()
    dm.switch_to.assert_awaited_once_with(Admin.confirm_send)
    assert not am._MEDIA_GROUP_BUFFERS


@pytest.mark.asyncio
async def test_broadcast_confirm_data_self_test_and_send_media_group():
    items = [{"kind": "photo", "file_id": "p1"}, {"kind": "photo", "file_id": "p2"}]
    dm = MagicMock()
    dm.dialog_data = {
        "broadcast_payload": {
            "kind": "media_group",
            "items": items,
            "caption": "Hi {group}",
            "followup_text": "More {group}",
        },
        "broadcast_user_ids": list(range(1, 52)),
        "broadcast_target": "all",
    }

    confirm_data = await am.get_broadcast_confirm_data(dm)
    assert "альбом (2 медиа)" in confirm_data["kind_label"]

    # Self test
    cb = AsyncMock()
    cb.from_user = SimpleNamespace(id=999)
    with patch.object(am, "send_media_group_task") as task_mock:
        await am.on_test_broadcast_self(cb, MagicMock(), dm)
        task_mock.send.assert_called_once_with(999, items, "Hi {group}", "More {group}", None)

    # Confirm send with placeholders (51 users -> covers % 50 yield + user_info present & None)
    bot = AsyncMock()
    udm = AsyncMock()

    async def _info(uid):
        if uid == 1:
            return None
        return SimpleNamespace(user_id=uid, username="u", group="О735Б", last_active_date=None)

    udm.get_full_user_info.side_effect = _info
    dm.middleware_data = {"bot": bot, "user_data_manager": udm}
    dm.switch_to = AsyncMock()

    spawned: list[asyncio.Task] = []
    orig_spawn = am._spawn_background_task

    def _capture_spawn(coro):
        t = orig_spawn(coro)
        spawned.append(t)
        return t

    with (
        patch.object(am, "_spawn_background_task", side_effect=_capture_spawn),
        patch.object(am, "send_media_group_task") as task_mock,
    ):
        await am.on_confirm_broadcast_send(cb, MagicMock(), dm)
        await asyncio.gather(*spawned)
        assert task_mock.send.call_count == 51
        # User 2 got rendered template
        second_call = task_mock.send.call_args_list[1].args
        assert second_call[2] == "Hi О735Б"
        assert second_call[3] == "More О735Б"

    # Confirm send without placeholders & empty items edge case
    dm.dialog_data = {
        "broadcast_payload": {"kind": "media_group", "items": [], "caption": "Plain", "followup_text": ""},
        "broadcast_user_ids": [10],
        "broadcast_target": "all",
    }
    spawned.clear()
    with (
        patch.object(am, "_spawn_background_task", side_effect=_capture_spawn),
        patch.object(am, "send_media_group_task") as task_mock,
    ):
        await am.on_confirm_broadcast_send(cb, MagicMock(), dm)
        await asyncio.gather(*spawned)
        task_mock.send.assert_not_called()

    # Confirm send without placeholders (plain album, non-empty items)
    dm.dialog_data = {
        "broadcast_payload": {"kind": "media_group", "items": items, "caption": "Plain", "followup_text": ""},
        "broadcast_user_ids": [10],
        "broadcast_target": "all",
    }
    spawned.clear()
    with (
        patch.object(am, "_spawn_background_task", side_effect=_capture_spawn),
        patch.object(am, "send_media_group_task") as task_mock,
    ):
        await am.on_confirm_broadcast_send(cb, MagicMock(), dm)
        await asyncio.gather(*spawned)
        task_mock.send.assert_called_once_with(10, items, "Plain", "", None)

    # Confirm send with placeholder only in caption (empty followup) and only in followup (empty caption)
    for cap_tpl, fol_tpl in (("Hi {group}", ""), ("", "Only {group}")):
        dm.dialog_data = {
            "broadcast_payload": {"kind": "media_group", "items": items, "caption": cap_tpl, "followup_text": fol_tpl},
            "broadcast_user_ids": [2],
            "broadcast_target": "all",
        }
        spawned.clear()
        with (
            patch.object(am, "_spawn_background_task", side_effect=_capture_spawn),
            patch.object(am, "send_media_group_task") as task_mock,
        ):
            await am.on_confirm_broadcast_send(cb, MagicMock(), dm)
            await asyncio.gather(*spawned)
            task_mock.send.assert_called_once()

    # Self test with media_group and empty items (no task queued)
    dm.dialog_data = {"broadcast_payload": {"kind": "media_group", "items": []}}
    with patch.object(am, "send_media_group_task") as task_mock:
        await am.on_test_broadcast_self(cb, MagicMock(), dm)
        task_mock.send.assert_not_called()
