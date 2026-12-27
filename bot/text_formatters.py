import html
import logging
import random
import re
from datetime import date, datetime, time
from typing import Any, Dict, cast

from core.config import MOSCOW_TZ
from core.i18n import i18n
from core.semester_calendar import get_semester_info
from core.semester_settings import SemesterSettingsManager
from core.transliteration import transliterate


def esc(value: Any) -> str:
    """HTML-escape a value for safe interpolation into Telegram HTML messages."""
    return html.escape(str(value if value is not None else ""), quote=False)


async def calculate_semester_week_number(target_date: date, session_factory: Any) -> int:
    """
    Рассчитывает номер недели с начала текущего семестра на основе настроек из БД.

    Использует core.semester_calendar как единственный источник истины,
    чтобы текст и картинки не расходились.

    Args:
        target_date: Дата для расчета
        session_factory: Фабрика сессий для работы с БД

    Returns:
        int: Номер недели (1..N), 0 если дата вне активных семестров
    """
    try:
        settings_manager = SemesterSettingsManager(session_factory)
        semester_settings = await settings_manager.get_semester_settings()
        fall_start, spring_start = semester_settings if semester_settings else (None, None)
        info = get_semester_info(target_date, fall_start, spring_start)
        return info.week_number
    except Exception as e:
        logging.error(f"Ошибка при расчете номера недели семестра: {e}")
        return get_semester_info(target_date).week_number


# --- ОБЩИЕ ФОРМАТТЕРЫ ---


def _format_lesson_time_label(lesson: dict[str, Any], lang: str) -> str:
    if lesson.get("is_exam") and not lesson.get("start_time_raw"):
        shift_low = str(lesson.get("shift") or "").strip().lower()
        if lang == "en":
            if shift_low == "утро":
                return "Morning shift"
            if shift_low == "вечер":
                return "Evening shift"
            return cast(str, transliterate(str(lesson.get("time") or "Exam"), "en"))
        if lang == "zh":
            if shift_low == "утро":
                return "上午场"
            if shift_low == "вечер":
                return "下午场"
            return cast(str, transliterate(str(lesson.get("time") or "考试"), "zh"))
    return str(lesson.get("time", i18n.get("fmt_time_unknown", lang)))


def _exam_shift_time_note(lessons: list[dict[str, Any]], lang: str) -> str:
    if not any(lesson.get("is_exam") and not lesson.get("start_time_raw") for lesson in lessons):
        return ""
    note = {
        "en": "⏰ <i>Confirm exact start time with your teacher or department (official schedule lists only the shift).</i>",
        "zh": "⏰ <i>具体开考时间请向任课教师或教研室确认（官方课表仅标注场次）。</i>",
    }.get(
        lang,
        "⏰ <i>Точное время начала уточняйте у преподавателя или на кафедре (в расписании вуза указана только смена).</i>",
    )
    return f"\n\n{note}"


def format_schedule_text(day_info: dict, week_number: int | None = None, lang: str = "ru") -> str:
    """Форматирует расписание на день для группы."""
    if not day_info or "error" in day_info:
        error_msg = (day_info or {}).get("error", i18n.get("fmt_error_unknown", lang))
        return cast(str, i18n.get("fmt_error", lang).format(error=esc(error_msg)))

    date_obj = day_info.get("date")
    if not date_obj:
        return cast(str, i18n.get("fmt_date_missing", lang))

    date_str = date_obj.strftime("%d.%m.%Y")
    day_idx = date_obj.weekday()
    day_name = i18n.get(f"day_{day_idx}", lang)

    raw_week_name = day_info.get("week_name", "")
    week_type = _week_type_suffix(raw_week_name, lang)
    week_info = _week_number_suffix(week_number if week_number is not None else day_info.get("week_number"), lang)

    group_name = day_info.get("group")
    group_line = f"🎓 <b>{esc(group_name)}</b>\n" if group_name else ""

    header = f"🗓 <b>{date_str} · {day_name}</b>{week_type}{week_info}\n{group_line}"

    lessons = day_info.get("lessons")
    if not lessons:
        return cast(str, header + "\n" + i18n.get("fmt_no_lessons", lang))

    lesson_parts = []
    for lesson in lessons:
        time_str = esc(_format_lesson_time_label(lesson, lang))
        subject_str = esc(transliterate(lesson.get("subject", i18n.get("fmt_subject_unknown", lang)), lang))
        type_str = _lesson_type_suffix(lesson, lang)

        lesson_header = f"<b>{time_str}</b>\n{subject_str}{type_str}"

        details_parts = []
        teachers = lesson.get("teachers")
        if teachers:
            details_parts.append(f"🧑‍🏫 {esc(transliterate(teachers, lang))}")

        room = lesson.get("room")
        if room:
            room_lower = room.lower()
            # Skip "room not specified" messages - don't show anything
            if "кабинет" in room_lower and "не указан" in room_lower:
                details_parts.append(f"📍 {i18n.get('room_not_specified', lang)}")
            else:
                details_parts.append(f"📍 {esc(transliterate(room, lang))}")

        details_str = "\n" + " ".join(details_parts) if details_parts else ""
        lesson_parts.append(f"{lesson_header}{details_str}")

    return header + "\n\n".join(lesson_parts) + _exam_shift_time_note(lessons, lang)


def _week_type_suffix(week_name: str, lang: str = "ru") -> str:
    if not week_name:
        return ""
    key = "week_odd" if "Неч" in week_name else "week_even"
    return f" <i>({esc(i18n.get(key, lang))})</i>"


def _week_number_suffix(week_number: Any, lang: str = "ru") -> str:
    if week_number and 0 < week_number <= 32:
        return cast(str, " " + i18n.get("fmt_week", lang).format(number=week_number))
    return ""


def _lesson_type_suffix(lesson: dict, lang: str = "ru") -> str:
    type_raw = lesson.get("type") or ""
    if not type_raw:
        return ""
    return f" ({esc(transliterate(type_raw, lang))})"


def _parse_lesson_time_range(lesson: dict[str, Any]) -> tuple[time, time, str, str] | None:
    """Извлекает (start_time, end_time, start_raw, end_raw) из пары."""
    s_raw = str(lesson.get("start_time_raw") or "").strip()
    e_raw = str(lesson.get("end_time_raw") or "").strip()
    if (not s_raw or not e_raw) and lesson.get("time"):
        parts = [p.strip() for p in str(lesson["time"]).replace("–", "-").replace("—", "-").split("-")]
        if len(parts) >= 2:
            s_raw, e_raw = parts[0], parts[1]
    try:
        return datetime.strptime(s_raw, "%H:%M").time(), datetime.strptime(e_raw, "%H:%M").time(), s_raw, e_raw
    except ValueError:
        return None


def _clean_room_label(room: Any, lang: str) -> str:
    raw = str(room or "").strip()
    if not raw or ("кабинет" in raw.lower() and "не указан" in raw.lower()):
        return ""
    return esc(transliterate(raw, lang))


def format_teacher_now_banner(
    lessons: list[dict[str, Any]] | None,
    target_date: date,
    lang: str = "ru",
    now: datetime | None = None,
) -> str:
    """Возвращает строку статуса преподавателя прямо сейчас (в аудитории / следующая пара)."""
    if not lessons:
        return ""
    now_dt = now or datetime.now(MOSCOW_TZ)
    if target_date != now_dt.date():
        return ""
    now_t = now_dt.time()
    parsed_items: list[tuple[time, time, str, str, str]] = []
    for lesson in lessons:
        rng = _parse_lesson_time_range(lesson)
        if rng is not None:
            st, et, s_raw, e_raw = rng
            parsed_items.append((st, et, s_raw, e_raw, _clean_room_label(lesson.get("room"), lang)))

    for st, et, _s_raw, e_raw, room in parsed_items:
        if st <= now_t < et:
            if room:
                return str(i18n.get("teacher_now_in_class", lang=lang, room=room, end=e_raw))
            return str(i18n.get("teacher_now_in_class_no_room", lang=lang, end=e_raw))

    upcoming = sorted((it for it in parsed_items if now_t < it[0]), key=lambda x: x[0])
    if upcoming:
        _, _, s_raw, _, room = upcoming[0]
        if room:
            return str(i18n.get("teacher_next_class_today", lang=lang, start=s_raw, room=room))
        return str(i18n.get("teacher_next_class_today_no_room", lang=lang, start=s_raw))
    return ""


def format_teacher_schedule_text(schedule_info: dict, lang: str = "ru") -> str:
    """Форматирует расписание на день для преподавателя."""
    if not schedule_info or schedule_info.get("error"):
        error_msg = (schedule_info or {}).get("error", i18n.get("fmt_error_unknown", lang))
        return cast(str, i18n.get("fmt_error", lang).format(error=esc(error_msg)))

    teacher_name = esc(transliterate(schedule_info.get("teacher", i18n.get("fmt_teacher_label", lang)), lang))
    date_obj = schedule_info["date"]
    date_str = date_obj.strftime("%d.%m.%Y")
    day_idx = date_obj.weekday()
    day_name = i18n.get(f"day_{day_idx}", lang)

    header_template = i18n.get("fmt_teacher_header", lang).format(name=teacher_name)
    week_suffix = _week_type_suffix(schedule_info.get("week_name", ""), lang)
    week_number_suffix = _week_number_suffix(schedule_info.get("week_number"), lang)
    lessons = schedule_info.get("lessons")
    now_banner = format_teacher_now_banner(lessons, date_obj, lang=lang) if lessons else ""
    banner_block = f"{now_banner}\n" if now_banner else ""
    header = f"{header_template}\n🗓 <b>{date_str} · {day_name}</b>{week_suffix}{week_number_suffix}\n{banner_block}"

    lessons = schedule_info.get("lessons")
    if not lessons:
        return cast(str, header + "\n" + i18n.get("fmt_no_lessons", lang))

    lesson_parts = []
    for lesson in lessons:
        time_str = esc(_format_lesson_time_label(lesson, lang))
        subject_str = esc(transliterate(lesson.get("subject", i18n.get("fmt_subject_unknown", lang)), lang))
        type_str = _lesson_type_suffix(lesson, lang)
        groups_list = lesson.get("groups", []) or []
        if groups_list:
            # Удаляем дубликаты групп, сохраняя порядок
            seen_groups = set()
            dedup_groups = []
            for group in groups_list:
                if group not in seen_groups:
                    seen_groups.add(group)
                    dedup_groups.append(esc(transliterate(group, lang)))
            group_str = f" ({', '.join(dedup_groups)})"
        else:
            group_str = ""

        lesson_header = f"<b>{time_str}</b>\n{subject_str}{type_str}{group_str}"

        details_parts = []
        room = lesson.get("room")
        if room:
            room_lower = room.lower()
            # Skip "room not specified" messages - don't show anything
            if "кабинет" in room_lower and "не указан" in room_lower:
                details_parts.append(f"📍 {i18n.get('room_not_specified', lang)}")
            else:
                details_parts.append(f"📍 {esc(transliterate(room, lang))}")

        details_str = "\n" + " ".join(details_parts) if details_parts else ""
        lesson_parts.append(f"{lesson_header}{details_str}")

    return header + "\n\n".join(lesson_parts) + _exam_shift_time_note(lessons, lang)


def format_classroom_schedule_text(schedule_info: dict, lang: str = "ru") -> str:
    """Форматирует расписание на день для аудитории."""
    if not schedule_info or schedule_info.get("error"):
        error_msg = (schedule_info or {}).get("error", i18n.get("fmt_error_unknown", lang))
        return cast(str, i18n.get("fmt_error", lang).format(error=esc(error_msg)))

    classroom_number = esc(transliterate(schedule_info.get("classroom", i18n.get("fmt_classroom_label", lang)), lang))
    date_obj = schedule_info["date"]
    date_str = date_obj.strftime("%d.%m.%Y")
    day_idx = date_obj.weekday()
    day_name = i18n.get(f"day_{day_idx}", lang)

    header_template = i18n.get("fmt_classroom_header", lang).format(number=classroom_number)
    week_suffix = _week_type_suffix(schedule_info.get("week_name", ""), lang)
    week_number_suffix = _week_number_suffix(schedule_info.get("week_number"), lang)
    header = f"{header_template}\n🗓 <b>{date_str} · {day_name}</b>{week_suffix}{week_number_suffix}\n"

    lessons = schedule_info.get("lessons")
    if not lessons:
        return cast(str, header + "\n" + i18n.get("fmt_classroom_free", lang))

    lesson_parts = []
    for lesson in lessons:
        time_str = esc(_format_lesson_time_label(lesson, lang))
        subject_str = esc(transliterate(lesson.get("subject", i18n.get("fmt_subject_unknown", lang)), lang))
        type_str = _lesson_type_suffix(lesson, lang)
        groups_list = lesson.get("groups", []) or []
        if groups_list:
            # Удаляем дубликаты групп, сохраняя порядок
            seen_groups = set()
            dedup_groups = []
            for group in groups_list:
                if group not in seen_groups:
                    normalized_group = esc(transliterate(group, lang))
                    seen_groups.add(group)
                    dedup_groups.append(normalized_group)
            group_str = f" ({', '.join(dedup_groups)})"
        else:
            group_str = ""

        lesson_header = f"<b>{time_str}</b>\n{subject_str}{type_str}{group_str}"

        details_parts = []
        teachers = lesson.get("teachers")
        if teachers:
            details_parts.append(f"🧑‍🏫 {esc(transliterate(teachers, lang))}")

        details_str = "\n" + " ".join(details_parts) if details_parts else ""
        lesson_parts.append(f"{lesson_header}{details_str}")

    return header + "\n\n".join(lesson_parts) + _exam_shift_time_note(lessons, lang)


def format_full_week_text(week_schedule: dict, week_name: str, lang: str = "ru") -> str:
    """Форматирует текст расписания на всю неделю с корректной сортировкой пар."""
    days_order = ["ПОНЕДЕЛЬНИК", "ВТОРНИК", "СРЕДА", "ЧЕТВЕРГ", "ПЯТНИЦА", "СУББОТА"]
    week_header = i18n.get("fmt_week_header", lang).format(week_name=esc(week_name.capitalize()))
    text_parts = [week_header]

    sorted_days = sorted(
        week_schedule.keys(),
        key=lambda day: (days_order.index(day.upper()) if day.upper() in days_order else 99),
    )

    from core.transliteration import get_day_name

    for day_name in sorted_days:
        lessons = week_schedule.get(day_name)

        if lessons:
            localized_day_name = esc(get_day_name(day_name.title(), lang).upper())
            text_parts.append(f"\n--- <b>{localized_day_name}</b> ---")

            try:
                sorted_lessons = sorted(
                    lessons,
                    key=lambda lesson: datetime.strptime(lesson.get("time", "23:59").split("-")[0].strip(), "%H:%M").time(),
                )
            except (ValueError, IndexError):
                sorted_lessons = lessons

            for lesson in sorted_lessons:
                time_str = esc(lesson.get("time", i18n.get("fmt_time_unknown", lang)))
                subject_str = esc(transliterate(lesson.get("subject", i18n.get("fmt_subject_unknown", lang)), lang))
                type_raw = lesson.get("type", "")
                type_str = f"({esc(transliterate(type_raw, lang))})" if type_raw else ""

                text_parts.append(f"{time_str} - <b>{subject_str}</b> {type_str}")

                details_parts = []
                teachers = lesson.get("teachers")
                if teachers:
                    details_parts.append(f"🧑‍🏫 {esc(transliterate(teachers, lang))}")

                room = lesson.get("room")
                if room:
                    room_lower = room.lower()
                    if "кабинет" in room_lower and "не указан" in room_lower:
                        details_parts.append(f"📍 {i18n.get('room_not_specified', lang)}")
                    else:
                        details_parts.append(f"📍 {esc(transliterate(room, lang))}")

                if details_parts:
                    text_parts.append(" ".join(details_parts))

    if len(text_parts) == 1:
        return cast(str, week_header + "\n\n" + i18n.get("fmt_week_no_lessons", lang))

    return "\n".join(text_parts)


# --- ДИНАМИЧЕСКИЕ ЗАГОЛОВКИ ---


def _format_minutes_delta(total_minutes: int, lang: str) -> str:
    total_minutes = max(1, total_minutes)
    hours, mins = divmod(total_minutes, 60)
    if lang == "en":
        return f"{hours}h {mins}m" if hours else f"{mins} min"
    if lang == "zh":
        return f"{hours}小时{mins}分" if hours else f"{mins} 分钟"
    if hours and mins:
        return f"{hours} ч {mins} мин"
    if hours:
        return f"{hours} ч"
    return f"{mins} мин"


def _format_room_badge(room_raw: Any, lang: str) -> str:
    room = str(room_raw or "").strip("; ")
    if not room:
        return ""
    lower = room.lower()
    if "кабинет" in lower and "не указан" in lower:
        return ""
    room_escaped = esc(transliterate(room, lang))
    if "дист" in lower or "online" in lower or not room[0].isdigit():
        return f" ({room_escaped})"
    prefix = {"en": "rm. ", "zh": "教室 "}.get(lang, "ауд. ")
    return f" ({prefix}{room_escaped})"


def _minutes_between(t1: time, t2: time) -> int:
    return (t2.hour * 60 + t2.minute) - (t1.hour * 60 + t1.minute)


def generate_dynamic_header(lessons: list, target_date: date, lang: str = "ru") -> tuple[str, str]:
    """Генерирует живой статус пары/перерыва и прогресс-бар дня."""
    is_today = target_date == datetime.now(MOSCOW_TZ).date()

    if is_today and not lessons:
        return i18n.get("header_today_no_lessons", lang), ""

    if not is_today or not lessons:
        return "", ""

    if all(lesson.get("is_exam") and not lesson.get("start_time_raw") for lesson in lessons):
        return "", ""

    try:
        sorted_lessons = sorted(
            lessons,
            key=lambda x: datetime.strptime(x["start_time_raw"], "%H:%M").time(),
        )
        now_time = datetime.now(MOSCOW_TZ).time()

        MORNING_START_TIME = time(5, 0)

        passed_lessons_count = sum(
            1 for lesson in sorted_lessons if now_time > datetime.strptime(lesson["end_time_raw"], "%H:%M").time()
        )
        total_lessons = len(sorted_lessons)
        progress_bar_emojis = "🟩" * passed_lessons_count + "⬜️" * (total_lessons - passed_lessons_count)

        progress_bar_template = i18n.get("progress_bar_text", lang)
        progress_bar = (
            f"{progress_bar_template.format(passed=passed_lessons_count, total=total_lessons)} {progress_bar_emojis}\n"
        )

        first_lesson_start = datetime.strptime(sorted_lessons[0]["start_time_raw"], "%H:%M").time()
        last_lesson_end = max(datetime.strptime(lesson["end_time_raw"], "%H:%M").time() for lesson in sorted_lessons)

        def get_safe_times(time_str: str) -> tuple[str, str]:
            time_str_unified = time_str.replace("–", "-").replace("—", "-")
            parts = [p.strip() for p in time_str_unified.split("-")]
            return (parts[0], parts[1]) if len(parts) >= 2 else (parts[0] if parts else "", "")

        if now_time < MORNING_START_TIME:
            return i18n.get("header_late_night", lang), progress_bar

        if now_time < first_lesson_start:
            start_time_str, _ = get_safe_times(sorted_lessons[0]["time"])
            until_mins = _minutes_between(now_time, first_lesson_start)
            room_part = _format_room_badge(sorted_lessons[0].get("room"), lang)
            if until_mins <= 180:
                return (
                    i18n.get("header_morning_countdown_template", lang).format(
                        until=_format_minutes_delta(until_mins, lang),
                        start_time=esc(start_time_str),
                        room_part=room_part,
                    ),
                    progress_bar,
                )
            return (
                i18n.get("header_morning_template", lang).format(start_time=esc(start_time_str)),
                progress_bar,
            )

        if now_time > last_lesson_end:
            return i18n.get("header_lessons_done", lang), progress_bar

        for i, lesson in enumerate(sorted_lessons):
            start_time = datetime.strptime(lesson["start_time_raw"], "%H:%M").time()
            end_time = datetime.strptime(lesson["end_time_raw"], "%H:%M").time()

            if start_time <= now_time <= end_time:
                remaining_mins = _minutes_between(now_time, end_time)
                room_part = _format_room_badge(lesson.get("room"), lang)
                subject_fmt = esc(transliterate(lesson["subject"], lang))
                return (
                    i18n.get("header_lesson_now_live_template", lang).format(
                        subject=subject_fmt,
                        room_part=room_part,
                        remaining=_format_minutes_delta(remaining_mins, lang),
                    ),
                    progress_bar,
                )

            if i + 1 < len(sorted_lessons):
                next_lesson = sorted_lessons[i + 1]
                next_start_time_obj = datetime.strptime(next_lesson["start_time_raw"], "%H:%M").time()
                next_start_time_str, _ = get_safe_times(next_lesson["time"])
                if end_time < now_time < next_start_time_obj:
                    break_mins = _minutes_between(now_time, next_start_time_obj)
                    room_part = _format_room_badge(next_lesson.get("room"), lang)
                    subject_fmt = esc(transliterate(next_lesson["subject"], lang))
                    return (
                        i18n.get("header_break_live_template", lang).format(
                            duration=_format_minutes_delta(break_mins, lang),
                            next_start=esc(next_start_time_str),
                            subject=subject_fmt,
                            room_part=room_part,
                        ),
                        progress_bar,
                    )

        return "", progress_bar
    except (ValueError, IndexError, KeyError, TypeError, AttributeError) as e:
        logging.error(f"Ошибка при генерации динамического заголовка: {e}. Данные урока: {lessons}")
        return "", ""


# --- ТЕКСТЫ ДЛЯ УВЕДОМЛЕНИЙ ---

# --- Константы для текстов ---
UNSUBSCRIBE_FOOTER = "\n\n<tg-spoiler><i>Отключить эту рассылку можно в «⚙️ Настройки»</i></tg-spoiler>"

# Реклама канала с новостями разработки (показывается в 30% случаев)
CHANNEL_PROMO = "\n\n📢 <i>Новости разработки бота: <a href='https://t.me/voenmeh404'>Аудитория 404 | Военмех</a></i>"

_REPORTABLE_TYPE_RE = re.compile(r"(?:^|[\s.,(/])(?:лаб|практ|пр|курс)", re.IGNORECASE)
_REPORTABLE_SUBJECT_RE = re.compile(r"\b(?:лабораторн\w*|курсов(?:ая|ой|ое|ые|ых|ую)\b)", re.IGNORECASE)


def has_reportable_lessons(lessons: list[dict[str, Any]] | None) -> bool:
    """Возвращает True, если в списке пар есть лабораторная, практическая или курсовая."""
    if not lessons:
        return False
    for lesson in lessons:
        lesson_type = str(lesson.get("type") or "")
        if _REPORTABLE_TYPE_RE.search(lesson_type):
            return True
        subject = str(lesson.get("subject") or "")
        if _REPORTABLE_SUBJECT_RE.search(subject):
            return True
    return False


def get_footer_with_promo(lang: str = "ru", *, show_gost_lab_promo: bool = False) -> str:
    """Возвращает footer с контекстной строкой ГОСТ-отчёта или рекламой канала (30%)."""
    footer = i18n.get("unsubscribe_footer", lang)
    if show_gost_lab_promo:
        gost_promo = i18n.get("gost_lab_promo", lang)
        return cast(str, footer + gost_promo)
    if random.random() < 0.3:  # 30% вероятность показа рекламы
        promo = i18n.get("channel_promo", lang)
        return cast(str, footer + promo)
    return cast(str, footer)


EVENING_GREETINGS = [
    "Добрый вечер! 👋",
    "Привет! Готовимся к завтрашнему дню.",
    "Вечерняя сводка на подходе.",
]
EVENING_GREETINGS_TEACHER = [
    "Добрый вечер!",
    "Информируем Вас о расписании на завтра.",
    "Здравствуйте!",
]
MORNING_GREETINGS = [
    "Доброе утро! ☀️",
    "Утро доброе! Учеба ждет.",
    "Утренняя сводка готова!",
]
MORNING_GREETINGS_TEACHER = [
    "Доброе утро!",
    "Ваше расписание на сегодня.",
    "Здравствуйте!",
]
DAY_OF_WEEK_CONTEXT = {
    0: [
        "Завтра понедельник — начинаем неделю с чистого листа!",
        "Готовимся к началу новой недели.",
    ],
    1: ["Завтра вторник, втягиваемся в ритм.", "Планируем продуктивный вторник."],
    2: ["Завтра среда — экватор недели!", "Середина недели уже завтра. Держимся!"],
    3: ["Завтра четверг, финишная прямая близко.", "Еще один рывок до конца недели!"],
    4: ["Завтра пятница! Впереди заслуженный отдых.", "Последний рывок перед чиллом!"],
    5: [
        "Завтра учебная суббота — для самых стойких.",
        "Еще один день знаний, а потом отдых.",
    ],
    6: [
        "Завтра воскресенье — можно выспаться!",
        "Впереди выходной, но не забудьте про домашку 😉",
    ],
}
DAY_OF_WEEK_CONTEXT_TEACHER = {
    0: [
        "Завтра понедельник — начало новой рабочей недели.",
        "Планируем продуктивную неделю.",
    ],
    1: ["Завтра вторник.", "Продолжаем рабочую неделю."],
    2: ["Завтра среда — середина недели.", "Желаем продуктивного дня."],
    3: ["Завтра четверг.", "Приближается конец рабочей недели."],
    4: [
        "Завтра пятница — завершение рабочей недели.",
        "Желаем продуктивного завершения недели.",
    ],
    5: ["Завтра суббота — рабочий день.", "Желаем продуктивного дня."],
    6: ["Завтра воскресенье.", "Желаем хорошего выходного дня."],
}
CLOTHING_ADVICES = {
    "cold": [
        "Завтра будет морозно, не забудьте шапку и перчатки!",
        "Советуем одеться потеплее.",
    ],
    "cool": [
        "Завтра утром будет прохладно, легкая куртка или свитер будут в самый раз.",
        "Осенняя прохлада требует уюта.",
    ],
    "warm": [
        "Завтра обещают тепло, можно одеться полегче.",
        "Отличная погода для прогулки после учебы.",
    ],
    "hot": [
        "Завтра будет жарко! Пейте больше воды.",
        "Настоящее лето! Идеально для легкой одежды.",
    ],
}


def generate_evening_intro(
    weather_forecast: Dict[str, Any] | None,
    target_date: datetime,
    user_type: str = "student",
    lang: str = "ru",
    lessons: list[dict[str, Any]] | None = None,
) -> str:
    from core.summary_advisor import build_schedule_briefing, build_weather_summary_block

    weekday = str(target_date.weekday())

    # Выбираем приветствие и контекст в зависимости от типа пользователя
    if user_type == "teacher":
        greetings = i18n.get("evening_greetings_teacher", lang)
        context_map = i18n.get("day_context_teacher", lang)
    else:
        greetings = i18n.get("evening_greetings", lang)
        context_map = i18n.get("day_context", lang)

    if not isinstance(greetings, list):
        greetings = [""]

    day_context_list: list[str] = []
    if isinstance(context_map, dict):
        day_context_list = context_map.get(weekday, [""])
    if not day_context_list:
        day_context_list = [""]

    greeting_line = random.choice(greetings)
    day_context_line = random.choice(day_context_list)

    weather_block = build_weather_summary_block(
        weather_forecast,
        target_date=target_date.date() if isinstance(target_date, datetime) else target_date,
        user_type=user_type,
        lang=lang,
        is_morning=False,
    )
    briefing_block = build_schedule_briefing(lessons, user_type=user_type, lang=lang) if lessons else ""

    parts = [greeting_line, day_context_line, weather_block, briefing_block]
    return "\n\n".join(filter(None, parts)) + "\n\n"


def generate_morning_intro(
    weather_forecast: Dict[str, Any] | None,
    user_type: str = "student",
    lang: str = "ru",
    lessons: list[dict[str, Any]] | None = None,
    target_date: date | None = None,
) -> str:
    from core.summary_advisor import build_schedule_briefing, build_weather_summary_block

    if user_type == "teacher":
        greetings = i18n.get("morning_greetings_teacher", lang)
    else:
        greetings = i18n.get("morning_greetings", lang)

    if not isinstance(greetings, list):
        greetings = [""]

    greeting_line = random.choice(greetings)
    ref_date = target_date or datetime.now(MOSCOW_TZ).date()
    weather_block = build_weather_summary_block(
        weather_forecast,
        target_date=ref_date,
        user_type=user_type,
        lang=lang,
        is_morning=True,
    )
    briefing_block = build_schedule_briefing(lessons, user_type=user_type, lang=lang) if lessons else ""

    parts = [greeting_line, weather_block, briefing_block]
    return "\n\n".join(filter(None, parts)) + "\n"


def generate_reminder_text(
    lesson: Dict[str, Any] | None,
    reminder_type: str,
    break_duration: int | None,
    reminder_time_minutes: int | None = 20,
    lang: str = "ru",
) -> str | None:
    text = ""
    if reminder_type == "first" and lesson:
        greetings = i18n.get("reminder_first", lang)
        if not isinstance(greetings, list):
            greetings = ["First lesson soon!"]

        # Format the chosen greeting with minutes if needed
        chosen_greeting = random.choice(greetings)
        if "{minutes}" in chosen_greeting:
            chosen_greeting = chosen_greeting.format(minutes=reminder_time_minutes)

        header_fmt = i18n.get("reminder_header_first", lang)
        text = header_fmt.format(text=chosen_greeting)

    elif reminder_type == "exam" and lesson:
        exam_phrases = i18n.get("reminder_exam", lang)
        if not isinstance(exam_phrases, list):
            exam_phrases = ["Exam in {minutes} minutes!"]

        chosen_phrase = random.choice(exam_phrases)
        if "{minutes}" in chosen_phrase:
            chosen_phrase = chosen_phrase.format(minutes=reminder_time_minutes)

        header_fmt = i18n.get("reminder_header_exam", lang)
        text = header_fmt.format(text=chosen_phrase)

    elif reminder_type == "break" and lesson:
        next_lesson_time = esc(str(lesson.get("time") or "N/A").split("-")[0].strip())

        break_text = ""
        advice = ""

        if break_duration and break_duration >= 40:
            advices = i18n.get("reminder_break_long", lang)
            fmt = i18n.get("reminder_break_long_fmt", lang)
        elif break_duration and break_duration >= 15:
            advices = i18n.get("reminder_break_medium", lang)
            fmt = i18n.get("reminder_break_medium_fmt", lang)
        else:
            advices = i18n.get("reminder_break_short", lang)
            # Short breaks don't usually fit the complex format logic in the original,
            # original code:
            # else:
            #    break_text = random.choice(["Успейте дойти...", ...])
            # Let's keep it simple or align with format.
            # Original logic constructed the string directly.
            # Let's try to infer from keys.
            fmt = "{advice}"

        if isinstance(advices, list) and advices:
            advice = random.choice(advices)

        if break_duration and break_duration >= 15:
            break_text = fmt.format(duration=break_duration, next_time=next_lesson_time, advice=advice)
        else:
            # Short break fallback logic
            break_text = advice

        header_fmt = i18n.get("reminder_header_break", lang)
        text = header_fmt.format(text=break_text)

    elif reminder_type == "final":
        final_phrases = i18n.get("reminder_final", lang)
        if not isinstance(final_phrases, list):
            final_phrases = ["Final!"]

        header_fmt = i18n.get("reminder_header_final", lang)
        return cast(str | None, header_fmt.format(text=random.choice(final_phrases)) + i18n.get("unsubscribe_footer", lang))
    else:
        return None

    # К этому месту lesson гарантированно непустой: обе ветки ("first"/"break")
    # требуют непустую пару, а "final" возвращается раньше.
    subject = lesson.get("subject", "N/A")
    type_str = lesson.get("type", "N/A")
    time_str = lesson.get("time", "N/A")

    # We construct the lesson detail string.
    # This part was hardcoded: <b>{subject}</b> ({type}) в <b>{time}</b>
    # Let's verify if we extracted a template for this. Checking i18n...
    # I didn't add a specific template for this line in previous steps!
    # I should add it or construct it here.
    # "reminder_lesson_template" was in my thought plan but I might have missed it in json or used a different name.
    # Checking JSON keys I added... I missed "reminder_lesson_template".
    # I will use a default format here, or hardcode the generic structure which is fairly universal:
    # Subject (Type) at Time

    text += f"<b>{esc(subject)}</b> ({esc(type_str)}) "
    # "в" is Russian specific.
    # I should probably use a small helper or just " @ " or similar, or better yet, add to i18n.
    # For now to be safe, I'll use a neutral format or try my best.
    # Actually I can use i18n.get("fmt_time_at", lang) if I had it.
    # Let's assume standard format for now: "Time: 12:00" or similar.
    # Or just keep it simple: <b>Subject</b> (Type)\n🕒 <b>Time</b>

    # Wait, I can perform a quick fix on JSON later if needed.
    # For now I will use: "🕒 <b>{time}</b>"

    text += f"\n🕒 <b>{esc(time_str)}</b>\n"

    info_parts = [f"📍 {esc(room)}" for room in [lesson.get("room")] if room]
    if teachers := lesson.get("teachers"):
        # Use localized "with {teachers}" format
        teacher_fmt = i18n.get("fmt_teacher_with", lang)
        info_parts.append(teacher_fmt.format(teachers=esc(teachers)))

    if info_parts:
        text += " ".join(info_parts)

    return cast(str | None, text + i18n.get("unsubscribe_footer", lang))
