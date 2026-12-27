"""Парсер, кэш и форматтер расписания экзаменационной сессии с сайта ВОЕНМЕХ."""

from __future__ import annotations

import hashlib
import html
import io
import json
import logging
import re
import zipfile
from collections import Counter
from datetime import date, datetime
from typing import Any, cast
from urllib.parse import urlencode

import aiohttp
import defusedxml.ElementTree as ET

from core.bot_identity import build_group_deeplink
from core.config import MOSCOW_TZ, USER_AGENT
from core.i18n import i18n
from core.transliteration import transliterate

logger = logging.getLogger(__name__)

EXAM_PAGE_URL = "https://voenmeh.ru/obrazovanie/exam/"
REDIS_EXAM_SCHEDULE_KEY = "timetable:exam_schedule"
EXAM_CACHE_TTL_SECONDS = 30 * 86400

_XLSX_LINK_RE = re.compile(r'href=["\'](https?://voenmeh\.ru/[^"\']+\.xlsx(?:\?[^"\']*)?)["\']', re.I)
_DATE_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
_SINGLE_TEACHER = r"[А-ЯЁ][а-яё\-]+\s+(?:[А-ЯЁ]\.[А-ЯЁ]\.?|[А-ЯЁ][а-яё]+\s+[А-ЯЁ]\.)"
_TEACHER_RE = re.compile(rf"({_SINGLE_TEACHER}(?:\s*[;,]\s*{_SINGLE_TEACHER})*)")
_TRAILING_ROOM_RE = re.compile(r"\s+(\d{2,4}\*[а-яёa-z]?|\d{3}[а-яёa-z]?)$", re.I)
_COL_RE = re.compile(r"^([A-Z]+)(\d+)$")
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_REL_ATTR = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_SHIFT_ORDER = {"утро": 0, "вечер": 1}
_MONTHS_RU_GEN = {
    1: "января",
    2: "февраля",
    3: "марта",
    4: "апреля",
    5: "мая",
    6: "июня",
    7: "июля",
    8: "августа",
    9: "сентября",
    10: "октября",
    11: "ноября",
    12: "декабря",
}
_MONTHS_EN = {
    1: "Jan",
    2: "Feb",
    3: "Mar",
    4: "Apr",
    5: "May",
    6: "Jun",
    7: "Jul",
    8: "Aug",
    9: "Sep",
    10: "Oct",
    11: "Nov",
    12: "Dec",
}
_WEEKDAYS_SHORT_RU = {
    "понедельник": "пн",
    "вторник": "вт",
    "среда": "ср",
    "четверг": "чт",
    "пятница": "пт",
    "суббота": "сб",
    "воскресенье": "вс",
}


def extract_exam_xlsx_urls(page_html: str) -> list[str]:
    """Извлекает уникальные ссылки на .xlsx-файлы со страницы расписания экзаменов."""
    if not page_html:
        return []
    seen: list[str] = []
    for match in _XLSX_LINK_RE.findall(page_html):
        if match not in seen:
            seen.append(match)
    return seen


def parse_exam_cell_text(raw_text: str) -> tuple[str, str, str]:
    """Разбивает текст ячейки экзамена на (предмет, преподаватель, аудитория)."""
    cleaned = re.sub(r"\s+", " ", str(raw_text or "")).strip()
    if not cleaned:
        return "", "", ""
    match = _TEACHER_RE.search(cleaned)
    if not match:
        return cleaned, "", ""
    subject = cleaned[: match.start()].strip()
    teacher = re.sub(r"\s*[;,]\s*", ", ", match.group(1).strip())
    room = cleaned[match.end() :].strip()
    if not room:
        rm = _TRAILING_ROOM_RE.search(subject)
        if rm:
            room = rm.group(1).strip()
            subject = subject[: rm.start()].strip()
    return subject, teacher, room


def _read_shared_strings(zf: zipfile.ZipFile, names: set[str]) -> list[str]:
    if "xl/sharedStrings.xml" not in names:
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    strings: list[str] = []
    for si in root.findall("m:si", _NS):
        strings.append("".join(t.text or "" for t in si.findall(".//m:t", _NS)))
    return strings


def _extract_sheet_targets(zf: zipfile.ZipFile, names: set[str]) -> list[str]:
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return []
    wb = ET.fromstring(zf.read("xl/workbook.xml"))
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rid_to_target = {r.attrib["Id"]: r.attrib["Target"] for r in rels if "Id" in r.attrib and "Target" in r.attrib}
    targets: list[str] = []
    for sh in wb.findall(".//m:sheet", _NS):
        rid = sh.attrib.get(_REL_ATTR, "")
        target = rid_to_target.get(rid, "").lstrip("/")
        if target and not target.startswith("xl/"):
            target = "xl/" + target
        if target and target in names:
            targets.append(target)
    return targets


def _cell_text(cell: Any, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t", "")
    val_el = cell.find("m:v", _NS)
    inline_el = cell.find("m:is", _NS)
    raw = ""
    if cell_type == "s" and val_el is not None and val_el.text is not None:
        idx = int(val_el.text)
        if 0 <= idx < len(shared_strings):
            raw = shared_strings[idx]
    elif cell_type == "inlineStr" and inline_el is not None:
        raw = "".join(t.text or "" for t in inline_el.findall(".//m:t", _NS))
    elif val_el is not None and val_el.text is not None:
        raw = val_el.text
    return re.sub(r"\s+", " ", raw).strip()


def _extract_sheet_rows(xml_bytes: bytes, shared_strings: list[str]) -> dict[int, dict[str, str]]:
    root = ET.fromstring(xml_bytes)
    rows_data: dict[int, dict[str, str]] = {}
    for row in root.findall(".//m:sheetData/m:row", _NS):
        row_num = int(row.attrib["r"])
        rdict: dict[str, str] = {}
        for cell in row.findall("m:c", _NS):
            col_match = _COL_RE.match(cell.attrib.get("r", ""))
            if not col_match:
                continue
            val = _cell_text(cell, shared_strings)
            if val:
                rdict[col_match.group(1)] = val
        if rdict:
            rows_data[row_num] = rdict
    return rows_data


def _parse_date_token(raw_date: str) -> tuple[str, str, str] | None:
    match = _DATE_RE.search(raw_date)
    if not match:
        return None
    day, month, year = match.group(1), match.group(2), match.group(3)
    date_label = f"{day}.{month}.{year}"
    date_iso = f"{year}-{month}-{day}"
    weekday = raw_date[match.end() :].strip(" ,.-")
    return date_iso, date_label, weekday


def parse_xlsx_exam_bytes(
    raw_bytes: bytes,
    source_name: str = "",
) -> tuple[dict[str, dict[str, Any]], str | None, str | None]:
    """Парсит все листы .xlsx-файла с экзаменами и возвращает (groups, min_iso, max_iso)."""
    groups: dict[str, dict[str, Any]] = {}
    min_overall: str | None = None
    max_overall: str | None = None

    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        names = set(zf.namelist())
        shared_strings = _read_shared_strings(zf, names)
        for target in _extract_sheet_targets(zf, names):
            rows_data = _extract_sheet_rows(zf.read(target), shared_strings)
            header_row = next(
                (rnum for rnum in sorted(rows_data) if any("ДАТА" in v.upper() for v in rows_data[rnum].values())),
                None,
            )
            if header_row is None:
                continue

            date_col: str | None = None
            shift_col: str | None = None
            col_to_group: dict[str, str] = {}
            for col, val in rows_data[header_row].items():
                up = val.upper()
                if "ДАТА" in up:
                    if date_col is None:
                        date_col = col
                elif "СМЕНА" in up:
                    if shift_col is None:
                        shift_col = col
                elif any(ch.isdigit() for ch in up) and len(up) <= 16:
                    col_to_group[col] = up

            if not col_to_group:
                continue

            sheet_dates: list[str] = []
            sheet_entries: list[tuple[str, str, str, str, str, str]] = []
            cur_date: tuple[str, str, str] | None = None

            for rnum in sorted(rows_data):
                if rnum <= header_row:
                    continue
                rdict = rows_data[rnum]
                if date_col and date_col in rdict:
                    parsed_d = _parse_date_token(rdict[date_col])
                    if parsed_d:
                        cur_date = parsed_d
                        sheet_dates.append(parsed_d[0])
                if cur_date is None:
                    continue
                shift = rdict.get(shift_col, "") if shift_col else ""
                for col, grp in col_to_group.items():
                    cell = rdict.get(col)
                    if not cell or cell.lower() in {"утро", "вечер"}:
                        continue
                    sheet_entries.append((grp, cur_date[0], cur_date[1], cur_date[2], shift, cell))

            sheet_start = min(sheet_dates) if sheet_dates else None
            sheet_end = max(sheet_dates) if sheet_dates else None
            if sheet_start and (min_overall is None or sheet_start < min_overall):
                min_overall = sheet_start
            if sheet_end and (max_overall is None or sheet_end > max_overall):
                max_overall = sheet_end

            for grp in col_to_group.values():
                entry = groups.setdefault(
                    grp,
                    {"session_start": sheet_start, "session_end": sheet_end, "exams": []},
                )
                if sheet_start and (not entry["session_start"] or sheet_start < entry["session_start"]):
                    entry["session_start"] = sheet_start
                if sheet_end and (not entry["session_end"] or sheet_end > entry["session_end"]):
                    entry["session_end"] = sheet_end

            for grp, d_iso, d_label, weekday, shift, cell in sheet_entries:
                subject, teacher, room = parse_exam_cell_text(cell)
                groups[grp]["exams"].append(
                    {
                        "date_iso": d_iso,
                        "date_label": d_label,
                        "weekday": weekday,
                        "shift": shift,
                        "subject": subject,
                        "teacher": teacher,
                        "room": room,
                        "raw_text": cell,
                        "source": source_name,
                    }
                )

    for entry in groups.values():
        entry["exams"].sort(
            key=lambda item: (item["date_iso"], 0 if str(item["shift"]).lower() == "утро" else 1, item["subject"])
        )

    return groups, min_overall, max_overall


async def fetch_and_parse_exam_schedules(session: aiohttp.ClientSession | None = None) -> dict[str, Any] | None:
    """Скачивает и объединяет все .xlsx с расписанием экзаменов со страницы ВОЕНМЕХ."""
    owns_session = session is None
    client = session or aiohttp.ClientSession(headers={"User-Agent": USER_AGENT})
    try:
        async with client.get(EXAM_PAGE_URL, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status != 200:
                logger.warning("Exam page returned HTTP %s", resp.status)
                return None
            page_html = await resp.text()

        urls = extract_exam_xlsx_urls(page_html)
        if not urls:
            logger.warning("No exam .xlsx links found on %s", EXAM_PAGE_URL)
            return None

        merged_groups: dict[str, dict[str, Any]] = {}
        start_counter: Counter[str] = Counter()
        max_end: str | None = None

        for url in urls:
            fname = url.rsplit("/", 1)[-1]
            try:
                async with client.get(url, timeout=aiohttp.ClientTimeout(total=30)) as file_resp:
                    if file_resp.status != 200:
                        logger.warning("Exam file %s returned HTTP %s", fname, file_resp.status)
                        continue
                    raw_bytes = await file_resp.read()
                parsed_groups, _, f_max = parse_xlsx_exam_bytes(raw_bytes, source_name=fname)
            except Exception as exc:
                logger.warning("Failed parsing exam file %s: %s", fname, exc)
                continue

            if f_max and (max_end is None or f_max > max_end):
                max_end = f_max

            for grp, entry in parsed_groups.items():
                if entry.get("session_start"):
                    start_counter[entry["session_start"]] += 1
                existing = merged_groups.setdefault(
                    grp,
                    {"session_start": entry.get("session_start"), "session_end": entry.get("session_end"), "exams": []},
                )
                if entry.get("session_start") and (
                    not existing["session_start"] or entry["session_start"] < existing["session_start"]
                ):
                    existing["session_start"] = entry["session_start"]
                if entry.get("session_end") and (
                    not existing["session_end"] or entry["session_end"] > existing["session_end"]
                ):
                    existing["session_end"] = entry["session_end"]
                existing["exams"].extend(entry["exams"])

        if not merged_groups:
            return None

        for entry in merged_groups.values():
            entry["exams"].sort(
                key=lambda item: (item["date_iso"], 0 if str(item["shift"]).lower() == "утро" else 1, item["subject"])
            )

        default_session_start = start_counter.most_common(1)[0][0] if start_counter else None
        total_exams = sum(len(entry["exams"]) for entry in merged_groups.values())
        return {
            "updated_at": datetime.now(MOSCOW_TZ).isoformat(),
            "source_url": EXAM_PAGE_URL,
            "default_session_start": default_session_start,
            "default_session_end": max_end,
            "groups": merged_groups,
            "total_groups": len(merged_groups),
            "total_exams": total_exams,
        }
    except Exception as exc:
        logger.warning("Failed to fetch exam schedules: %s", exc)
        return None
    finally:
        if owns_session:
            await client.close()


async def save_exam_schedule(redis_client: Any, payload: dict[str, Any]) -> bool:
    """Сохраняет расписание экзаменов в Redis."""
    if not redis_client or not payload:
        return False
    try:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        await redis_client.set(REDIS_EXAM_SCHEDULE_KEY, serialized, ex=EXAM_CACHE_TTL_SECONDS)
        return True
    except Exception as exc:
        logger.warning("Failed to save exam schedule to Redis: %s", exc)
        return False


async def load_exam_schedule(redis_client: Any) -> dict[str, Any] | None:
    """Загружает расписание экзаменов из Redis (безопасно к мокам и сбоям)."""
    if not redis_client:
        return None
    try:
        raw = await redis_client.get(REDIS_EXAM_SCHEDULE_KEY)
        if not isinstance(raw, (bytes, str)):
            return None
        decoded = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        data = json.loads(decoded)
        if isinstance(data, dict) and isinstance(data.get("groups"), dict):
            return data
    except Exception as exc:
        logger.debug("Failed to load exam schedule from Redis: %s", exc)
    return None


async def refresh_exam_schedule(redis_client: Any) -> dict[str, Any] | None:
    """Скачивает свежее расписание экзаменов и обновляет кэш в Redis."""
    payload = await fetch_and_parse_exam_schedules()
    if payload:
        await save_exam_schedule(redis_client, payload)
    return payload


def _format_exam_shift_time(shift_raw: str) -> str:
    """Форматирует смену экзамена для дневного расписания без выдуманных часов."""
    shift_low = shift_raw.lower()
    if shift_low == "утро":
        return "Утренняя смена"
    if shift_low == "вечер":
        return "Вечерняя смена"
    if shift_raw:
        return shift_raw[:1].upper() + shift_raw[1:]
    return "Экзамен"


def _localize_shift_token(shift_raw: str, lang: str) -> str:
    """Возвращает короткое обозначение смены в нужном языке."""
    shift_low = shift_raw.lower()
    if not shift_low:
        return ""
    if lang == "en":
        if shift_low == "утро":
            return "morning"
        if shift_low == "вечер":
            return "evening"
        return cast(str, transliterate(shift_raw, "en"))
    if lang == "zh":
        if shift_low == "утро":
            return "上午"
        if shift_low == "вечер":
            return "下午"
        return cast(str, transliterate(shift_raw, "zh"))
    return shift_low


def is_date_in_session_period(
    target_date: date,
    exam_data: dict[str, Any] | None,
    group_name: str | None,
    spring_start: date,
) -> tuple[bool, list[dict[str, Any]]]:
    """Определяет, идёт ли на target_date сессия/каникулы, и возвращает экзамены дня."""
    if not isinstance(exam_data, dict):
        return False, []
    groups = exam_data.get("groups")
    if not isinstance(groups, dict):
        return False, []

    group_up = str(group_name or "").strip().upper()
    entry = groups.get(group_up) if group_up else None
    start_str = (entry or {}).get("session_start") or exam_data.get("default_session_start")
    if not start_str:
        return False, []

    try:
        session_start = date.fromisoformat(str(start_str))
    except ValueError:
        return False, []

    if not (session_start <= target_date < spring_start):
        return False, []

    target_iso = target_date.isoformat()
    exams_on_day: list[dict[str, Any]] = []
    for exam in (entry or {}).get("exams") or []:
        if exam.get("date_iso") != target_iso:
            continue
        shift_raw = str(exam.get("shift") or "").strip()
        exams_on_day.append(
            {
                "time": _format_exam_shift_time(shift_raw),
                "start_time_raw": "",
                "end_time_raw": "",
                "shift": shift_raw,
                "subject": str(exam.get("subject") or "Экзамен"),
                "type": "Экзамен",
                "room": str(exam.get("room") or ""),
                "teachers": str(exam.get("teacher") or ""),
                "groups": [group_up] if group_up else [],
                "is_exam": True,
            }
        )
    return True, exams_on_day


def _norm_person(name: str) -> str:
    return name.replace(" ", "").replace("\u00a0", "").replace(".", "").strip().upper()


def get_teacher_exams_for_date(
    target_date: date,
    exam_data: dict[str, Any] | None,
    teacher_name: str,
) -> list[dict[str, Any]]:
    """Возвращает экзамены преподавателя на target_date, сгруппированные по потоку."""
    target_norm = _norm_person(teacher_name)
    if not target_norm or not isinstance(exam_data, dict):
        return []
    groups = exam_data.get("groups")
    if not isinstance(groups, dict):
        return []

    target_iso = target_date.isoformat()
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for group_up, entry in groups.items():
        for exam in (entry or {}).get("exams") or []:
            if exam.get("date_iso") != target_iso:
                continue
            parts = re.split(r"\s*[;,]\s*", str(exam.get("teacher") or ""))
            if not any(_norm_person(p) == target_norm for p in parts if p):
                continue
            shift_raw = str(exam.get("shift") or "").strip()
            subject = str(exam.get("subject") or "Экзамен")
            room = str(exam.get("room") or "")
            key = (shift_raw.lower(), subject, room)
            item = grouped.setdefault(
                key,
                {
                    "time": _format_exam_shift_time(shift_raw),
                    "start_time_raw": "",
                    "end_time_raw": "",
                    "shift": shift_raw,
                    "subject": subject,
                    "type": "Экзамен",
                    "room": room,
                    "teachers": str(exam.get("teacher") or ""),
                    "groups": [],
                    "is_exam": True,
                },
            )
            if group_up not in item["groups"]:
                item["groups"].append(group_up)

    for item in grouped.values():
        item["groups"].sort()
    return sorted(
        grouped.values(),
        key=lambda x: (_SHIFT_ORDER.get(str(x.get("shift") or "").lower(), 2), x["subject"]),
    )


def format_room_label(room: str, lang: str = "ru") -> str:
    """Добавляет «ауд.» только к числовым номерам аудиторий, не дублируя КАБ./ВЦ/БЦ/СК."""
    clean = str(room or "").strip()
    if not clean:
        return ""
    if clean[0].isdigit():
        prefix = {"en": "rm. ", "zh": "教室 "}.get(lang, "ауд. ")
        return f"{prefix}{clean}"
    return clean


def _norm_room_strict(room: str) -> str:
    return re.sub(r"\s+", " ", str(room or "").strip().lower()).replace("ё", "е")


def get_classroom_exams_for_date(
    target_date: date,
    exam_data: dict[str, Any] | None,
    classroom_name: str,
) -> list[dict[str, Any]]:
    """Возвращает экзамены в аудитории на target_date, сгруппированные по потоку."""
    target_norm = _norm_room_strict(classroom_name)
    if not target_norm or not isinstance(exam_data, dict):
        return []
    groups = exam_data.get("groups")
    if not isinstance(groups, dict):
        return []

    target_iso = target_date.isoformat()
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for group_up, entry in groups.items():
        for exam in (entry or {}).get("exams") or []:
            if exam.get("date_iso") != target_iso:
                continue
            raw_room = str(exam.get("room") or "").strip()
            if not raw_room:
                continue
            parts = [p for p in re.split(r"\s*[;,]\s*", raw_room) if p]
            if target_norm != _norm_room_strict(raw_room) and not any(_norm_room_strict(p) == target_norm for p in parts):
                continue
            shift_raw = str(exam.get("shift") or "").strip()
            subject = str(exam.get("subject") or "Экзамен")
            teacher = str(exam.get("teacher") or "")
            key = (shift_raw.lower(), subject, teacher)
            item = grouped.setdefault(
                key,
                {
                    "time": _format_exam_shift_time(shift_raw),
                    "start_time_raw": "",
                    "end_time_raw": "",
                    "shift": shift_raw,
                    "subject": subject,
                    "type": "Экзамен",
                    "room": raw_room,
                    "teachers": teacher,
                    "groups": [],
                    "is_exam": True,
                },
            )
            if group_up not in item["groups"]:
                item["groups"].append(group_up)

    for item in grouped.values():
        item["groups"].sort()
    return sorted(
        grouped.values(),
        key=lambda x: (_SHIFT_ORDER.get(str(x.get("shift") or "").lower(), 2), x["subject"]),
    )


def get_group_last_exam_date(
    exam_data: dict[str, Any] | None,
    group_name: str | None,
) -> date | None:
    """Возвращает дату последнего реального экзамена группы из расписания сессии."""
    if not isinstance(exam_data, dict) or not group_name:
        return None
    groups = exam_data.get("groups")
    if not isinstance(groups, dict):
        return None
    entry = groups.get(str(group_name).strip().upper())
    dates = [d for ex in (entry or {}).get("exams") or [] if (d := _parse_iso_date(ex.get("date_iso"))) is not None]
    return max(dates) if dates else None


def plural_ru(count: int, one: str, few: str, many: str) -> str:
    """Выбирает правильную форму существительного для числа."""
    n = abs(count)
    if 11 <= n % 100 <= 14:
        return many
    if n % 10 == 1:
        return one
    if 2 <= n % 10 <= 4:
        return few
    return many


def format_human_date(iso_str: str | None, *, lang: str = "ru") -> str:
    """Форматирует ISO-дату в компактный человекочитаемый вид («19 января»)."""
    if not iso_str:
        return ""
    try:
        parsed = date.fromisoformat(str(iso_str))
    except ValueError:
        return str(iso_str)
    if lang == "zh":
        return f"{parsed.month}月{parsed.day}日"
    if lang == "en":
        return f"{parsed.day} {_MONTHS_EN[parsed.month]}"
    return f"{parsed.day} {_MONTHS_RU_GEN[parsed.month]}"


def format_days_until(delta_days: int, *, lang: str = "ru") -> str:
    """Форматирует отсчёт дней до экзамена."""
    if lang == "zh":
        if delta_days < 0:
            return "已结束"
        if delta_days == 0:
            return "今天！"
        if delta_days == 1:
            return "明天"
        return f"{delta_days}天后"
    if lang == "en":
        if delta_days < 0:
            return "passed"
        if delta_days == 0:
            return "today!"
        if delta_days == 1:
            return "tomorrow"
        return f"in {delta_days} days"
    if delta_days < 0:
        return "прошёл"
    if delta_days == 0:
        return "сегодня!"
    if delta_days == 1:
        return "завтра"
    unit = plural_ru(delta_days, "день", "дня", "дней")
    return f"через {delta_days} {unit}"


def compute_exams_hash(group_entry: dict[str, Any] | None) -> str:
    """Возвращает короткий стабильный хэш расписания экзаменов группы."""
    canonical = json.dumps(
        {
            "render_version": 3,
            "session_start": (group_entry or {}).get("session_start"),
            "session_end": (group_entry or {}).get("session_end"),
            "exams": (group_entry or {}).get("exams") or [],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:10]


def _parse_iso_date(iso_str: str | None) -> date | None:
    if not iso_str:
        return None
    try:
        return date.fromisoformat(str(iso_str))
    except ValueError:
        return None


def _nearest_countdown_line(deltas: list[int], lang: str) -> str:
    upcoming = [d for d in deltas if d >= 0]
    if not upcoming:
        if lang == "zh":
            return "✅ 本学期考试已全部结束。"
        if lang == "en":
            return "✅ All exams in this session have passed."
        return "✅ Все экзамены сессии уже прошли."
    nearest = min(upcoming)
    if lang == "zh":
        if nearest == 0:
            return "🔥 下一场考试就在<b>今天</b>！祝顺利！"
        if nearest == 1:
            return "⏰ 下一场考试就在<b>明天</b>！"
        return f"⏳ 距离最近一场考试还有 <b>{nearest} 天</b>"
    if lang == "en":
        if nearest == 0:
            return "🔥 Next exam is <b>today</b>! Good luck!"
        if nearest == 1:
            return "⏰ Next exam is <b>tomorrow</b>!"
        return f"⏳ Days until next exam: <b>{nearest}</b>"
    if nearest == 0:
        return "🔥 Ближайший экзамен — <b>сегодня</b>! Ни пуха ни пера!"
    if nearest == 1:
        return "⏰ Ближайший экзамен — <b>завтра</b>!"
    return f"⏳ До ближайшего экзамена: <b>{nearest} {plural_ru(nearest, 'день', 'дня', 'дней')}</b>"


def format_group_exam_schedule(
    group: str,
    group_entry: dict[str, Any] | None,
    *,
    lang: str = "ru",
    for_broadcast: bool = False,
    today: date | None = None,
) -> str:
    """Форматирует персональное расписание экзаменов с датами сессии и отсчётом дней."""
    safe_group = html.escape(str(group or "").strip().upper(), quote=False)
    exams = list((group_entry or {}).get("exams") or [])
    if not exams:
        return cast(str, i18n.get("exams_not_found_group", lang=lang, group=safe_group))

    ref_date = today or datetime.now(MOSCOW_TZ).date()
    start_human = format_human_date((group_entry or {}).get("session_start"), lang=lang)
    end_human = format_human_date((group_entry or {}).get("session_end"), lang=lang)
    count_label = (
        f"{len(exams)} 场"
        if lang == "zh"
        else (
            f"{len(exams)} exams"
            if lang == "en"
            else f"{len(exams)} {plural_ru(len(exams), 'экзамен', 'экзамена', 'экзаменов')}"
        )
    )

    lines = [f"🎓 <b>Расписание экзаменов — {safe_group}</b>"]
    if start_human and end_human:
        lines.append(f"📅 Сессия: <b>{start_human} — {end_human}</b> · <b>{count_label}</b>")
    else:
        lines.append(f"📅 Всего: <b>{count_label}</b>")

    deltas = [(d_obj - ref_date).days for exam in exams if (d_obj := _parse_iso_date(exam.get("date_iso"))) is not None]
    if deltas:
        lines.append(_nearest_countdown_line(deltas, lang))
    lines.append("")

    for exam in exams:
        d_obj = _parse_iso_date(exam.get("date_iso"))
        d_human = (
            format_human_date(exam.get("date_iso"), lang=lang)
            if d_obj
            else html.escape(str(exam.get("date_label") or ""), quote=False)
        )
        wd_raw = str(exam.get("weekday") or "").strip().lower()
        wd_short = _WEEKDAYS_SHORT_RU.get(wd_raw, "")
        wd_suffix = f" ({wd_short})" if wd_short else ""

        shift_raw = str(exam.get("shift") or "").strip()
        shift_tok = _localize_shift_token(shift_raw, lang)
        time_suffix = f", {html.escape(shift_tok, quote=False)}" if shift_tok else ""

        cnt_suffix = f" — <i>{format_days_until((d_obj - ref_date).days, lang=lang)}</i>" if d_obj else ""
        lines.append(f"• <b>{d_human}{wd_suffix}</b>{time_suffix}{cnt_suffix}")

        subj_raw = str(exam.get("subject") or "")
        teacher_raw = str(exam.get("teacher") or "")
        room_raw = str(exam.get("room") or "")
        if lang != "ru":
            subj_raw = cast(str, transliterate(subj_raw, lang))
            if teacher_raw:
                teacher_raw = cast(str, transliterate(teacher_raw, lang))
            if room_raw:
                room_raw = cast(str, transliterate(room_raw, lang))

        details = [html.escape(subj_raw, quote=False)]
        if teacher_raw:
            details.append(html.escape(teacher_raw, quote=False))
        if room_raw:
            details.append(f"<code>{html.escape(format_room_label(room_raw, lang=lang), quote=False)}</code>")
        lines.append(f"  {' · '.join(details)}")

    lines.append("")
    time_note = {
        "en": "⏰ <i>Confirm exact start time with your teacher or department (official schedule lists only the shift).</i>",
        "zh": "⏰ <i>具体开考时间请向任课教师或教研室确认（官方课表仅标注场次）。</i>",
    }.get(
        lang,
        "⏰ <i>Точное время начала уточняйте у преподавателя или на кафедре (в расписании вуза указана только смена).</i>",
    )
    lines.append(time_note)
    if start_human:
        lines.append(f"💡 <i>С {start_human} обычные пары в боте скроются — останутся только экзамены.</i>")
    if for_broadcast:
        lines.append(f"📌 <i>Перешли расписание в чат {safe_group} кнопкой ниже — одногруппники откроют его в 1 клик.</i>")
    else:
        lines.append(f'🔗 <a href="{EXAM_PAGE_URL}">Источник: voenmeh.ru</a>')

    return "\n".join(lines).strip()


def build_exam_image_context(
    group: str,
    group_entry: dict[str, Any] | None,
    *,
    lang: str = "ru",
) -> dict[str, Any]:
    """Готовит контекст шаблона для рендера карточки экзаменов в выбранной теме."""
    raw_exams = list((group_entry or {}).get("exams") or [])
    items: list[dict[str, str]] = []
    for exam in raw_exams:
        shift_raw = str(exam.get("shift") or "").strip()
        shift_tok = _localize_shift_token(shift_raw, lang)
        if shift_tok:
            time_label = shift_tok if lang == "zh" else shift_tok[:1].upper() + shift_tok[1:]
            shift_label = {"en": "shift", "zh": "场次"}.get(lang, "смена")
        else:
            time_label = {"en": "Exam", "zh": "考试"}.get(lang, "Экзамен")
            shift_label = ""
        weekday = str(exam.get("weekday") or "")
        subject = str(exam.get("subject") or "")
        teacher = str(exam.get("teacher") or "")
        room = str(exam.get("room") or "")
        if lang != "ru":
            weekday = cast(str, transliterate(weekday, lang))
            subject = cast(str, transliterate(subject, lang))
            teacher = cast(str, transliterate(teacher, lang)) if teacher else ""
            room = cast(str, transliterate(room, lang)) if room else ""
        items.append(
            {
                "date_human": format_human_date(exam.get("date_iso"), lang=lang),
                "weekday": weekday,
                "time_label": time_label,
                "shift_label": shift_label,
                "subject": subject,
                "teacher": teacher,
                "room": room,
                "room_display": format_room_label(room, lang=lang),
            }
        )

    show_summary = len(items) % 2 == 1
    total_cards = len(items) + int(show_summary)
    count = len(items)
    if lang == "zh":
        summary_count_label = f"{count} 场考试"
    elif lang == "en":
        summary_count_label = "1 exam" if count == 1 else f"{count} exams"
    else:
        summary_count_label = f"{count} {plural_ru(count, 'экзамен', 'экзамена', 'экзаменов')}"

    start_human = format_human_date((group_entry or {}).get("session_start"), lang=lang)
    end_human = format_human_date((group_entry or {}).get("session_end"), lang=lang)
    session_period_label = f"{start_human} — {end_human}" if start_human and end_human else ""

    return {
        "group": str(group or "").strip().upper(),
        "exams": items,
        "show_summary": show_summary,
        "compact_grid": total_cards <= 2,
        "summary_count_label": summary_count_label,
        "session_period_label": session_period_label,
        "header_title": i18n.get("image_exams_header", lang=lang),
        "session_subtitle": i18n.get("image_exams_session", lang=lang),
        "eyebrow": i18n.get("image_exams_eyebrow", lang=lang),
        "good_luck": i18n.get("image_exams_good_luck", lang=lang),
    }


def build_exam_share_url(group: str, *, lang: str = "ru", username: str | None = None) -> str:
    """Собирает нативную Telegram-ссылку «Поделиться с группой» для расписания экзаменов."""
    deep_link = build_group_deeplink(group, username=username)
    share_text = i18n.get("share_exam_invite_text", lang=lang, group=group)
    query = urlencode({"url": deep_link, "text": share_text})
    return f"https://t.me/share/url?{query}"
