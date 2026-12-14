import asyncio
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.filters import CommandObject

import bot.tasks as tasks_mod
import core.themes as themes_mod
from bot.dialogs.admin_menu import get_wrapped_broadcast_data, on_wrapped_confirm_send, on_wrapped_test_self
from bot.dialogs.schedule_view import on_wrapped_click
from bot.dialogs.settings_menu import _get_user_secret_unlock_context, get_theme_data, on_theme_selected
from bot.dialogs.states import MainMenu
from core.bot_identity import (
    build_wrapped_deeplink,
    build_wrapped_share_url,
    decode_wrapped_deeplink_payload,
    encode_wrapped_deeplink_payload,
)
from core.image_generator import generate_wrapped_image
from core.themes import (
    THEME_BY_ID,
    ThemeMeta,
    get_secret_theme_unlock_hint,
    get_theme_of_the_week,
    is_secret_theme_unlocked,
)
from core.user_data import UserDataManager
from core.wrapped import (
    _choose_persona,
    _find_next_exam_label,
    _infer_building,
    compute_wrapped_hash,
    compute_wrapped_stats,
    format_wrapped_caption,
)
from main import start_command_handler


class TestWave3SecretThemes:
    def test_secret_themes_and_unlock_rules(self):
        assert THEME_BY_ID["voenmeh_gold"].category == "secret"
        assert THEME_BY_ID["aurora"].is_procedural is True
        assert THEME_BY_ID["cosmos_404"].is_secret is True

        totw = get_theme_of_the_week(date(2026, 12, 14))
        assert totw.id in themes_mod.THEME_OF_WEEK_ROTATION

        assert is_secret_theme_unlocked("dark") is True
        assert is_secret_theme_unlocked("voenmeh_gold", referral_count=0) is False
        assert is_secret_theme_unlocked("voenmeh_gold", referral_count=1) is True
        assert is_secret_theme_unlocked("voenmeh_gold", unlocked_all_themes=True) is True

        assert is_secret_theme_unlocked("aurora", group_count=9) is False
        assert is_secret_theme_unlocked("aurora", group_count=10) is True
        assert is_secret_theme_unlocked("aurora", unlocked_all_themes=True) is True

        assert is_secret_theme_unlocked("cosmos_404", passed_exams_count=0, referral_count=2) is False
        assert is_secret_theme_unlocked("cosmos_404", passed_exams_count=1) is True
        assert is_secret_theme_unlocked("cosmos_404", referral_count=3) is True

        # Unknown unlock rule fallback
        custom = ThemeMeta(id="x_custom", name_key="k", desc_key="d", is_secret=True, unlock_rule="other")
        with patch.dict(themes_mod.THEME_BY_ID, {"x_custom": custom}):
            assert is_secret_theme_unlocked("x_custom", unlocked_all_themes=False) is False
            assert is_secret_theme_unlocked("x_custom", unlocked_all_themes=True) is True
            assert "🔒" in get_secret_theme_unlock_hint("x_custom", "en")

        assert "друга" in get_secret_theme_unlock_hint("voenmeh_gold", "ru")
        assert "10+" in get_secret_theme_unlock_hint("aurora", "en")

    @pytest.mark.asyncio
    async def test_settings_menu_secret_unlock_and_theme_of_week(self):
        ctx_empty = await _get_user_secret_unlock_context(0, None)
        assert ctx_empty["referral_count"] == 0

        udm = AsyncMock()
        udm.get_user_language = AsyncMock(return_value="ru")
        udm.get_user_theme = AsyncMock(return_value="standard")
        udm.has_unlocked_themes = AsyncMock(return_value=False)
        udm.get_referral_stats = AsyncMock(return_value=None)
        udm.get_user_group = AsyncMock(return_value=None)
        udm.get_passed_exams = AsyncMock(return_value=None)

        ctx_none = await _get_user_secret_unlock_context(10, udm)
        assert ctx_none == {"unlocked_all_themes": False, "referral_count": 0, "group_count": 0, "passed_exams_count": 0}

        udm.get_user_group = AsyncMock(return_value="О735Б")
        udm.get_group_social_stats = AsyncMock(return_value=(1,))
        udm.get_referral_stats = AsyncMock(return_value={"count": 1})
        udm.get_passed_exams = AsyncMock(return_value=["2027-01-19:ЗИ"])
        ctx_half = await _get_user_secret_unlock_context(10, udm)
        assert ctx_half["group_count"] == 0 and ctx_half["referral_count"] == 1 and ctx_half["passed_exams_count"] == 1

        udm.get_group_social_stats = AsyncMock(return_value=(12, 3))
        dm = MagicMock(
            middleware_data={"user_data_manager": udm, "bot": AsyncMock()},
            dialog_data={"theme_category": "secret"},
            event=SimpleNamespace(from_user=SimpleNamespace(id=10)),
            switch_to=AsyncMock(),
        )
        data = await get_theme_data(dm)
        assert "Тема недели" in data["theme_current_fmt"]
        assert any(t["name"].startswith("🔓 ") for t in data["themes"])

        # Locked theme blocks selection
        udm.has_unlocked_themes = AsyncMock(return_value=False)
        udm.get_referral_stats = AsyncMock(return_value={"count": 0})
        udm.get_group_social_stats = AsyncMock(return_value=(2, 50))
        udm.get_passed_exams = AsyncMock(return_value=[])
        data_locked = await get_theme_data(dm)
        assert any(t["name"].startswith("🔒 ") for t in data_locked["themes"])

        cb = AsyncMock(from_user=SimpleNamespace(id=10))
        with patch("bot.dialogs.settings_menu._is_theme_subscribed", new=AsyncMock(return_value=True)):
            await on_theme_selected(cb, MagicMock(), dm, "voenmeh_gold")
        assert "открой" in cb.answer.await_args.args[0].lower()
        udm.set_user_theme.assert_not_awaited()

        # Unlocked secret theme saves cleanly
        udm.has_unlocked_themes = AsyncMock(return_value=True)
        with patch("bot.dialogs.settings_menu._is_theme_subscribed", new=AsyncMock(return_value=True)):
            await on_theme_selected(cb, MagicMock(), dm, "voenmeh_gold")
        udm.set_user_theme.assert_awaited_once_with(10, "voenmeh_gold")


class TestWave3WrappedEngineAndRenderer:
    def test_wrapped_helpers_and_personas(self):
        assert _infer_building("") == "Кампус ВОЕНМЕХа"
        assert "УЛК" in _infer_building("улк 401")
        assert _infer_building("322*") == "Главный корпус"
        assert _infer_building("спортзал") == "Главный корпус"
        assert _infer_building("общ 2") == "Кампус ВОЕНМЕХа"

        assert _choose_persona(0, 0, 0, 0, 0)[0] == "🌙"
        assert _choose_persona(100, 10, 5, 1, 10)[0] == "⚗️"
        assert _choose_persona(300, 19, 1, 5, 20)[0] == "🔥"
        assert _choose_persona(160, 10, 0, 6, 10)[0] == "🎧"
        assert _choose_persona(120, 10, 1, 2, 10)[0] == "🚀"

        assert "Нет" in _find_next_exam_label([], date(2026, 12, 13))
        exams = [
            {"date_iso": "bad-date", "subject": "X"},
            {"date_iso": "2026-12-01", "date_label": "01.12", "subject": "Физика"},
            {"date_iso": "2027-01-20", "date_label": "20.01", "subject": "Защита информации"},
        ]
        assert "через" in _find_next_exam_label(exams, date(2027, 1, 10))
        assert "Защита" in _find_next_exam_label(exams, date(2027, 2, 1))

    def test_compute_stats_hash_and_caption(self):
        empty = compute_wrapped_stats("о735б", {}, today=date(2026, 12, 13))
        assert empty["total_lessons"] == 0 and empty["group"] == "О735Б"

        sched = {
            "odd": {
                "Понедельник": [
                    {"subject": "Физика", "teachers": "Петров П.П.", "room": "101", "type": "Пр"},
                ]
            },
            "even": {
                "Понедельник": "invalid",
                "Вторник": [
                    "bad",
                    {"subject": "Алгебра", "teachers": "Иванов И.И.", "room": "322*", "type": "Лек"},
                    {"subject": "Алгебра", "teachers": "Иванов И.И.", "room": "322*", "type": "Лек"},
                    {"subject": "", "teachers": "", "room": "кабинет не указан", "type": "Лаб"},
                ],
            },
        }
        stats = compute_wrapped_stats(
            "О735Б",
            sched,
            {"exams": "invalid"},
            group_users_count=18,
            group_rank=4,
            passed_exams_count=1,
            today=date(2026, 12, 13),
        )
        assert stats["total_lessons"] > 0
        assert stats["top_subject"] == "Алгебра"
        assert len(compute_wrapped_hash(stats)) == 12

        stats_with_exams = compute_wrapped_stats(
            "О735Б",
            sched,
            {"exams": [{"date_iso": "2027-01-19", "date_label": "19.01", "subject": "Алгебра"}]},
            group_users_count=18,
            group_rank=0,
            passed_exams_count=1,
            today=date(2026, 12, 13),
        )
        cap = format_wrapped_caption(stats_with_exams)
        assert "Voenmeh Wrapped 2026" in cap and "Сессия" in cap and "18" in cap and len(cap) <= 1024

        stats_plain = {**stats, "group_users_count": 0, "exams_total": 0}
        assert "Сессия" not in format_wrapped_caption(stats_plain)

    def test_wrapped_deeplinks_and_main_start(self):
        assert encode_wrapped_deeplink_payload("") == ""
        payload = encode_wrapped_deeplink_payload("О735Б")
        assert payload.startswith("wrap_")
        assert decode_wrapped_deeplink_payload("grp_x", ["О735Б"]) is None
        assert decode_wrapped_deeplink_payload(payload, ["О735Б"]) == "О735Б"
        assert build_wrapped_deeplink("", username="bot") == "https://t.me/bot"
        assert "start=wrap_" in build_wrapped_deeplink("О735Б", username="bot")
        assert "t.me/share/url" in build_wrapped_share_url("О735Б", username="bot")

    @pytest.mark.asyncio
    async def test_main_start_handles_wrap_deeplink(self):
        payload = encode_wrapped_deeplink_payload("О735Б")
        udm = MagicMock(spec=UserDataManager)
        udm.set_user_acq_source = AsyncMock()
        udm.get_user_group = AsyncMock(return_value=None)
        udm.register_user = AsyncMock()
        udm.set_user_language = AsyncMock()
        tm = SimpleNamespace(_schedules={"О735Б": {}})
        dm = MagicMock(middleware_data={"manager": tm}, start=AsyncMock())
        msg = AsyncMock(from_user=SimpleNamespace(id=55, username="u", language_code="ru"))

        dm.middleware_data["user_data_manager"] = udm
        await start_command_handler(msg, dm, CommandObject(prefix="/", command="start", args=payload))

        udm.set_user_acq_source.assert_awaited_with(55, "wrap:О735Б")
        msg.answer.assert_awaited()
        assert dm.start.await_args.args[0] == MainMenu.confirm_invited_group

    @pytest.mark.asyncio
    async def test_generate_wrapped_image(self, tmp_path: Path):
        stats = compute_wrapped_stats("О735Б", {}, today=date(2026, 12, 13))
        out = str(tmp_path / "wrapped.png")
        with patch("core.image_generator._render_html_to_png", new=AsyncMock(return_value=True)) as mock_render:
            ok_secret = await generate_wrapped_image(stats, out, user_theme="voenmeh_gold", lang="ru")
            ok_raster = await generate_wrapped_image(stats, out, user_theme="standard", lang="en")
        assert ok_secret is True and ok_raster is True
        assert mock_render.await_args_list[0].kwargs["viewport_size"] == {"width": 1080, "height": 1350}

        with patch("core.image_generator.Environment", side_effect=RuntimeError("jinja err")):
            assert await generate_wrapped_image(stats, out) is False


class TestWave3TasksDialogsAndAdmin:
    @pytest.mark.asyncio
    async def test_ensure_and_send_wrapped_card(self, tmp_path: Path):
        with patch.object(tasks_mod, "MEDIA_PATH", tmp_path):
            # Render failure -> None
            with patch("core.image_generator.generate_wrapped_image", new=AsyncMock(return_value=False)):
                res_fail = await tasks_mod._ensure_wrapped_card_file("О735Б", {}, "dark", "ru", "k1")
                assert res_fail is None

            # Render success -> writes file, second call reuses existing
            async def _fake_gen(stats, output_path, **kw):
                Path(output_path).write_bytes(b"PNGDATA")
                return True

            with (
                patch("core.image_generator.generate_wrapped_image", new=AsyncMock(side_effect=_fake_gen)) as mock_gen,
                patch("bot.utils.image_compression.get_telegram_safe_image_path", side_effect=lambda p: p),
            ):
                p1 = await tasks_mod._ensure_wrapped_card_file("О735Б", {}, "dark", "ru", "k2")
                p2 = await tasks_mod._ensure_wrapped_card_file("О735Б", {}, "dark", "ru", "k2")
                assert p1 is not None and p1 == p2 and mock_gen.await_count == 1

        # _send_wrapped_card: no schedule
        redis_mock = AsyncMock()
        redis_mock.aclose = AsyncMock(side_effect=RuntimeError("close err"))
        with (
            patch.object(tasks_mod, "get_redis_client", return_value=redis_mock),
            patch("core.manager.TimetableManager.create", new=AsyncMock(return_value=None)),
        ):
            await tasks_mod._send_wrapped_card(1, "О735Б")

        # Cache hit ok
        tm_mock = SimpleNamespace(_schedules={"О735Б": {"odd": {"Пн": []}}})
        redis_hit = AsyncMock()
        redis_hit.get = AsyncMock(return_value=b"cached_fid")
        redis_hit.aclose = AsyncMock()
        with (
            patch.object(tasks_mod, "get_redis_client", return_value=redis_hit) as mock_get_redis,
            patch("core.manager.TimetableManager.create", new=AsyncMock(return_value=tm_mock)),
            patch("core.exam_schedule.load_exam_schedule", new=AsyncMock(return_value=None)),
            patch.object(tasks_mod, "get_worker_bot", new=AsyncMock(return_value=AsyncMock())),
            patch.object(tasks_mod, "_deliver_exam_photo", new=AsyncMock(return_value=("ok", None))) as mock_deliv,
        ):
            await tasks_mod._send_wrapped_card(1, "О735Б")
            mock_get_redis.assert_called_once_with(decode_responses=False)
            mock_deliv.assert_awaited_once()
            assert mock_deliv.await_args.args[2] == "cached_fid"

        # Stale cache + ensure raises -> text fallback
        redis_miss = AsyncMock()
        redis_miss.get = AsyncMock(side_effect=RuntimeError("redis down"))
        redis_miss.aclose = None
        with (
            patch.object(tasks_mod, "get_redis_client", return_value=redis_miss),
            patch("core.manager.TimetableManager.create", new=AsyncMock(return_value=tm_mock)),
            patch("core.exam_schedule.load_exam_schedule", new=AsyncMock(return_value=None)),
            patch.object(tasks_mod, "get_worker_bot", new=AsyncMock(return_value=AsyncMock())),
            patch.object(tasks_mod, "_ensure_wrapped_card_file", new=AsyncMock(side_effect=RuntimeError("pw err"))),
            patch.object(tasks_mod, "_send_message", new=AsyncMock()) as mock_msg,
        ):
            await tasks_mod._send_wrapped_card(1, "О735Б", lang="zz")
            mock_msg.assert_awaited_once()

        # Stale cache deleted, upload bad_request -> raises, upload ok -> caches file_id
        img_file = tmp_path / "card.png"
        img_file.write_bytes(b"IMG")
        redis_stale = AsyncMock()
        redis_stale.get = AsyncMock(return_value="old_fid")
        redis_stale.delete = AsyncMock(side_effect=RuntimeError("del err"))
        redis_stale.set = AsyncMock(side_effect=RuntimeError("set err"))
        redis_stale.aclose = AsyncMock()
        msg_with_photo = SimpleNamespace(photo=[SimpleNamespace(file_id="new_fid")])
        with (
            patch.object(tasks_mod, "get_redis_client", return_value=redis_stale),
            patch("core.manager.TimetableManager.create", new=AsyncMock(return_value=tm_mock)),
            patch("core.exam_schedule.load_exam_schedule", new=AsyncMock(return_value=None)),
            patch.object(tasks_mod, "get_worker_bot", new=AsyncMock(return_value=AsyncMock())),
            patch.object(tasks_mod, "_ensure_wrapped_card_file", new=AsyncMock(return_value=img_file)),
            patch.object(
                tasks_mod,
                "_deliver_exam_photo",
                new=AsyncMock(side_effect=[("bad_request", RuntimeError("stale")), ("ok", msg_with_photo)]),
            ),
        ):
            await tasks_mod._send_wrapped_card(1, "О735Б")

        redis_stale.get = AsyncMock(return_value=None)
        with (
            patch.object(tasks_mod, "get_redis_client", return_value=redis_stale),
            patch("core.manager.TimetableManager.create", new=AsyncMock(return_value=tm_mock)),
            patch("core.exam_schedule.load_exam_schedule", new=AsyncMock(return_value=None)),
            patch.object(tasks_mod, "get_worker_bot", new=AsyncMock(return_value=AsyncMock())),
            patch.object(tasks_mod, "_ensure_wrapped_card_file", new=AsyncMock(return_value=img_file)),
            patch.object(
                tasks_mod,
                "_deliver_exam_photo",
                new=AsyncMock(
                    side_effect=[
                        ("bad_request", ValueError("bad file")),
                        ("ok", SimpleNamespace(photo=[])),
                        ("blocked", None),
                    ]
                ),
            ),
        ):
            with pytest.raises(ValueError, match="bad file"):
                await tasks_mod._send_wrapped_card(1, "О735Б")
            await tasks_mod._send_wrapped_card(1, "О735Б")
            await tasks_mod._send_wrapped_card(1, "О735Б")

        with patch.object(tasks_mod, "run_async") as mock_run:
            tasks_mod.send_wrapped_card_task.fn(1, "О735Б")
            mock_run.assert_called_once()
            mock_run.call_args.args[0].close()

    @pytest.mark.asyncio
    async def test_schedule_view_on_wrapped_click(self):
        cb = AsyncMock(from_user=SimpleNamespace(id=10))
        dm_bad = MagicMock(
            current_context=MagicMock(return_value=SimpleNamespace(dialog_data={"group": "Иванов И.И."})),
            middleware_data={},
        )
        await on_wrapped_click(cb, MagicMock(), dm_bad)
        cb.answer.assert_awaited()

        dm_no_udm = MagicMock(
            current_context=MagicMock(return_value=SimpleNamespace(dialog_data={"group": "О735Б"})),
            middleware_data={},
        )
        with patch("bot.tasks.send_wrapped_card_task") as mock_task:
            await on_wrapped_click(cb, MagicMock(), dm_no_udm)
            mock_task.send.assert_called_once_with(10, "О735Б", "standard", "ru", 0, 0, 0)

        udm = AsyncMock()
        udm.get_user_language = AsyncMock(return_value="ru")
        udm.get_user_theme = AsyncMock(return_value="aurora")
        udm.get_group_social_stats = AsyncMock(return_value=None)
        udm.get_passed_exams = AsyncMock(return_value=None)
        dm_ok = MagicMock(
            current_context=MagicMock(return_value=SimpleNamespace(dialog_data={"group": "О735Б"})),
            middleware_data={"user_data_manager": udm},
        )
        with patch("bot.tasks.send_wrapped_card_task") as mock_task:
            await on_wrapped_click(cb, MagicMock(), dm_ok)
            mock_task.send.assert_called_once_with(10, "О735Б", "aurora", "ru", 0, 0, 0)

        udm.get_group_social_stats = AsyncMock(return_value=(14, 2))
        udm.get_passed_exams = AsyncMock(return_value=["2027-01-19:ЗИ"])
        with patch("bot.tasks.send_wrapped_card_task") as mock_task:
            await on_wrapped_click(cb, MagicMock(), dm_ok)
            mock_task.send.assert_called_once_with(10, "О735Б", "aurora", "ru", 14, 2, 1)

    @pytest.mark.asyncio
    async def test_admin_wrapped_broadcast_flow(self):
        dm_no_udm = MagicMock(middleware_data={})
        d0 = await get_wrapped_broadcast_data(dm_no_udm)
        assert d0["has_wrapped_targets"] is False

        cb = AsyncMock(from_user=SimpleNamespace(id=999))
        with patch("bot.dialogs.admin_menu.send_wrapped_card_task") as mock_task:
            await on_wrapped_test_self(cb, MagicMock(), dm_no_udm)
            mock_task.send.assert_called_once_with(999, "О735Б", "standard", "ru", 0, 0, 0)
        await on_wrapped_confirm_send(cb, MagicMock(), dm_no_udm)
        assert "Нет" in cb.answer.await_args.args[0]

        udm = AsyncMock()
        udm.get_user_group = AsyncMock(return_value="О735Б")
        udm.get_user_theme = AsyncMock(return_value="voenmeh_gold")
        udm.get_user_language = AsyncMock(return_value="ru")
        udm.get_group_social_stats = AsyncMock(return_value=(20, 1))
        udm.get_alive_students_with_group_theme_lang = AsyncMock(
            return_value=[(i + 1, "О735Б", "dark", "ru") for i in range(51)]
        )
        bot = AsyncMock()
        mgr = MagicMock(middleware_data={"user_data_manager": udm, "bot": bot}, switch_to=AsyncMock())

        d1 = await get_wrapped_broadcast_data(mgr)
        assert d1["has_wrapped_targets"] is True and d1["matched_count"] == 51

        with patch("bot.dialogs.admin_menu.send_wrapped_card_task") as mock_task:
            await on_wrapped_test_self(cb, MagicMock(), mgr)
            mock_task.send.assert_called_once_with(999, "О735Б", "voenmeh_gold", "ru", 20, 1, 0)

        udm.get_group_social_stats = AsyncMock(return_value=None)
        with patch("bot.dialogs.admin_menu.send_wrapped_card_task") as mock_task:
            await on_wrapped_test_self(cb, MagicMock(), mgr)
            mock_task.send.assert_called_once_with(999, "О735Б", "voenmeh_gold", "ru", 0, 0, 0)

        with patch("bot.dialogs.admin_menu.send_wrapped_card_task") as mock_task:
            await on_wrapped_confirm_send(cb, MagicMock(), mgr)
            await asyncio.sleep(0.05)
            assert mock_task.send.call_count == 51
            bot.send_message.assert_awaited()

        with patch("bot.dialogs.admin_menu.send_wrapped_card_task") as mock_task:
            mock_task.send.side_effect = RuntimeError("mq err")
            await on_wrapped_confirm_send(cb, MagicMock(), mgr)
            await asyncio.sleep(0.05)
            assert "Ошибка" in bot.send_message.await_args.args[1]

    def test_locales_wave3_keys_present_and_valid_json(self):
        required = {
            "theme_cat_secret",
            "theme_voenmeh_gold_name",
            "theme_aurora_name",
            "theme_cosmos_404_name",
            "theme_of_week_fmt",
            "share_wrapped_text",
            "wrapped_deeplink_hint",
            "btn_wrapped",
            "btn_share_wrapped",
            "btn_inline_share",
            "wrapped_generating_notice",
        }
        for loc in ("ru", "en", "zh"):
            data = json.loads(Path(f"locales/{loc}.json").read_text(encoding="utf-8"))
            assert required.issubset(data.keys())
