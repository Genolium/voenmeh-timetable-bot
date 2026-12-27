"""Расчёт статистики и генерация текста «Voenmeh Wrapped 2026» для студенческой группы."""

from __future__ import annotations

import hashlib
import html
import json
import re
from collections import Counter
from datetime import date, datetime
from typing import Any

from core.config import MOSCOW_TZ
from core.semester_calendar import get_semester_info

_SLOT_ORDER: dict[str, int] = {
    "09:00": 1,
    "9:00": 1,
    "10:50": 2,
    "12:40": 3,
    "14:55": 4,
    "16:45": 5,
    "18:30": 6,
    "20:05": 7,
    "20:20": 7,
}
_DAYS_ORDER: tuple[tuple[str, str], ...] = (
    ("Понедельник", "Пн"),
    ("Вторник", "Вт"),
    ("Среда", "Ср"),
    ("Четверг", "Чт"),
    ("Пятница", "Пт"),
    ("Суббота", "Сб"),
)
_DAY_SHORT: dict[str, str] = dict(_DAYS_ORDER)
_DAY_FULL: dict[str, str] = {short: full for full, short in _DAYS_ORDER}
_TEACHER_SPLIT_RE = re.compile(r"\s*[;,]\s*")


def _plural_pairs(n: int) -> str:
    """Склоняет слово «пара» для целого числа."""
    mod100 = abs(n) % 100
    mod10 = abs(n) % 10
    if 11 <= mod100 <= 14:
        return "пар"
    if mod10 == 1:
        return "пара"
    if 2 <= mod10 <= 4:
        return "пары"
    return "пар"


def _plural_students(n: int) -> str:
    """Склоняет слово «студент» для целого числа."""
    mod100 = abs(n) % 100
    mod10 = abs(n) % 10
    if 11 <= mod100 <= 14:
        return "студентов"
    if mod10 == 1:
        return "студент"
    if 2 <= mod10 <= 4:
        return "студента"
    return "студентов"


def _fmt_ru_float(value: float) -> str:
    """Форматирует дробное число с русской запятой без лишнего .0."""
    text = f"{value:.1f}"
    if text.endswith(".0"):
        return text[:-2]
    return text.replace(".", ",")


def _plural_hops(n: int) -> str:
    """Склоняет слово «перебежка» для целого числа."""
    mod100 = abs(n) % 100
    mod10 = abs(n) % 10
    if 11 <= mod100 <= 14:
        return "перебежек"
    if mod10 == 1:
        return "перебежка"
    if 2 <= mod10 <= 4:
        return "перебежки"
    return "перебежек"


def _infer_building(room: str) -> str:
    """Определяет корпус по самой частой аудитории (* — УЛК)."""
    low = room.lower().strip()
    if not low:
        return "Кампус ВОЕНМЕХа"
    if "*" in room or "улк" in low:
        return "УЛК, 1-я Красноармейская, 13"
    if "дист" in low or "онлайн" in low:
        return "Дистанционно"
    if "спорт" in low or low.startswith("ск"):
        return "Спорткомплекс"
    if "глав" in low or "гк" in low or low[0].isdigit():
        return "Главный корпус"
    return "Кампус ВОЕНМЕХа"


def _room_building_tag(room: str) -> str | None:
    """Возвращает тег корпуса ('ulk' | 'gk') для подсчёта перебежек за день."""
    low = room.lower().strip()
    if not low or "не указан" in low or "дист" in low or "онлайн" in low or "спорт" in low:
        return None
    if "*" in room or "улк" in low:
        return "ulk"
    if "гк" in low or "глав" in low or low[0].isdigit():
        return "gk"
    return None


def _extract_start_time(lesson: dict[str, Any]) -> str:
    """Извлекает время начала пары из start_time_raw или диапазона time."""
    raw = str(lesson.get("start_time_raw") or "").strip()
    if raw:
        return raw
    time_str = str(lesson.get("time") or "").strip()
    return time_str.split("-", 1)[0].strip() if time_str else ""


def _count_group_semester_lessons(schedule: dict[str, Any], odd_weeks: int, even_weeks: int) -> int:
    """Считает число пар группы за семестр для общевузовского рейтинга нагрузки."""
    odd_cnt = 0
    even_cnt = 0
    for week_key in ("odd", "even"):
        week_dict = schedule.get(week_key)
        if not isinstance(week_dict, dict):
            continue
        for day_lessons in week_dict.values():
            if not isinstance(day_lessons, list):
                continue
            valid = sum(1 for item in day_lessons if isinstance(item, dict))
            if week_key == "odd":
                odd_cnt += valid
            else:
                even_cnt += valid
    return odd_cnt * odd_weeks + even_cnt * even_weeks


def _compute_workload_rank(
    group_total: int,
    all_schedules: dict[str, Any] | None,
    odd_weeks: int,
    even_weeks: int,
) -> tuple[int, int, str]:
    """Считает место группы по нагрузке среди всех непустых групп ВОЕНМЕХа."""
    if not all_schedules or group_total <= 0:
        return 0, 0, ""
    totals: list[int] = []
    for key, val in all_schedules.items():
        if key.startswith("__") or not isinstance(val, dict):
            continue
        cnt = _count_group_semester_lessons(val, odd_weeks, even_weeks)
        if cnt > 0:
            totals.append(cnt)
    if not totals:
        return 0, 0, ""
    rank = 1 + sum(1 for total in totals if total > group_total)
    total_groups = len(totals)
    pct = max(1, round(100 * rank / total_groups))
    if rank == 1:
        badge = f"#1 по нагрузке в ВОЕНМЕХе (из {total_groups})"
    elif pct <= 25:
        badge = f"Топ-{pct}% по нагрузке · #{rank}/{total_groups}"
    elif pct >= 70:
        badge = f"Легче {100 - pct}% групп · #{rank}/{total_groups}"
    else:
        badge = f"Золотая середина · #{rank}/{total_groups}"
    return rank, total_groups, badge


def _choose_persona(
    total_lessons: int,
    avg_per_week: float,
    lab_pct: int,
    lecture_pct: int,
    practice_pct: int,
    *,
    total_hours: int = 0,
    workload_rank: int = 0,
    workload_total_groups: int = 0,
    early_9_lessons: int = 0,
    late_lessons: int = 0,
    late_pct: int = 0,
    campus_hops: int = 0,
    campus_km: float = 0.0,
    saturday_lessons: int = 0,
    free_weekdays: list[str] | None = None,
    lab_lessons: int = 0,
) -> tuple[str, str, str]:
    """Подбирает архетип семестра (эмодзи, заголовок, подпись) по реальному профилю сетки."""
    if total_lessons == 0:
        return "🌙", "Свободный график", "Пар в сетке нет — фокус на дипломе или практике"
    is_hardcore = (workload_rank > 0 and workload_total_groups > 0 and workload_rank / workload_total_groups <= 0.12) or (
        avg_per_week >= 18
    )
    if is_hardcore:
        return "🔥", "Железный хардкор", f"Плотная сетка на {total_hours} ч — выжили и дошли до сессии"
    if late_pct >= 45:
        tagline = (
            f"0 первых пар и {late_pct}% пар вечером — будильник на 7:00 не нужен"
            if early_9_lessons == 0
            else f"{late_pct}% пар после 16:45 — город засыпает, вы на паре"
        )
        return "🦇", "Ночная смена", tagline
    if lab_pct >= 22:
        return "⚗️", "Магистр лаб", f"{lab_lessons} лаб за семестр — отчёты по ГОСТу уже снятся"
    if early_9_lessons >= 32 and early_9_lessons >= late_lessons:
        return "🌅", "Ранняя пташка", f"{early_9_lessons} подъёмов к 9:00 — кофеин стабильно выше нормы"
    if campus_hops >= 24:
        return (
            "🏃",
            "Спринтер кампуса",
            f"{campus_hops} {_plural_hops(campus_hops)} между ГК и УЛК за семестр",
        )
    if saturday_lessons >= 16:
        return "🗓", "Субботний самурай", f"{saturday_lessons} пар по субботам, пока остальные спали"
    if free_weekdays and early_9_lessons <= 8:
        days_str = ", ".join(free_weekdays)
        return "🌿", "Мастер баланса", f"Свободный день ({days_str}) и почти без 9:00 — мечта потока"
    if lecture_pct >= 45:
        return "🎧", "Хранитель конспектов", f"{lecture_pct}% расписания — лекции; тетради закончились в ноябре"
    if practice_pct >= 55:
        return "🛠", "Практик-инженер", f"{practice_pct}% пар — практики и задачи вместо сухой теории"
    return "🚀", "Инженер на орбите", f"Ровный ритм без перегибов — {avg_per_week} пар/нед и курс на сессию"


def _find_next_exam_label(exams: list[dict[str, Any]], today: date) -> str:
    """Форматирует ближайший экзамен или общую сводку сессии."""
    if not exams:
        return "Нет назначенных экзаменов"
    upcoming: list[tuple[date, dict[str, Any]]] = []
    for ex in exams:
        iso = str(ex.get("date_iso") or "").strip()
        try:
            d = date.fromisoformat(iso)
        except ValueError:
            continue
        if d >= today:
            upcoming.append((d, ex))
    if upcoming:
        upcoming.sort(key=lambda item: item[0])
        ex_date, ex_item = upcoming[0]
        delta = (ex_date - today).days
        subj = str(ex_item.get("subject") or "Экзамен")[:32]
        date_str = str(ex_item.get("date_label") or ex_date.strftime("%d.%m"))
        return f"{date_str} ({subj}, через {delta} дн.)"
    last_ex = exams[-1]
    return f"{last_ex.get('date_label') or last_ex.get('date_iso', '')} · {str(last_ex.get('subject') or 'Сессия')[:28]}"


def _process_day_lessons(
    day_name: str,
    day_lessons: list[Any],
    acc: dict[str, Any],
) -> None:
    """Обрабатывает один день одной недели, пополняя счётчики пары/корпуса/времени."""
    slots_seen: set[int] = set()
    buildings: list[tuple[int, str]] = []
    valid_count = 0

    for lesson in day_lessons:
        if not isinstance(lesson, dict):
            continue
        valid_count += 1
        acc["day_counts"][day_name] += 1

        start_time = _extract_start_time(lesson)
        slot_idx = _SLOT_ORDER.get(start_time, 0)
        if slot_idx:
            slots_seen.add(slot_idx)
        if start_time in ("09:00", "9:00"):
            acc["early_9_raw"] += 1
        if start_time >= "16:45" and start_time != "N/A":
            acc["late_raw"] += 1

        subj = str(lesson.get("subject") or "").strip()
        if subj:
            acc["subjects"][subj] += 1

        teacher_raw = str(lesson.get("teachers") or "").strip()
        if teacher_raw:
            for part in _TEACHER_SPLIT_RE.split(teacher_raw):
                clean_t = part.strip()
                if clean_t:
                    acc["teachers"][clean_t] += 1

        room = str(lesson.get("room") or "").strip("; ,")
        if room and "не указан" not in room.lower():
            acc["rooms"][room] += 1
            tag = _room_building_tag(room)
            if tag:
                buildings.append((slot_idx or 99, tag))

        ltype = str(lesson.get("type") or "").lower()
        if "лаб" in ltype:
            acc["lab_raw"] += 1
        elif "лек" in ltype:
            acc["lecture_raw"] += 1
        elif "пр" in ltype:
            acc["practice_raw"] += 1

    if valid_count == 0:
        return
    day_len = len(slots_seen) if slots_seen else valid_count
    if day_len > acc["max_day_lessons"]:
        acc["max_day_lessons"] = day_len
        acc["max_day_name"] = day_name
    if day_name == "Суббота":
        acc["sat_raw"] += day_len
    acc["week_lessons"] += valid_count

    buildings.sort()
    seq: list[str] = []
    for _, b_tag in buildings:
        if not seq or seq[-1] != b_tag:
            seq.append(b_tag)
    if len(seq) >= 2:
        acc["hops_raw"] += len(seq) - 1


def _build_weekday_bars(day_counts: Counter[str]) -> list[dict[str, Any]]:
    """Формирует данные для 6-столбцовой гистограммы ритма недели (Пн–Сб)."""
    raw_avgs = [(full, short, round(day_counts[full] / 2, 1)) for full, short in _DAYS_ORDER]
    max_avg = max((val for _, _, val in raw_avgs), default=0.0)
    bars: list[dict[str, Any]] = []
    for full, short, avg in raw_avgs:
        if avg > 0 and max_avg > 0:
            avg_label = str(int(avg)) if avg.is_integer() else f"{avg:.1f}"
            height_pct = max(14, round(avg / max_avg * 100))
            bars.append(
                {
                    "day": short,
                    "full_day": full,
                    "avg": avg,
                    "avg_label": avg_label,
                    "height_pct": height_pct,
                    "is_peak": avg == max_avg,
                    "is_free": False,
                }
            )
        else:
            bars.append(
                {
                    "day": short,
                    "full_day": full,
                    "avg": 0.0,
                    "avg_label": "",
                    "height_pct": 0,
                    "is_peak": False,
                    "is_free": True,
                }
            )
    return bars


def _build_telemetry_cards(
    *,
    early_9_lessons: int,
    late_lessons: int,
    late_pct: int,
    campus_hops: int,
    campus_km: float,
    max_day_lessons: int,
    max_day_name: str,
    free_weekdays: list[str],
    saturday_lessons: int,
    unique_teachers_count: int,
    unique_rooms_count: int,
) -> list[dict[str, str]]:
    """Собирает 4 выразительных показателя для строки телеметрии на постере."""
    cards: list[dict[str, str]] = [
        {
            "label": "К 9:00",
            "value": str(early_9_lessons),
            "sub": "ни одной 1-й пары!" if early_9_lessons == 0 else "ранних подъёмов",
            "accent": "1" if early_9_lessons == 0 or early_9_lessons >= 32 else "",
        },
        {
            "label": "После 16:45",
            "value": str(late_lessons),
            "sub": f"{late_pct}% всех пар" if late_lessons > 0 else "без вечерних",
            "accent": "1" if late_pct >= 40 else "",
        },
    ]
    if campus_hops > 0:
        cards.append(
            {
                "label": "ГК ↔ УЛК",
                "value": str(campus_hops),
                "sub": f"{_plural_hops(campus_hops)} за семестр",
                "accent": "1" if campus_hops >= 24 else "",
            }
        )
    else:
        max_short = _DAY_SHORT.get(max_day_name, "")
        cards.append(
            {
                "label": "Макс. за день",
                "value": str(max_day_lessons),
                "sub": f"{_plural_pairs(max_day_lessons)} ({max_short})" if max_short else _plural_pairs(max_day_lessons),
                "accent": "1" if max_day_lessons >= 5 else "",
            }
        )

    if free_weekdays:
        cards.append(
            {
                "label": "Выходной",
                "value": ", ".join(free_weekdays[:2]),
                "sub": "свободно в будни",
                "accent": "1",
            }
        )
    elif saturday_lessons > 0:
        cards.append(
            {
                "label": "По субботам",
                "value": str(saturday_lessons),
                "sub": f"{_plural_pairs(saturday_lessons)} за семестр",
                "accent": "1" if saturday_lessons >= 16 else "",
            }
        )
    else:
        cards.append(
            {
                "label": "Преподавателей",
                "value": str(unique_teachers_count),
                "sub": f"в {unique_rooms_count} ауд.",
                "accent": "",
            }
        )
    return cards


def _format_type_shares(lecture_raw: int, practice_raw: int, lab_raw: int) -> tuple[int, int, int]:
    """Вычисляет доли лекций, практик и лаб в процентах (сумма ≤ 100)."""
    typed = lecture_raw + practice_raw + lab_raw
    if typed == 0:
        return 0, 0, 0
    lec_pct = round(100 * lecture_raw / typed)
    prac_pct = round(100 * practice_raw / typed)
    lab_pct = max(0, 100 - lec_pct - prac_pct) if lab_raw > 0 else 0
    return lec_pct, prac_pct, lab_pct


def _build_hero_summary(
    *,
    total_lessons: int,
    total_hours: int,
    total_days_equiv: float,
    workload_rank: int,
    workload_total_groups: int,
    early_9_lessons: int,
    late_pct: int,
    campus_hops: int,
    persona_tagline: str,
) -> str:
    """Формирует одну редакционную фразу под заголовком постера без точек и повторов."""
    if total_lessons == 0:
        return "Пар в основной сетке нет — семестр прошёл в свободном режиме, на дипломе или практике."
    if workload_rank > 0 and workload_total_groups > 0 and round(100 * workload_rank / workload_total_groups) <= 25:
        return (
            f"{total_hours} ч в кампусе, почти {_fmt_ru_float(total_days_equiv)} суток непрерывных пар — "
            "один из самых плотных графиков потока."
        )
    if late_pct >= 45:
        if early_9_lessons == 0:
            return f"{total_hours} ч в кампусе, 0 первых пар и {late_pct}% занятий вечером — будильник на семь утра не нужен."
        return f"{total_hours} ч в кампусе и {late_pct}% пар после 16:45 — город засыпает, группа на паре."
    if campus_hops >= 24:
        if late_pct > 0:
            return f"{total_hours} ч в расписании и {late_pct}% пар после 16:45 — самый подвижный маршрут между корпусами."
        return f"{total_hours} ч в расписании — самый подвижный маршрут между корпусами."
    clean_tag = persona_tagline.strip().rstrip(".")
    if clean_tag:
        return f"{total_hours} ч в кампусе — {clean_tag[0].lower()}{clean_tag[1:]}."
    return f"{total_hours} ч в кампусе за семестр."


def _build_poster_pillars(
    *,
    total_lessons: int,
    total_hours: int,
    total_days_equiv: float,
    workload_rank: int,
    workload_total_groups: int,
    campus_hops: int,
    campus_km: float,
    early_9_lessons: int,
    top_room: str,
    main_building: str,
    free_weekdays: list[str],
    saturday_lessons: int,
    max_day_lessons: int,
) -> list[dict[str, Any]]:
    """Выбирает ровно 3 неповторяющиеся опорные метрики для редакционного блока постера."""
    top_pct = (
        max(1, round(100 * workload_rank / workload_total_groups)) if workload_rank > 0 and workload_total_groups > 0 else 0
    )
    if workload_rank > 0 and workload_total_groups > 0 and top_pct <= 25:
        kind = "rank"
        first: dict[str, Any] = {
            "label": "Нагрузка в вузе",
            "value": f"#{workload_rank}",
            "detail": f"топ-{top_pct}% из {workload_total_groups} групп",
            "accent": True,
        }
    elif campus_hops >= 12:
        kind = "hops"
        first = {
            "label": "Перебежек ГК–УЛК",
            "value": str(campus_hops),
            "detail": "переходов между корпусами",
            "accent": True,
        }
    elif early_9_lessons == 0 and total_lessons > 0:
        kind = "early"
        first = {
            "label": "Подъёмов к 9:00",
            "value": "0",
            "detail": "ни одной первой пары",
            "accent": True,
        }
    elif early_9_lessons >= 24:
        kind = "early"
        first = {
            "label": "Подъёмов к 9:00",
            "value": str(early_9_lessons),
            "detail": "ранних стартов за семестр",
            "accent": True,
        }
    else:
        kind = "hours"
        first = {
            "label": "Часов на парах",
            "value": f"{total_hours} ч",
            "detail": f"{_fmt_ru_float(total_days_equiv)} суток подряд",
            "accent": True,
        }

    room_detail = "УЛК, 1-я Красноармейская" if ("*" in top_room or "улк" in top_room.lower()) else main_building
    second: dict[str, Any] = {
        "label": "Главная аудитория",
        "value": top_room,
        "detail": room_detail,
        "accent": False,
    }

    if free_weekdays:
        full_day = _DAY_FULL.get(free_weekdays[0], free_weekdays[0])
        third: dict[str, Any] = {
            "label": "Свободный день",
            "value": full_day,
            "detail": "ни одной пары в сетке",
            "accent": False,
        }
    elif saturday_lessons >= 8:
        third = {
            "label": "По субботам",
            "value": str(saturday_lessons),
            "detail": f"{_plural_pairs(saturday_lessons)} за семестр",
            "accent": False,
        }
    elif kind != "early" and early_9_lessons == 0 and total_lessons > 0:
        third = {
            "label": "Подъёмов к 9:00",
            "value": "0",
            "detail": "ни одной первой пары",
            "accent": False,
        }
    elif kind != "hops" and campus_hops > 0:
        third = {
            "label": "Перебежек ГК–УЛК",
            "value": str(campus_hops),
            "detail": "переходов между корпусами",
            "accent": False,
        }
    elif kind != "rank" and workload_rank > 0:
        third = {
            "label": "Нагрузка в вузе",
            "value": f"#{workload_rank}",
            "detail": f"из {workload_total_groups} групп",
            "accent": False,
        }
    else:
        third = {
            "label": "Максимум за день",
            "value": str(max_day_lessons),
            "detail": f"{_plural_pairs(max_day_lessons)} подряд",
            "accent": False,
        }

    return [first, second, third]


def _build_poster_exam_line(exams: list[dict[str, Any]], passed_count: int, today: date) -> str:
    """Форматирует строку сессии для футера постера без разделителей-точек."""
    if not exams:
        return "Зимняя сессия без назначенных экзаменов"
    upcoming: list[tuple[date, dict[str, Any]]] = []
    for ex in exams:
        iso = str(ex.get("date_iso") or "").strip()
        try:
            d = date.fromisoformat(iso)
        except ValueError:
            continue
        if d >= today:
            upcoming.append((d, ex))
    if upcoming:
        upcoming.sort(key=lambda item: item[0])
        ex_date, ex_item = upcoming[0]
        subj = str(ex_item.get("subject") or "Экзамен")[:26].rstrip(" .")
        date_str = ex_date.strftime("%d.%m")
        if passed_count > 0:
            prefix = f"Сдано {min(passed_count, len(exams))} из {len(exams)}, далее "
        else:
            prefix = "Ближайший экзамен: "
        return f"{prefix}{date_str}, {subj}"
    last_ex = exams[-1]
    last_date = str(last_ex.get("date_label") or last_ex.get("date_iso") or "")
    return f"Сессия: {len(exams)} экз., последний {last_date}"


def _build_poster_social_line(
    group_users_count: int,
    group_rank: int,
    workload_rank: int,
    workload_total_groups: int,
    total_hours: int,
) -> str:
    """Форматирует короткую социальную или нагрузочную подпись в футере постера."""
    if group_users_count > 0:
        base = f"{group_users_count} {_plural_students(group_users_count)} в боте"
        return f"{base}, #{group_rank} в вузе" if group_rank > 0 else base
    if workload_rank > 0:
        return f"Место #{workload_rank} из {workload_total_groups} по нагрузке"
    return f"{total_hours} ч за семестр"


def _build_poster_dna_line(lecture_pct: int, practice_pct: int, lab_pct: int) -> str:
    """Форматирует строку состава пар для блока ритма недели без точек и эмодзи."""
    parts: list[str] = []
    if lecture_pct > 0:
        parts.append(f"лекции {lecture_pct}%")
    if practice_pct > 0:
        parts.append(f"практики {practice_pct}%")
    if lab_pct > 0:
        parts.append(f"лабы {lab_pct}%")
    if not parts:
        return ""
    text = ", ".join(parts)
    return text[0].upper() + text[1:]


def _resolve_semester_period(ref_day: date) -> tuple[str, str, str]:
    """Определяет сезон и год учебного семестра (январь относится к прошлой осени)."""
    info = get_semester_info(ref_day)
    year = str(info.semester_start.year)
    season = "Весна" if info.semester == "spring" else "Осень"
    return season, year, f"{season} {year}"


def compute_wrapped_stats(
    group: str,
    group_schedule: dict[str, Any],
    exam_entry: dict[str, Any] | None = None,
    *,
    all_schedules: dict[str, Any] | None = None,
    group_users_count: int = 0,
    group_rank: int = 0,
    passed_exams_count: int = 0,
    weeks_per_semester: int = 16,
    today: date | None = None,
) -> dict[str, Any]:
    """Собирает итоговую статистику семестра для карточки Voenmeh Wrapped."""
    clean_group = str(group or "").strip().upper()
    ref_day = today or datetime.now(MOSCOW_TZ).date()

    acc: dict[str, Any] = {
        "subjects": Counter(),
        "teachers": Counter(),
        "rooms": Counter(),
        "day_counts": Counter(),
        "early_9_raw": 0,
        "late_raw": 0,
        "sat_raw": 0,
        "hops_raw": 0,
        "lab_raw": 0,
        "lecture_raw": 0,
        "practice_raw": 0,
        "max_day_lessons": 0,
        "max_day_name": "",
        "week_lessons": 0,
    }
    weekly_totals: dict[str, int] = {"odd": 0, "even": 0}

    for week_key in ("odd", "even"):
        week_dict = group_schedule.get(week_key) if isinstance(group_schedule, dict) else None
        if not isinstance(week_dict, dict):
            continue
        acc["week_lessons"] = 0
        for day_name, day_lessons in week_dict.items():
            if not isinstance(day_lessons, list):
                continue
            _process_day_lessons(str(day_name), day_lessons, acc)
        weekly_totals[week_key] = acc["week_lessons"]

    odd_weeks = (weeks_per_semester + 1) // 2
    even_weeks = weeks_per_semester // 2
    scale = weeks_per_semester / 2
    total_lessons = weekly_totals["odd"] * odd_weeks + weekly_totals["even"] * even_weeks
    total_hours = round(total_lessons * 1.5)
    total_days_equiv = round(total_hours / 24, 1)
    avg_per_week = round((weekly_totals["odd"] + weekly_totals["even"]) / 2, 1)

    early_9_lessons = round(acc["early_9_raw"] * scale)
    late_lessons = round(acc["late_raw"] * scale)
    late_pct = round(100 * late_lessons / total_lessons) if total_lessons > 0 else 0
    saturday_lessons = round(acc["sat_raw"] * scale)
    campus_hops = round(acc["hops_raw"] * scale)
    campus_km = round(campus_hops * 0.18, 1)

    lab_lessons = round(acc["lab_raw"] * scale)
    lecture_lessons = round(acc["lecture_raw"] * scale)
    practice_lessons = round(acc["practice_raw"] * scale)
    lecture_pct, practice_pct, lab_pct = _format_type_shares(acc["lecture_raw"], acc["practice_raw"], acc["lab_raw"])

    top_subject, top_subj_raw = acc["subjects"].most_common(1)[0] if acc["subjects"] else ("Нет данных", 0)
    top_subject_count = round(top_subj_raw * scale)
    top_subject_word = _plural_pairs(top_subject_count)
    top_subject_hours = round(top_subject_count * 1.5)

    top_teacher, top_teacher_raw = acc["teachers"].most_common(1)[0] if acc["teachers"] else ("Кафедра ВОЕНМЕХа", 0)
    top_teacher_count = round(top_teacher_raw * scale)
    top_teacher_word = _plural_pairs(top_teacher_count)

    top_room, top_room_raw = acc["rooms"].most_common(1)[0] if acc["rooms"] else ("Не указана", 0)
    top_room_count = round(top_room_raw * scale)

    busiest_day, busiest_raw = acc["day_counts"].most_common(1)[0] if acc["day_counts"] else ("Понедельник", 0)
    busiest_day_count = round(busiest_raw / 2, 1)
    free_weekdays = [short for full, short in _DAYS_ORDER if full != "Суббота" and acc["day_counts"][full] == 0]

    workload_rank, workload_total_groups, workload_badge = _compute_workload_rank(
        total_lessons, all_schedules, odd_weeks, even_weeks
    )

    exams_list = exam_entry.get("exams") if isinstance(exam_entry, dict) else []
    if not isinstance(exams_list, list):
        exams_list = []

    persona_emoji, persona_title, persona_tagline = _choose_persona(
        total_lessons,
        avg_per_week,
        lab_pct,
        lecture_pct,
        practice_pct,
        total_hours=total_hours,
        workload_rank=workload_rank,
        workload_total_groups=workload_total_groups,
        early_9_lessons=early_9_lessons,
        late_lessons=late_lessons,
        late_pct=late_pct,
        campus_hops=campus_hops,
        campus_km=campus_km,
        saturday_lessons=saturday_lessons,
        free_weekdays=free_weekdays,
        lab_lessons=lab_lessons,
    )

    weekday_bars = _build_weekday_bars(acc["day_counts"])
    telemetry_cards = _build_telemetry_cards(
        early_9_lessons=early_9_lessons,
        late_lessons=late_lessons,
        late_pct=late_pct,
        campus_hops=campus_hops,
        campus_km=campus_km,
        max_day_lessons=acc["max_day_lessons"],
        max_day_name=acc["max_day_name"],
        free_weekdays=free_weekdays,
        saturday_lessons=saturday_lessons,
        unique_teachers_count=len(acc["teachers"]),
        unique_rooms_count=len(acc["rooms"]),
    )

    main_building = _infer_building(top_room)
    season_label, year_label, period_label = _resolve_semester_period(ref_day)
    exams_passed = max(0, min(int(passed_exams_count), len(exams_list)))

    hero_summary = _build_hero_summary(
        total_lessons=total_lessons,
        total_hours=total_hours,
        total_days_equiv=total_days_equiv,
        workload_rank=workload_rank,
        workload_total_groups=workload_total_groups,
        early_9_lessons=early_9_lessons,
        late_pct=late_pct,
        campus_hops=campus_hops,
        persona_tagline=persona_tagline,
    )
    poster_pillars = _build_poster_pillars(
        total_lessons=total_lessons,
        total_hours=total_hours,
        total_days_equiv=total_days_equiv,
        workload_rank=workload_rank,
        workload_total_groups=workload_total_groups,
        campus_hops=campus_hops,
        campus_km=campus_km,
        early_9_lessons=early_9_lessons,
        top_room=top_room,
        main_building=main_building,
        free_weekdays=free_weekdays,
        saturday_lessons=saturday_lessons,
        max_day_lessons=acc["max_day_lessons"],
    )
    poster_exam_line = _build_poster_exam_line(exams_list, exams_passed, ref_day)
    poster_social_line = _build_poster_social_line(
        int(group_users_count),
        int(group_rank),
        workload_rank,
        workload_total_groups,
        total_hours,
    )

    return {
        "group": clean_group,
        "season_label": season_label,
        "year_label": year_label,
        "period_label": period_label,
        "total_lessons": total_lessons,
        "total_lessons_word": _plural_pairs(total_lessons),
        "total_hours": total_hours,
        "total_days_equiv": total_days_equiv,
        "avg_per_week": avg_per_week,
        "avg_per_week_ru": f"{_fmt_ru_float(avg_per_week)} пар/нед",
        "workload_rank": workload_rank,
        "workload_total_groups": workload_total_groups,
        "workload_badge": workload_badge,
        "top_subject": top_subject,
        "top_subject_count": top_subject_count,
        "top_subject_word": top_subject_word,
        "top_subject_hours": top_subject_hours,
        "top_teacher": top_teacher,
        "top_teacher_count": top_teacher_count,
        "top_teacher_word": top_teacher_word,
        "top_room": top_room,
        "top_room_count": top_room_count,
        "main_building": main_building,
        "busiest_day": busiest_day,
        "busiest_day_count": busiest_day_count,
        "max_day_lessons": acc["max_day_lessons"],
        "max_day_name": acc["max_day_name"] or busiest_day,
        "free_weekdays": free_weekdays,
        "early_9_lessons": early_9_lessons,
        "late_lessons": late_lessons,
        "late_pct": late_pct,
        "saturday_lessons": saturday_lessons,
        "campus_hops": campus_hops,
        "campus_km": campus_km,
        "unique_subjects_count": len(acc["subjects"]),
        "unique_teachers_count": len(acc["teachers"]),
        "unique_rooms_count": len(acc["rooms"]),
        "lecture_lessons": lecture_lessons,
        "practice_lessons": practice_lessons,
        "lab_lessons": lab_lessons,
        "lecture_pct": lecture_pct,
        "practice_pct": practice_pct,
        "lab_pct": lab_pct,
        "weekday_bars": weekday_bars,
        "telemetry_cards": telemetry_cards,
        "hero_summary": hero_summary,
        "poster_pillars": poster_pillars,
        "poster_exam_line": poster_exam_line,
        "poster_social_line": poster_social_line,
        "poster_dna_line": _build_poster_dna_line(lecture_pct, practice_pct, lab_pct),
        "exams_total": len(exams_list),
        "exams_passed": exams_passed,
        "next_exam_label": _find_next_exam_label(exams_list, ref_day),
        "group_users_count": int(group_users_count),
        "group_rank": int(group_rank),
        "persona_emoji": persona_emoji,
        "persona_title": persona_title,
        "persona_tagline": persona_tagline,
    }


def compute_wrapped_hash(stats: dict[str, Any]) -> str:
    """Вычисляет короткий хэш статистики Wrapped для Redis-кэша картинок."""
    canonical = json.dumps(stats, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def format_wrapped_caption(
    stats: dict[str, Any],
    lang: str = "ru",
    *,
    days_in_bot: int = 0,
    theme_name: str = "",
    theme_share_pct: float = 0.0,
) -> str:
    """Форматирует подпись под карточкой Voenmeh Wrapped (укладывается в 1024 символа)."""
    group = html.escape(str(stats.get("group") or ""))
    year = html.escape(str(stats.get("year_label") or "2026"))
    emoji = html.escape(str(stats.get("persona_emoji") or "🚀"))
    persona = html.escape(str(stats.get("persona_title") or ""))
    tagline = html.escape(str(stats.get("persona_tagline") or ""))
    subj = html.escape(str(stats.get("top_subject") or ""))
    teacher = html.escape(str(stats.get("top_teacher") or ""))
    badge = html.escape(str(stats.get("workload_badge") or ""))

    badge_line = f"\n📊 {badge}" if badge else ""
    tagline_line = f"\n<i>{tagline}</i>" if tagline else ""

    early_9 = int(stats.get("early_9_lessons") or 0)
    late_cnt = int(stats.get("late_lessons") or 0)
    hops = int(stats.get("campus_hops") or 0)
    rhythm_parts = [f"к 9:00 — <b>{early_9}</b>", f"после 16:45 — <b>{late_cnt}</b>"]
    if hops > 0:
        rhythm_parts.append(f"ГК↔УЛК — <b>{hops}</b>")
    rhythm_line = f"\n⏱ {' · '.join(rhythm_parts)}"

    subj_cnt = int(stats.get("top_subject_count") or 0)
    subj_suffix = f" ({subj_cnt} {_plural_pairs(subj_cnt)})" if subj_cnt > 0 else ""
    teach_cnt = int(stats.get("top_teacher_count") or 0)
    teach_suffix = f" ({teach_cnt} {_plural_pairs(teach_cnt)})" if teach_cnt > 0 else ""

    personal_parts: list[str] = []
    if days_in_bot > 0:
        personal_parts.append(f"Ты в боте уже <b>{days_in_bot} дн.</b>")
    if theme_share_pct > 0 and theme_name:
        safe_theme = html.escape(theme_name)
        pct_str = f"{theme_share_pct:.1f}".rstrip("0").rstrip(".")
        theme_prefix = "тема" if personal_parts else "Тема"
        personal_parts.append(f"{theme_prefix} «{safe_theme}» — только у <b>{pct_str}%</b>")
    personal_line = f"\n💎 {' · '.join(personal_parts)}" if personal_parts else ""

    social = ""
    if int(stats.get("group_users_count") or 0) > 0:
        rank = int(stats.get("group_rank") or 0)
        rank_part = f" (#{rank} в ВОЕНМЕХе)" if rank > 0 else ""
        social = f"\n👥 В группе <b>{group}</b> уже <b>{stats['group_users_count']}</b> чел. в боте{rank_part}"

    exams_line = ""
    exams_total = int(stats.get("exams_total") or 0)
    if exams_total > 0:
        exams_passed = int(stats.get("exams_passed") or 0)
        next_label = html.escape(str(stats.get("next_exam_label") or ""))
        progress = f"{exams_passed}/{exams_total}" if exams_passed > 0 else f"{exams_total} экз."
        exams_line = f"\n🎓 Сессия: <b>{progress}</b> · {next_label}"

    return (
        f"✨ <b>Voenmeh Wrapped {year} · {group}</b>\n"
        f"{emoji} Архетип семестра: <b>{persona}</b>{tagline_line}\n\n"
        f"📚 <b>{stats.get('total_lessons', 0)}</b> {_plural_pairs(int(stats.get('total_lessons') or 0))} "
        f"(~<b>{stats.get('total_hours', 0)}</b> ч)"
        f"{badge_line}{rhythm_line}\n"
        f"🏆 {subj}{subj_suffix}\n"
        f"👨‍🏫 {teacher}{teach_suffix}"
        f"{exams_line}{social}{personal_line}\n\n"
        "<i>Перешли итоги в чат группы 👇</i>"
    )[:1024]
