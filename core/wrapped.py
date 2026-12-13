"""Расчёт статистики и генерация текста «Voenmeh Wrapped 2026» для студенческой группы."""

from __future__ import annotations

import hashlib
import html
import json
from collections import Counter
from datetime import date, datetime
from typing import Any

from core.config import MOSCOW_TZ


def _infer_building(room: str) -> str:
    """Определяет главный корпус по самой частой аудитории."""
    low = room.lower()
    if not room:
        return "Кампус ВОЕНМЕХа"
    if "улк" in low:
        return "УЛК (1-я Красноармейская, 13)"
    if "*" in room or "глав" in low or "гк" in low or "спорт" in low:
        return "Главный корпус"
    return "Кампус ВОЕНМЕХа"


def _choose_persona(
    total_lessons: int, avg_per_week: float, lab_count: int, lecture_count: int, week_total: int
) -> tuple[str, str]:
    """Подбирает архетип семестра по нагрузке и формату пар."""
    if total_lessons == 0:
        return "🌙", "Свободный график"
    if week_total > 0 and lab_count * 3 >= week_total:
        return "⚗️", "Магистр лаб"
    if avg_per_week >= 18:
        return "🔥", "Железный воин"
    if week_total > 0 and lecture_count * 2 >= week_total:
        return "🎧", "Хранитель конспектов"
    return "🚀", "Инженер на орбите"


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


def compute_wrapped_stats(
    group: str,
    group_schedule: dict[str, Any],
    exam_entry: dict[str, Any] | None = None,
    *,
    group_users_count: int = 0,
    group_rank: int = 0,
    passed_exams_count: int = 0,
    weeks_per_semester: int = 16,
    today: date | None = None,
) -> dict[str, Any]:
    """Собирает итоговую статистику семестра для карточки Voenmeh Wrapped."""
    clean_group = str(group or "").strip().upper()
    ref_day = today or datetime.now(MOSCOW_TZ).date()

    subjects: Counter[str] = Counter()
    teachers: Counter[str] = Counter()
    rooms: Counter[str] = Counter()
    days_counter: Counter[str] = Counter()

    odd_weekly = 0
    even_weekly = 0
    lab_count = 0
    lecture_count = 0

    for week_key in ("odd", "even"):
        week_dict = group_schedule.get(week_key) if isinstance(group_schedule, dict) else None
        if not isinstance(week_dict, dict):
            continue
        for day_name, day_lessons in week_dict.items():
            if not isinstance(day_lessons, list):
                continue
            for lesson in day_lessons:
                if not isinstance(lesson, dict):
                    continue
                if week_key == "odd":
                    odd_weekly += 1
                else:
                    even_weekly += 1
                days_counter[str(day_name)] += 1

                subj = str(lesson.get("subject") or "").strip()
                if subj:
                    subjects[subj] += 1

                teacher = str(lesson.get("teachers") or "").strip()
                if teacher:
                    teachers[teacher] += 1

                room = str(lesson.get("room") or "").strip("; ")
                if room and "не указан" not in room.lower():
                    rooms[room] += 1

                ltype = str(lesson.get("type") or "").lower()
                if "лаб" in ltype:
                    lab_count += 1
                elif "лек" in ltype:
                    lecture_count += 1

    odd_weeks = (weeks_per_semester + 1) // 2
    even_weeks = weeks_per_semester // 2
    total_lessons = odd_weekly * odd_weeks + even_weekly * even_weeks
    total_hours = round(total_lessons * 1.5)
    week_total = odd_weekly + even_weekly
    avg_per_week = round(week_total / 2, 1)

    top_subject, top_subj_raw = subjects.most_common(1)[0] if subjects else ("Нет данных", 0)
    top_subject_count = round(top_subj_raw * (weeks_per_semester / 2))
    top_teacher = teachers.most_common(1)[0][0] if teachers else "Кафедра ВОЕНМЕХа"
    top_room = rooms.most_common(1)[0][0] if rooms else "Не указана"
    busiest_day, busiest_raw = days_counter.most_common(1)[0] if days_counter else ("Понедельник", 0)
    busiest_day_count = round(busiest_raw / 2, 1)

    exams_list = exam_entry.get("exams") if isinstance(exam_entry, dict) else []
    if not isinstance(exams_list, list):
        exams_list = []

    persona_emoji, persona_title = _choose_persona(total_lessons, avg_per_week, lab_count, lecture_count, week_total)

    return {
        "group": clean_group,
        "year_label": str(ref_day.year),
        "total_lessons": total_lessons,
        "total_hours": total_hours,
        "avg_per_week": avg_per_week,
        "top_subject": top_subject,
        "top_subject_count": top_subject_count,
        "top_teacher": top_teacher,
        "top_room": top_room,
        "main_building": _infer_building(top_room),
        "busiest_day": busiest_day,
        "busiest_day_count": busiest_day_count,
        "exams_total": len(exams_list),
        "exams_passed": min(int(passed_exams_count), len(exams_list)),
        "next_exam_label": _find_next_exam_label(exams_list, ref_day),
        "group_users_count": int(group_users_count),
        "group_rank": int(group_rank),
        "persona_emoji": persona_emoji,
        "persona_title": persona_title,
    }


def compute_wrapped_hash(stats: dict[str, Any]) -> str:
    """Вычисляет короткий хэш статистики Wrapped для Redis-кэша картинок."""
    canonical = json.dumps(stats, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def format_wrapped_caption(stats: dict[str, Any], lang: str = "ru") -> str:
    """Форматирует подпись под карточкой Voenmeh Wrapped (укладывается в 1024 символа)."""
    group = html.escape(str(stats.get("group") or ""))
    year = html.escape(str(stats.get("year_label") or "2026"))
    emoji = html.escape(str(stats.get("persona_emoji") or "🚀"))
    persona = html.escape(str(stats.get("persona_title") or ""))
    subj = html.escape(str(stats.get("top_subject") or ""))
    teacher = html.escape(str(stats.get("top_teacher") or ""))
    room = html.escape(str(stats.get("top_room") or ""))

    social = ""
    if int(stats.get("group_users_count") or 0) > 0:
        rank = int(stats.get("group_rank") or 0)
        rank_part = f" (#{rank} в ВОЕНМЕХе)" if rank > 0 else ""
        social = f"\n👥 В группе <b>{group}</b> уже <b>{stats['group_users_count']}</b> чел. в боте{rank_part}"

    exams_line = ""
    if int(stats.get("exams_total") or 0) > 0:
        next_label = html.escape(str(stats.get("next_exam_label") or ""))
        exams_line = f"\n🎓 Сессия: <b>{stats.get('exams_passed', 0)}/{stats['exams_total']}</b> · {next_label}"

    return (
        f"✨ <b>Voenmeh Wrapped {year} · {group}</b>\n"
        f"{emoji} Архетип семестра: <b>{persona}</b>\n\n"
        f"📚 Всего пар за семестр: <b>{stats.get('total_lessons', 0)}</b> (~<b>{stats.get('total_hours', 0)}</b> ч)\n"
        f"🏆 Главный предмет: <b>{subj}</b>\n"
        f"👨‍🏫 Топ-препод: <b>{teacher}</b>\n"
        f"📍 Любимая ауд.: <b>{room}</b>"
        f"{exams_line}"
        f"{social}\n\n"
        "<i>Перешли итоги в чат группы 👇</i>"
    )[:1024]
