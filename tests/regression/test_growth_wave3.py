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
    _build_hero_summary,
    _build_poster_dna_line,
    _build_poster_exam_line,
    _build_poster_pillars,
    _build_poster_social_line,
    _build_telemetry_cards,
    _choose_persona,
    _compute_workload_rank,
    _extract_start_time,
    _find_next_exam_label,
    _fmt_ru_float,
    _infer_building,
    _plural_hops,
    _plural_pairs,
    _plural_students,
    _resolve_semester_period,
    _room_building_tag,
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
        assert "УЛК" in _infer_building("322*")
        assert _infer_building("спортзал") == "Спорткомплекс"
        assert _infer_building("СК11") == "Спорткомплекс"
        assert _infer_building("дистанционно") == "Дистанционно"
        assert _infer_building("314") == "Главный корпус"
        assert _infer_building("гк 101") == "Главный корпус"
        assert _infer_building("общ 2") == "Кампус ВОЕНМЕХа"

        assert _plural_pairs(1) == "пара"
        assert _plural_pairs(2) == "пары"
        assert _plural_pairs(11) == "пар"
        assert _plural_pairs(24) == "пары"
        assert _plural_pairs(40) == "пар"
        assert _plural_hops(1) == "перебежка"
        assert _plural_hops(12) == "перебежек"
        assert _plural_hops(64) == "перебежки"
        assert _plural_hops(25) == "перебежек"
        assert _plural_students(1) == "студент"
        assert _plural_students(2) == "студента"
        assert _plural_students(11) == "студентов"
        assert _plural_students(29) == "студентов"
        assert _fmt_ru_float(12.0) == "12"
        assert _fmt_ru_float(5.8) == "5,8"

        assert _room_building_tag("") is None
        assert _room_building_tag("дистанционно") is None
        assert _room_building_tag("ВЦ 371") is None
        assert _room_building_tag("СК11") is None
        assert _room_building_tag("ТМП-2") is None
        assert _room_building_tag("БЦ") is None
        assert _room_building_tag("322*") == "ulk"
        assert _room_building_tag("314") == "gk"
        assert _room_building_tag("гк 101") == "gk"
        from core.wrapped import _SLOT_ORDER

        assert _SLOT_ORDER["20:05"] == 7
        assert _extract_start_time({"start_time_raw": "10:50"}) == "10:50"
        assert _extract_start_time({"time": "12:40-14:10"}) == "12:40"
        assert _extract_start_time({}) == ""

        assert _choose_persona(0, 0, 0, 0, 0)[0] == "🌙"
        assert _choose_persona(300, 19, 10, 20, 40, total_hours=450)[0] == "🔥"
        assert _choose_persona(200, 12.5, 0, 30, 70, workload_rank=1, workload_total_groups=10, total_hours=300)[0] == "🔥"
        assert _choose_persona(200, 12.5, 0, 30, 70, early_9_lessons=0, late_pct=60)[0] == "🦇"
        assert _choose_persona(200, 12.5, 0, 30, 70, early_9_lessons=8, late_pct=50)[0] == "🦇"
        assert _choose_persona(160, 10, 30, 20, 20, lab_lessons=48)[0] == "⚗️"
        assert _choose_persona(180, 11, 5, 20, 40, early_9_lessons=40, late_lessons=16)[0] == "🌅"
        sprinter = _choose_persona(180, 11, 5, 20, 40, campus_hops=32, campus_km=5.8)
        assert sprinter[0] == "🏃" and "км" not in sprinter[2]
        assert _choose_persona(180, 11, 5, 20, 40, saturday_lessons=16)[0] == "🗓"
        assert _choose_persona(160, 10, 5, 20, 40, free_weekdays=["Пт"], early_9_lessons=0)[0] == "🌿"
        assert _choose_persona(160, 10, 5, 50, 20, early_9_lessons=16)[0] == "🎧"
        assert _choose_persona(160, 10, 5, 20, 60, early_9_lessons=16)[0] == "🛠"
        assert _choose_persona(160, 10, 10, 35, 45, early_9_lessons=16)[0] == "🚀"

        # Workload rank branches: empty, non-positive, meta/invalid/empty schedules, #1, top-25%, >=70%, middle
        assert _compute_workload_rank(0, {}, 8, 8) == (0, 0, "")
        assert _compute_workload_rank(
            10, {"__meta__": {}, "BAD": "x", "EMPTY": {"odd": "bad", "even": {"Пн": "bad"}}}, 8, 8
        ) == (
            0,
            0,
            "",
        )
        all_s = {f"G{i}": {"odd": {"Пн": [{"subject": "X"}] * (i + 1)}} for i in range(10)}
        assert "#1 по нагрузке" in _compute_workload_rank(80, all_s, 8, 8)[2]
        assert "Топ-" in _compute_workload_rank(72, all_s, 8, 8)[2]
        assert "Золотая середина" in _compute_workload_rank(40, all_s, 8, 8)[2]
        assert "Легче" in _compute_workload_rank(8, all_s, 8, 8)[2]

        # Telemetry 4th slot fallbacks (free weekday, saturday, teachers)
        c_free = _build_telemetry_cards(
            early_9_lessons=0,
            late_lessons=0,
            late_pct=0,
            campus_hops=0,
            campus_km=0.0,
            max_day_lessons=3,
            max_day_name="",
            free_weekdays=["Пт"],
            saturday_lessons=0,
            unique_teachers_count=5,
            unique_rooms_count=4,
        )
        assert c_free[3]["label"] == "Выходной"
        c_sat = _build_telemetry_cards(
            early_9_lessons=16,
            late_lessons=16,
            late_pct=15,
            campus_hops=8,
            campus_km=1.4,
            max_day_lessons=5,
            max_day_name="Пятница",
            free_weekdays=[],
            saturday_lessons=16,
            unique_teachers_count=5,
            unique_rooms_count=4,
        )
        assert c_sat[2]["label"] == "ГК ↔ УЛК" and c_sat[3]["label"] == "По субботам"
        c_teach = _build_telemetry_cards(
            early_9_lessons=16,
            late_lessons=16,
            late_pct=15,
            campus_hops=0,
            campus_km=0.0,
            max_day_lessons=5,
            max_day_name="Пятница",
            free_weekdays=[],
            saturday_lessons=0,
            unique_teachers_count=7,
            unique_rooms_count=6,
        )
        assert c_teach[2]["label"] == "Макс. за день" and c_teach[3]["label"] == "Преподавателей"

        assert "Нет" in _find_next_exam_label([], date(2026, 12, 13))
        exams = [
            {"date_iso": "bad-date", "subject": "X"},
            {"date_iso": "2026-12-01", "date_label": "01.12", "subject": "Физика"},
            {"date_iso": "2027-01-20", "date_label": "20.01", "subject": "Защита информации"},
        ]
        assert "через" in _find_next_exam_label(exams, date(2027, 1, 10))
        assert "Защита" in _find_next_exam_label(exams, date(2027, 2, 1))

        # Poster hero summary branches (middot-free Russian copy, no echo with pillars)
        assert "свободном режиме" in _build_hero_summary(
            total_lessons=0,
            total_hours=0,
            total_days_equiv=0.0,
            workload_rank=0,
            workload_total_groups=0,
            early_9_lessons=0,
            late_pct=0,
            campus_hops=0,
            persona_tagline="",
        )
        assert "18,8 суток" in _build_hero_summary(
            total_lessons=300,
            total_hours=450,
            total_days_equiv=18.8,
            workload_rank=10,
            workload_total_groups=100,
            early_9_lessons=20,
            late_pct=10,
            campus_hops=0,
            persona_tagline="Плотно",
        )
        assert "будильник" in _build_hero_summary(
            total_lessons=200,
            total_hours=300,
            total_days_equiv=12.5,
            workload_rank=80,
            workload_total_groups=100,
            early_9_lessons=0,
            late_pct=60,
            campus_hops=32,
            persona_tagline="Ночная смена",
        )
        assert "город засыпает" in _build_hero_summary(
            total_lessons=200,
            total_hours=300,
            total_days_equiv=12.5,
            workload_rank=80,
            workload_total_groups=100,
            early_9_lessons=8,
            late_pct=50,
            campus_hops=0,
            persona_tagline="Ночная смена",
        )
        assert "25% пар после 16:45" in _build_hero_summary(
            total_lessons=224,
            total_hours=336,
            total_days_equiv=14.0,
            workload_rank=80,
            workload_total_groups=100,
            early_9_lessons=0,
            late_pct=25,
            campus_hops=32,
            persona_tagline="Спринтер",
        )
        assert "самый подвижный маршрут" in _build_hero_summary(
            total_lessons=224,
            total_hours=336,
            total_days_equiv=14.0,
            workload_rank=80,
            workload_total_groups=100,
            early_9_lessons=0,
            late_pct=0,
            campus_hops=32,
            persona_tagline="Спринтер",
        )
        assert "ровный ритм." in _build_hero_summary(
            total_lessons=160,
            total_hours=240,
            total_days_equiv=10.0,
            workload_rank=80,
            workload_total_groups=100,
            early_9_lessons=16,
            late_pct=10,
            campus_hops=0,
            persona_tagline="Ровный ритм.",
        )
        assert (
            _build_hero_summary(
                total_lessons=160,
                total_hours=240,
                total_days_equiv=10.0,
                workload_rank=0,
                workload_total_groups=0,
                early_9_lessons=16,
                late_pct=10,
                campus_hops=0,
                persona_tagline="",
            )
            == "240 ч в кампусе за семестр."
        )

        # Poster pillars: all 5 first-pillar kinds + all 6 third-pillar fallbacks + room branches
        p_rank_free = _build_poster_pillars(
            total_lessons=300,
            total_hours=450,
            total_days_equiv=18.8,
            workload_rank=10,
            workload_total_groups=100,
            campus_hops=0,
            campus_km=0.0,
            early_9_lessons=0,
            top_room="328*",
            main_building="УЛК, 1-я Красноармейская, 13",
            free_weekdays=["Пт"],
            saturday_lessons=0,
            max_day_lessons=5,
        )
        assert p_rank_free[0]["value"] == "#10" and p_rank_free[0]["accent"] is True
        assert p_rank_free[1]["detail"] == "УЛК, 1-я Красноармейская"
        assert p_rank_free[2]["value"] == "Пятница"

        p_hops_sat = _build_poster_pillars(
            total_lessons=200,
            total_hours=300,
            total_days_equiv=12.5,
            workload_rank=80,
            workload_total_groups=100,
            campus_hops=24,
            campus_km=4.3,
            early_9_lessons=8,
            top_room="314",
            main_building="Главный корпус",
            free_weekdays=[],
            saturday_lessons=16,
            max_day_lessons=4,
        )
        assert p_hops_sat[0]["value"] == "24" and p_hops_sat[1]["detail"] == "Главный корпус"
        assert p_hops_sat[2]["label"] == "По субботам"

        p_early0_hops = _build_poster_pillars(
            total_lessons=160,
            total_hours=240,
            total_days_equiv=10.0,
            workload_rank=80,
            workload_total_groups=100,
            campus_hops=4,
            campus_km=0.7,
            early_9_lessons=0,
            top_room="314",
            main_building="Главный корпус",
            free_weekdays=[],
            saturday_lessons=0,
            max_day_lessons=4,
        )
        assert p_early0_hops[0]["value"] == "0" and p_early0_hops[2]["label"] == "Перебежек ГК–УЛК"

        p_early24_rank = _build_poster_pillars(
            total_lessons=180,
            total_hours=270,
            total_days_equiv=11.2,
            workload_rank=80,
            workload_total_groups=100,
            campus_hops=0,
            campus_km=0.0,
            early_9_lessons=32,
            top_room="314",
            main_building="Главный корпус",
            free_weekdays=[],
            saturday_lessons=0,
            max_day_lessons=4,
        )
        assert p_early24_rank[0]["value"] == "32" and p_early24_rank[2]["label"] == "Нагрузка в вузе"

        p_hours_max = _build_poster_pillars(
            total_lessons=140,
            total_hours=210,
            total_days_equiv=8.8,
            workload_rank=0,
            workload_total_groups=0,
            campus_hops=0,
            campus_km=0.0,
            early_9_lessons=8,
            top_room="314",
            main_building="Главный корпус",
            free_weekdays=[],
            saturday_lessons=0,
            max_day_lessons=4,
        )
        assert p_hours_max[0]["value"] == "210 ч" and p_hours_max[2]["label"] == "Максимум за день"

        p_rank_early0 = _build_poster_pillars(
            total_lessons=200,
            total_hours=300,
            total_days_equiv=12.5,
            workload_rank=5,
            workload_total_groups=100,
            campus_hops=0,
            campus_km=0.0,
            early_9_lessons=0,
            top_room="314",
            main_building="Главный корпус",
            free_weekdays=[],
            saturday_lessons=0,
            max_day_lessons=4,
        )
        assert p_rank_early0[0]["value"] == "#5" and p_rank_early0[2]["label"] == "Подъёмов к 9:00"

        # Poster exam & social footer lines
        assert "без назначенных" in _build_poster_exam_line([], 0, date(2026, 12, 21))
        assert "Ближайший экзамен: 20.01" in _build_poster_exam_line(exams, 0, date(2027, 1, 10))
        assert "Сдано 1 из 3, далее 20.01" in _build_poster_exam_line(exams, 1, date(2027, 1, 10))
        assert "последний 20.01" in _build_poster_exam_line(exams, 3, date(2027, 2, 1))

        assert _build_poster_social_line(21, 9, 311, 390, 300) == "21 студент в боте, #9 в вузе"
        assert _build_poster_social_line(12, 0, 43, 390, 444) == "12 студентов в боте"
        assert _build_poster_social_line(0, 0, 43, 390, 444) == "Место #43 из 390 по нагрузке"
        assert _build_poster_social_line(0, 0, 0, 0, 300) == "300 ч за семестр"

        assert _build_poster_dna_line(0, 0, 0) == ""
        assert _build_poster_dna_line(100, 0, 0) == "Лекции 100%"
        assert _build_poster_dna_line(36, 64, 0) == "Лекции 36%, практики 64%"
        assert _build_poster_dna_line(35, 41, 24) == "Лекции 35%, практики 41%, лабы 24%"

    def test_compute_stats_hash_and_caption(self):
        empty = compute_wrapped_stats("о735б", {}, today=date(2026, 12, 13))
        assert empty["total_lessons"] == 0 and empty["group"] == "О735Б"

        sched = {
            "odd": {
                "Понедельник": [
                    {
                        "subject": "Физика",
                        "teachers": "Петров П.П., , Сидоров С.С.",
                        "room": "101",
                        "type": "Пр",
                        "start_time_raw": "09:00",
                    },
                    {
                        "subject": "Инфо",
                        "teachers": "Орлов О.О.",
                        "room": "322*",
                        "type": "Лаб",
                        "start_time_raw": "16:45",
                    },
                ],
                "Суббота": [
                    {
                        "subject": "Физра",
                        "teachers": "",
                        "room": "спортзал",
                        "type": "",
                        "time": "12:40-14:10",
                    },
                ],
                "Вторник": [],
            },
            "even": {
                "Понедельник": "invalid",
                "Вторник": [
                    "bad",
                    {
                        "subject": "Алгебра",
                        "teachers": "Иванов И.И.",
                        "room": "322*",
                        "type": "Лек",
                        "start_time_raw": "10:50",
                    },
                    {
                        "subject": "Алгебра",
                        "teachers": "Иванов И.И.",
                        "room": "322*",
                        "type": "Лек",
                        "start_time_raw": "12:40",
                    },
                    {"subject": "", "teachers": "", "room": "кабинет не указан", "type": "Лаб"},
                ],
            },
        }
        stats = compute_wrapped_stats(
            "О735Б",
            sched,
            {"exams": "invalid"},
            all_schedules={"О735Б": sched, "Г2": {"odd": {"Пн": [{"subject": "A"}]}}},
            group_users_count=18,
            group_rank=4,
            passed_exams_count=1,
            today=date(2026, 12, 13),
        )
        assert stats["total_lessons"] > 0
        assert stats["top_subject"] == "Алгебра"
        assert stats["campus_hops"] > 0
        assert stats["early_9_lessons"] > 0 and stats["late_lessons"] > 0
        assert len(stats["weekday_bars"]) == 6 and len(stats["telemetry_cards"]) == 4
        assert stats["total_lessons_word"] == _plural_pairs(stats["total_lessons"])
        assert stats["avg_per_week_ru"].endswith("пар/нед")
        assert stats["poster_dna_line"] != ""
        assert len(stats["poster_pillars"]) == 3
        assert "·" not in stats["hero_summary"] and "·" not in stats["poster_exam_line"]
        assert "·" not in stats["poster_social_line"]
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
        cap = format_wrapped_caption(stats_with_exams, days_in_bot=240, theme_name="Без MAX", theme_share_pct=0.3)
        assert "Voenmeh Wrapped 2026" in cap and "Сессия" in cap and "18" in cap
        assert "240 дн." in cap and "«Без MAX»" in cap and "0.3%" in cap and len(cap) <= 1024

        cap_theme_only = format_wrapped_caption(stats_with_exams, theme_name="Орбита", theme_share_pct=1.0)
        assert "Тема «Орбита»" in cap_theme_only

        stats_plain = {**stats, "group_users_count": 0, "exams_total": 0}
        assert "Сессия" not in format_wrapped_caption(stats_plain)

        # Semester period resolves January winter session to previous autumn year
        assert _resolve_semester_period(date(2026, 12, 26)) == ("Осень", "2026", "Осень 2026")
        assert _resolve_semester_period(date(2027, 1, 15)) == ("Осень", "2026", "Осень 2026")
        assert _resolve_semester_period(date(2027, 5, 20)) == ("Весна", "2027", "Весна 2027")

        stats_jan = compute_wrapped_stats("О735Б", sched, today=date(2027, 1, 10))
        assert stats_jan["year_label"] == "2026" and stats_jan["period_label"] == "Осень 2026"
        assert "Voenmeh Wrapped 2026" in format_wrapped_caption(stats_jan)

        # Caption hides misleading 0/N when exam progress is unknown / zero
        cap_unknown_progress = format_wrapped_caption(
            {**stats_with_exams, "exams_total": 3, "exams_passed": 0},
        )
        assert "Сессия: <b>3 экз.</b>" in cap_unknown_progress
        assert "0/3" not in cap_unknown_progress
        cap_known_progress = format_wrapped_caption(
            {**stats_with_exams, "exams_total": 3, "exams_passed": 1},
        )
        assert "Сессия: <b>1/3</b>" in cap_known_progress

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
        stats = compute_wrapped_stats("О735Б", {}, today=date(2027, 1, 10))
        out = str(tmp_path / "wrapped.png")
        with patch("core.image_generator._render_html_to_png", new=AsyncMock(return_value=True)) as mock_render:
            ok_secret = await generate_wrapped_image(stats, out, user_theme="voenmeh_gold", lang="ru")
            ok_raster = await generate_wrapped_image(stats, out, user_theme="standard", lang="en")
        assert ok_secret is True and ok_raster is True
        assert mock_render.await_args_list[0].kwargs["viewport_size"] == {"width": 1080, "height": 1350}
        assert "Осень 2026" in mock_render.await_args_list[0].args[0]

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
        tasks_mod._reset_worker_timetable_cache()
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
            mock_task.send.assert_called_once_with(10, "О735Б", "standard", "ru", 0, 0, 0, 0, 0.0)

        udm = AsyncMock()
        udm.get_user_language = AsyncMock(return_value="ru")
        udm.get_user_theme = AsyncMock(return_value="aurora")
        udm.get_group_social_stats = AsyncMock(return_value=None)
        udm.get_passed_exams = AsyncMock(return_value=None)
        udm.get_user_wrapped_personal = AsyncMock(return_value=None)
        dm_ok = MagicMock(
            current_context=MagicMock(return_value=SimpleNamespace(dialog_data={"group": "О735Б"})),
            middleware_data={"user_data_manager": udm},
        )
        with patch("bot.tasks.send_wrapped_card_task") as mock_task:
            await on_wrapped_click(cb, MagicMock(), dm_ok)
            mock_task.send.assert_called_once_with(10, "О735Б", "aurora", "ru", 0, 0, 0, 0, 0.0)

        udm.get_group_social_stats = AsyncMock(return_value=(14, 2))
        udm.get_passed_exams = AsyncMock(return_value=["2027-01-19:ЗИ"])
        udm.get_user_wrapped_personal = AsyncMock(return_value=(120, 1.5))
        with patch("bot.tasks.send_wrapped_card_task") as mock_task:
            await on_wrapped_click(cb, MagicMock(), dm_ok)
            mock_task.send.assert_called_once_with(10, "О735Б", "aurora", "ru", 14, 2, 1, 120, 1.5)

    @pytest.mark.asyncio
    async def test_admin_wrapped_broadcast_flow(self):
        dm_no_udm = MagicMock(middleware_data={})
        d0 = await get_wrapped_broadcast_data(dm_no_udm)
        assert d0["has_wrapped_targets"] is False

        cb = AsyncMock(from_user=SimpleNamespace(id=999))
        with patch("bot.dialogs.admin_menu.send_wrapped_card_task") as mock_task:
            await on_wrapped_test_self(cb, MagicMock(), dm_no_udm)
            mock_task.send.assert_called_once_with(999, "О735Б", "standard", "ru", 0, 0, 0, 0, 0.0)
        await on_wrapped_confirm_send(cb, MagicMock(), dm_no_udm)
        assert "Нет" in cb.answer.await_args.args[0]

        udm = AsyncMock()
        udm.get_user_group = AsyncMock(return_value="О735Б")
        udm.get_user_theme = AsyncMock(return_value="voenmeh_gold")
        udm.get_user_language = AsyncMock(return_value="ru")
        udm.get_group_social_stats = AsyncMock(return_value=(20, 1))
        udm.get_user_wrapped_personal = AsyncMock(return_value=(300, 0.4))
        udm.get_alive_students_registration_days = AsyncMock(return_value={1: 42})
        udm.get_alive_students_with_group_theme_lang = AsyncMock(
            return_value=[(i + 1, "О735Б", "dark", "ru") for i in range(51)]
        )
        bot = AsyncMock()
        mgr = MagicMock(middleware_data={"user_data_manager": udm, "bot": bot}, switch_to=AsyncMock())

        d1 = await get_wrapped_broadcast_data(mgr)
        assert d1["has_wrapped_targets"] is True and d1["matched_count"] == 51

        with patch("bot.dialogs.admin_menu.send_wrapped_card_task") as mock_task:
            await on_wrapped_test_self(cb, MagicMock(), mgr)
            mock_task.send.assert_called_once_with(999, "О735Б", "voenmeh_gold", "ru", 20, 1, 0, 300, 0.4)

        udm.get_group_social_stats = AsyncMock(return_value=None)
        udm.get_user_wrapped_personal = AsyncMock(return_value=None)
        with patch("bot.dialogs.admin_menu.send_wrapped_card_task") as mock_task:
            await on_wrapped_test_self(cb, MagicMock(), mgr)
            mock_task.send.assert_called_once_with(999, "О735Б", "voenmeh_gold", "ru", 0, 0, 0, 0, 0.0)

        with patch("bot.dialogs.admin_menu.send_wrapped_card_task") as mock_task:
            await on_wrapped_confirm_send(cb, MagicMock(), mgr)
            await asyncio.sleep(0.05)
            assert mock_task.send.call_count == 51
            assert mock_task.send.call_args_list[0].args == (1, "О735Б", "dark", "ru", 51, 1, 0, 42, 100.0)
            bid = mock_task.send.call_args_list[0].kwargs["broadcast_id"]
            assert bid.startswith("wrapped:")
            assert all(c.kwargs["broadcast_id"] == bid for c in mock_task.send.call_args_list)
            bot.send_message.assert_awaited()

        with patch("bot.dialogs.admin_menu.send_wrapped_card_task") as mock_task:
            mock_task.send.side_effect = RuntimeError("mq err")
            await on_wrapped_confirm_send(cb, MagicMock(), mgr)
            await asyncio.sleep(0.05)
            assert "Ошибка" in bot.send_message.await_args.args[1]

    @pytest.mark.asyncio
    async def test_user_data_wrapped_personal_and_reg_days(self, tmp_path: Path):
        udm = UserDataManager(db_url=f"sqlite+aiosqlite:///{tmp_path / 'wrapped_udm.db'}")
        await udm.init_db()
        assert await udm.get_user_wrapped_personal(1, "dark") == (0, 0.0)
        assert await udm.get_alive_students_registration_days() == {}

        await udm.register_user(1, "u1")
        await udm.set_user_group(1, "О735Б")
        await udm.set_user_theme(1, "orbit")
        await udm.register_user(2, "u2")
        await udm.set_user_group(2, "О735Б")
        await udm.set_user_theme(2, "standard")

        days, pct = await udm.get_user_wrapped_personal(1, "orbit")
        assert days >= 1 and pct == 50.0
        days_map = await udm.get_alive_students_registration_days()
        assert set(days_map.keys()) == {1, 2} and days_map[1] >= 1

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
