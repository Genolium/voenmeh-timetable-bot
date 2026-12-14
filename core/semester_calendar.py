"""Single source of truth for academic semester weeks.

All schedule week calculations (odd/even parity and week numbers) must go
through this module so that text output and generated images never disagree.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

DEFAULT_FALL_START = (9, 1)
DEFAULT_SPRING_START = (2, 8)
SEMESTER_LENGTH_WEEKS = 18

_WINTER_2026_SHORT_GROUPS: frozenset[str] = frozenset(
    {
        "А861С",
        "А862С",
        "И421С",
        "И422С",
        "А821С",
        "А521С",
        "И922С",
        "И921С",
        "КВ22",
        "КВ21",
    }
)

_WINTER_2026_LONG_GROUPS: frozenset[str] = frozenset(
    {
        "И252Б",
        "И427С",
        "Е321С",
        "Е322С",
        "Е421С",
        "Е422С",
        "Е621С",
        "Е121С",
        "Е122С",
        "А121С",
        "А123С",
        "А122С",
        "А321С",
        "А322С",
        "А421С",
        "А822С",
        "А823С",
        "Р123С",
        "Р126С",
        "Р725С",
        "Р726С",
        "Р727С",
    }
)

_STD_GROUP_RE = re.compile(r"^В?[А-ЯЁ]\d(\d)\d([БС])$")
_VUC_GROUP_RE = re.compile(r"^КВ(\d)\d$")
_MAG_GROUP_RE = re.compile(r"(?:М\d{2}|М)$")


@dataclass(frozen=True, slots=True)
class WinterCalendarPeriod:
    session_start: date
    session_end: date
    break_start: date
    break_end: date
    spring_start: date
    is_sixth_year: bool = False


@dataclass(frozen=True, slots=True)
class SemesterInfo:
    semester: str  # "fall" | "spring"
    semester_start: date
    week_number: int  # 1-based, 0 when outside active semesters
    week_key: str  # "odd" | "even"

    @property
    def is_active(self) -> bool:
        return self.week_number > 0


def _academic_year_start(target: date) -> int:
    """September starts a new academic year; August and earlier belong to the previous one."""
    return target.year if target.month >= 8 else target.year - 1


def _monday_of_week(value: date) -> date:
    return value - timedelta(days=value.weekday())


def _safe_date(year: int, month: int, day: int) -> date:
    """Construct a date, clamping Feb 29 to Feb 28 in non-leap years."""
    try:
        return date(year, month, day)
    except ValueError:
        return date(year, month, 28)


def _resolve_dates(
    target: date,
    fall_start: date | None,
    spring_start: date | None,
) -> tuple[date, date]:
    """Roll stored month/day settings onto the academic year that contains target."""
    fall_month, fall_day = (fall_start.month, fall_start.day) if fall_start else DEFAULT_FALL_START
    spring_month, spring_day = (spring_start.month, spring_start.day) if spring_start else DEFAULT_SPRING_START
    academic_year = _academic_year_start(target)
    fall = _safe_date(academic_year, fall_month, fall_day)
    spring = _safe_date(academic_year + 1, spring_month, spring_day)
    return fall, spring


def resolve_semester_dates(
    target: date,
    fall_start: date | None = None,
    spring_start: date | None = None,
) -> tuple[date, date]:
    """Public helper returning resolved (fall_start, spring_start) for target's academic year."""
    return _resolve_dates(target, fall_start, spring_start)


def get_semester_info(
    target: date,
    fall_start: date | None = None,
    spring_start: date | None = None,
) -> SemesterInfo:
    """Return semester, week number and odd/even parity for ``target``.

    Settings are stored as month/day; their year is ignored and the dates are
    rolled onto the academic year that contains ``target``. This keeps the bot
    correct when the admin forgets to update the year every September.
    """
    fall, spring = _resolve_dates(target, fall_start, spring_start)

    if target >= spring:
        semester = "spring"
        semester_start = spring
    else:
        semester = "fall"
        semester_start = fall

    if target < semester_start:
        week_number = 0
    else:
        start_monday = _monday_of_week(semester_start)
        target_monday = _monday_of_week(target)
        weeks_since_start = (target_monday - start_monday).days // 7
        week_number = weeks_since_start + 1

    # Fall semester runs through January; spring ends after 18 weeks.
    if semester == "spring" and target >= semester_start + timedelta(weeks=SEMESTER_LENGTH_WEEKS):
        week_number = 0

    clamped_week = max(week_number, 0)
    week_key = "odd" if clamped_week % 2 == 1 else "even"
    return SemesterInfo(
        semester=semester,
        semester_start=semester_start,
        week_number=clamped_week,
        week_key=week_key,
    )


def get_winter_calendar_for_group(
    group_name: str | None,
    *,
    academic_year: int = 2026,
    spring_start: date | None = None,
) -> WinterCalendarPeriod | None:
    """Возвращает точные даты зимней сессии и каникул 2026/27 по группе/курсу."""
    if academic_year != 2026:
        return None

    eff_spring = spring_start or date(2027, 2, 8)
    break_end = eff_spring - timedelta(days=1)

    short_period = WinterCalendarPeriod(
        session_start=date(2026, 12, 28),
        session_end=date(2027, 1, 24),
        break_start=date(2027, 1, 25),
        break_end=break_end,
        spring_start=eff_spring,
    )
    long_period = WinterCalendarPeriod(
        session_start=date(2026, 12, 28),
        session_end=date(2027, 1, 31),
        break_start=date(2027, 2, 1),
        break_end=break_end,
        spring_start=eff_spring,
    )
    sixth_period = WinterCalendarPeriod(
        session_start=date(2026, 12, 28),
        session_end=break_end,
        break_start=eff_spring,
        break_end=date(2027, 2, 28),
        spring_start=date(2027, 3, 1),
        is_sixth_year=True,
    )

    g = str(group_name or "").strip().upper()
    if g in _WINTER_2026_SHORT_GROUPS:
        return short_period
    if g in _WINTER_2026_LONG_GROUPS:
        return long_period
    if g and _MAG_GROUP_RE.search(g):
        return short_period

    std_m = _STD_GROUP_RE.match(g)
    if std_m:
        year_digit, degree = std_m.group(1), std_m.group(2)
        if year_digit in {"5", "4"}:
            return short_period
        if year_digit == "3":
            return long_period if degree == "Б" else short_period
        if year_digit == "1":
            return sixth_period
        return long_period

    vuc_m = _VUC_GROUP_RE.match(g)
    if vuc_m:
        yd = vuc_m.group(1)
        if yd == "1":
            return sixth_period
        return long_period if yd == "6" else short_period

    return long_period


def get_winter_day_status(
    target_date: date,
    group_name: str | None,
    *,
    spring_start: date | None = None,
) -> tuple[str | None, WinterCalendarPeriod | None]:
    """Определяет статус дня («session» | «vacation» | None) по графику 2026/27."""
    acad_year = _academic_year_start(target_date)
    period = get_winter_calendar_for_group(group_name, academic_year=acad_year, spring_start=spring_start)
    if period is None:
        return None, None
    if period.session_start <= target_date <= period.session_end:
        return "session", period
    if period.break_start <= target_date <= period.break_end:
        return "vacation", period
    return None, None
