from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.dialogs.schedule_view import get_schedule_data
from core.manager import TimetableManager
from core.semester_calendar import (
    DEFAULT_SPRING_START,
    get_winter_calendar_for_group,
    get_winter_day_status,
    resolve_semester_dates,
)


class TestWinterCalendar2026:
    def test_default_spring_start_and_group_rules(self):
        assert DEFAULT_SPRING_START == (2, 8)
        fall, spring = resolve_semester_dates(date(2026, 12, 14))
        assert fall == date(2026, 9, 1) and spring == date(2027, 2, 8)

        # Non-2026 academic year returns None
        assert get_winter_calendar_for_group("О735Б", academic_year=2025) is None
        assert get_winter_day_status(date(2026, 1, 10), "О735Б") == (None, None)

        # Short session (ends Jan 24, break Jan 25 - Feb 7)
        for grp in ("А861С", "А862С", "О755Б", "Е142С", "А331С", "А4М11", "Б6М21", "КВ21", "КВ41"):
            p = get_winter_calendar_for_group(grp)
            assert p is not None
            assert p.session_end == date(2027, 1, 24)
            assert p.break_start == date(2027, 1, 25)
            assert p.break_end == date(2027, 2, 7)

        # Long session (ends Jan 31, break Feb 1 - Feb 7)
        for grp in ("И252Б", "И427С", "А161С", "А931Б", "КВ61", "И427С", "Е321С", "Р727С", "09С41", None):
            p = get_winter_calendar_for_group(grp)
            assert p is not None
            assert p.session_end == date(2027, 1, 31)
            assert p.break_start == date(2027, 2, 1)
            assert p.break_end == date(2027, 2, 7)

        # Sixth-year specialist (practices through Feb 7, break through Feb 28)
        for grp in ("А111С", "КВ11"):
            p = get_winter_calendar_for_group(grp)
            assert p is not None and p.is_sixth_year is True
            assert p.break_start == date(2027, 2, 8)
            assert p.break_end == date(2027, 2, 28)
            assert p.spring_start == date(2027, 3, 1)

        # Day statuses across boundary dates
        assert get_winter_day_status(date(2026, 12, 27), "О735Б") == (None, None)
        assert get_winter_day_status(date(2026, 12, 28), "О735Б")[0] == "session"
        assert get_winter_day_status(date(2027, 1, 24), "О755Б")[0] == "session"
        assert get_winter_day_status(date(2027, 1, 25), "О755Б")[0] == "vacation"
        assert get_winter_day_status(date(2027, 2, 7), "О755Б")[0] == "vacation"
        assert get_winter_day_status(date(2027, 2, 8), "О755Б") == (None, None)
        assert get_winter_day_status(date(2027, 2, 10), "А111С")[0] == "vacation"

    @pytest.mark.asyncio
    async def test_manager_and_dialog_winter_vacation(self):
        redis_mock = AsyncMock()
        redis_mock.get = AsyncMock(return_value=None)
        sched_data = {
            "О755Б": {
                "odd": {
                    "Понедельник": [{"subject": "Физика", "start_time_raw": "09:00"}],
                    "Воскресенье": [{"subject": "Физика", "start_time_raw": "09:00"}],
                },
                "even": {
                    "Понедельник": [{"subject": "Физика", "start_time_raw": "09:00"}],
                },
            },
            "__teachers_index__": {
                "Иванов И.И.": [{"day": "Понедельник", "week_code": "0", "subject": "Физика", "start_time_raw": "09:00"}]
            },
        }
        tm = TimetableManager(sched_data, redis_mock)

        # Regular day before Dec 28 shows classes
        dec21 = await tm.get_schedule_for_day("О755Б", target_date=date(2026, 12, 21))
        assert dec21 and dec21["is_session_period"] is False and len(dec21["lessons"]) == 1

        # Dec 28 hides regular classes even without Excel exam cache
        dec28 = await tm.get_schedule_for_day("О755Б", target_date=date(2026, 12, 28))
        assert dec28 and dec28["is_session_period"] is True and dec28["is_vacation_period"] is False and dec28["lessons"] == []

        # Jan 25 for 2nd-year group is winter vacation
        jan25 = await tm.get_schedule_for_day("О755Б", target_date=date(2027, 1, 25))
        assert jan25 and jan25["is_vacation_period"] is True and jan25["vacation_end_iso"] == "2027-02-07"

        # Feb 8 is spring semester day 1 -> classes resume
        feb08 = await tm.get_schedule_for_day("О755Б", target_date=date(2027, 2, 8))
        assert (
            feb08
            and feb08["is_session_period"] is False
            and feb08["is_vacation_period"] is False
            and len(feb08["lessons"]) == 1
        )

        # Teacher schedule hides regular classes during Feb 2 vacation week even without exam cache
        t_vac = await tm.get_teacher_schedule("Иванов И.И.", target_date=date(2027, 2, 2))
        assert t_vac and t_vac["is_session_period"] is True and t_vac["is_vacation_period"] is True

        # schedule_view.get_schedule_data renders winter break caption and hides session exams shortcut
        udm = AsyncMock()
        udm.get_user_language = AsyncMock(return_value="ru")
        udm.get_user_group = AsyncMock(return_value="О755Б")
        udm.get_user_type = AsyncMock(return_value="student")
        udm.get_user_rules = AsyncMock(return_value=[])
        udm.get_group_social_stats = AsyncMock(return_value=(5, 10))
        ctx = SimpleNamespace(dialog_data={"group": "О755Б", "current_date_iso": "2027-01-25"})
        dm = MagicMock(
            current_context=MagicMock(return_value=ctx),
            middleware_data={"manager": tm, "user_data_manager": udm},
            event=SimpleNamespace(from_user=SimpleNamespace(id=1)),
        )
        view_data = await get_schedule_data(dm)
        assert "Зимние каникулы" in view_data["empty_caption"]
        assert view_data["show_session_exams"] is False
        assert Path("locales/ru.json").exists()
