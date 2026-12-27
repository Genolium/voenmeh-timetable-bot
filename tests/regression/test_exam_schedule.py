"""Comprehensive tests for exam schedule parsing, session suppression, themed cards, UI, and broadcast."""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from dramatiq.errors import RateLimitExceeded

from bot.dialogs.admin_menu import (
    _get_exam_redis,
    _pick_exam_sample_group,
    get_exam_broadcast_data,
    on_exam_confirm_send,
    on_exam_refresh,
    on_exam_test_self,
)
from bot.dialogs.constants import DialogDataKeys
from bot.dialogs.schedule_view import (
    _when_show_exams_btn,
    _when_show_session_exams,
    get_schedule_data,
    on_exams_click,
)
from bot.scheduler import (
    evening_broadcast,
    minutely_reminders_checker,
    morning_summary_broadcast,
    update_exam_schedule_job,
)
from bot.tasks import RetryAfter, _deliver_exam_photo, _ensure_exam_card_file, _send_exam_card, send_exam_card_task
from bot.text_formatters import (
    format_schedule_text,
    format_teacher_schedule_text,
    generate_dynamic_header,
    generate_reminder_text,
)
from core.config import MOSCOW_TZ
from core.event_tracker import classify_widget_feature
from core.exam_schedule import (
    build_exam_image_context,
    build_exam_share_url,
    compute_exams_hash,
    extract_exam_xlsx_urls,
    fetch_and_parse_exam_schedules,
    format_days_until,
    format_group_exam_schedule,
    format_human_date,
    format_room_label,
    get_classroom_exams_for_date,
    get_group_last_exam_date,
    get_teacher_exams_for_date,
    is_date_in_session_period,
    load_exam_schedule,
    parse_exam_cell_text,
    parse_xlsx_exam_bytes,
    plural_ru,
    refresh_exam_schedule,
    save_exam_schedule,
)
from core.image_generator import generate_exam_schedule_image
from core.manager import TimetableManager
from core.semester_calendar import resolve_semester_dates
from core.summary_advisor import build_schedule_briefing
from core.user_data import UserDataManager


def _build_minimal_xlsx(
    sheets: list[tuple[str, str]],
    *,
    shared_strings: list[str] | None = None,
    include_workbook: bool = True,
    missing_sheet_target: bool = False,
) -> bytes:
    buf = io.BytesIO()
    main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ws_rel_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
    with zipfile.ZipFile(buf, "w") as zf:
        if shared_strings is not None:
            si_xml = "".join(f"<si><t>{s}</t></si>" for s in shared_strings)
            zf.writestr(
                "xl/sharedStrings.xml",
                f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="{main_ns}">{si_xml}</sst>',
            )
        if include_workbook:
            sh_tags = "".join(
                f'<sheet name="{name}" sheetId="{idx}" r:id="rId{idx}"/>' for idx, (name, _) in enumerate(sheets, 1)
            )
            zf.writestr(
                "xl/workbook.xml",
                f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{main_ns}" xmlns:r="{rel_ns}">'
                f"<sheets>{sh_tags}</sheets></workbook>",
            )
            rel_tags = []
            for idx, _ in enumerate(sheets, 1):
                if missing_sheet_target and idx == 1:
                    target = "worksheets/missing.xml"
                elif idx == 1:
                    target = "worksheets/sheet1.xml"
                else:
                    target = f"/xl/worksheets/sheet{idx}.xml"
                rel_tags.append(f'<Relationship Id="rId{idx}" Type="{ws_rel_type}" Target="{target}"/>')
            zf.writestr(
                "xl/_rels/workbook.xml.rels",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                + "".join(rel_tags)
                + "</Relationships>",
            )
        for idx, (_, xml_body) in enumerate(sheets, 1):
            zf.writestr(
                f"xl/worksheets/sheet{idx}.xml",
                f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="{main_ns}">'
                f"<sheetData>{xml_body}</sheetData></worksheet>",
            )
    return buf.getvalue()


class TestExamParsingHelpers:
    def test_extract_urls_and_parse_cell(self):
        assert extract_exam_xlsx_urls("") == []
        html = (
            '<a href="https://voenmeh.ru/wp-content/uploads/a.xlsx">1</a>'
            '<a href="https://voenmeh.ru/wp-content/uploads/a.xlsx">dup</a>'
            '<a href="https://voenmeh.ru/wp-content/uploads/b.xlsx?v=1">2</a>'
        )
        assert extract_exam_xlsx_urls(html) == [
            "https://voenmeh.ru/wp-content/uploads/a.xlsx",
            "https://voenmeh.ru/wp-content/uploads/b.xlsx?v=1",
        ]

        assert parse_exam_cell_text("") == ("", "", "")
        assert parse_exam_cell_text("ФИЛОСОФИЯ") == ("ФИЛОСОФИЯ", "", "")
        assert parse_exam_cell_text("ФИЗИКА Иванов И.И.  322*") == ("ФИЗИКА", "Иванов И.И.", "322*")
        assert parse_exam_cell_text("БСФ Орлов Н.Ю.; Шишкин А.А. 406") == (
            "БСФ",
            "Орлов Н.Ю., Шишкин А.А.",
            "406",
        )
        # Full first name + trailing room before teacher without second dot (real prod rows)
        assert parse_exam_cell_text("ЭМ ИСП.ЭЛЕМЕНТЫ Чернусь Петр П. 270*(фесто)") == (
            "ЭМ ИСП.ЭЛЕМЕНТЫ",
            "Чернусь Петр П.",
            "270*(фесто)",
        )
        assert parse_exam_cell_text("ЭКЗАМЕН ПО МОДУЛЮ 469* Стукалова А.С") == (
            "ЭКЗАМЕН ПО МОДУЛЮ",
            "Стукалова А.С",
            "469*",
        )
        assert parse_exam_cell_text("ТЕСТ БЕЗ АУД Иванов И.И.") == ("ТЕСТ БЕЗ АУД", "Иванов И.И.", "")

        # format_room_label avoids duplicating prefix on КАБ./ВЦ/БЦ
        assert format_room_label("") == ""
        assert format_room_label("432*", "ru") == "ауд. 432*"
        assert format_room_label("432*", "en") == "rm. 432*"
        assert format_room_label("432*", "zh") == "教室 432*"
        assert format_room_label("КАБ.10", "ru") == "КАБ.10"
        assert format_room_label("ВЦ 282", "ru") == "ВЦ 282"
        assert format_room_label("БЦ", "en") == "БЦ"

    def test_parse_xlsx_exam_bytes_variants(self):
        shared = [
            "ДАТА",
            "СМЕНА",
            "О735Б",
            "ДАТА",
            "28.12.2026 Понедельник",
            "утро",
            "ФИЗИКА Иванов И.И. 322*",
            "вечер",
            "ХИМИЯ Петрова А.А. 201",
            "Е461С",
            "19.01.2027 Вторник",
            "утро",
            "ПРИМЕЧАНИЕ",
            "20.12.2026 Воскресенье",
        ]
        sheet1 = (
            '<row r="1"><c r="BADREF" t="s"><v>0</v></c></row>'
            '<row r="2"><c r="A2" t="s"><v>4</v></c><c r="C2" t="s"><v>6</v></c></row>'
            '<row r="3"><c r="A3" t="s"><v>0</v></c><c r="B3" t="s"><v>1</v></c>'
            '<c r="C3" t="s"><v>2</v></c><c r="D3" t="s"><v>3</v></c><c r="E3" t="s"><v>1</v></c></row>'
            '<row r="4"><c r="A4" t="s"><v>4</v></c><c r="B4" t="s"><v>5</v></c>'
            '<c r="C4" t="s"><v>6</v></c><c r="E4" t="s"><v>5</v></c></row>'
            '<row r="5"><c r="B5" t="s"><v>7</v></c>'
            '<c r="C5" t="inlineStr"><is><t>МАТ. АНАЛИЗ Сидоров В.Г. 101</t></is></c></row>'
            '<row r="6"><c r="A6" t="s"><v>999</v></c><c r="B6" t="n"><v>123</v></c><c r="C6" t="s"><v>5</v></c></row>'
            '<row r="7"><c r="C7"><v></v></c></row>'
        )
        sheet_no_header = '<row r="1"><c r="A1" t="inlineStr"><is><t>Заголовок</t></is></c></row>'
        sheet_no_groups = '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
        sheet_later = (
            '<row r="3"><c r="A3" t="s"><v>0</v></c><c r="B3" t="s"><v>1</v></c>'
            '<c r="C3" t="s"><v>2</v></c><c r="D3" t="s"><v>9</v></c></row>'
            '<row r="4"><c r="A4" t="s"><v>10</v></c><c r="B4" t="s"><v>11</v></c><c r="C4" t="s"><v>8</v></c></row>'
            '<row r="5"><c r="A5" t="inlineStr"><is><t>not-a-date</t></is></c><c r="B5" t="s"><v>11</v></c></row>'
        )
        sheet_early = (
            '<row r="3"><c r="A3" t="s"><v>0</v></c><c r="B3" t="s"><v>1</v></c>'
            '<c r="C3" t="s"><v>2</v></c><c r="D3" t="s"><v>12</v></c></row>'
            '<row r="4"><c r="B4" t="s"><v>5</v></c></row>'
            '<row r="5"><c r="A5" t="s"><v>13</v></c><c r="B5" t="s"><v>5</v></c><c r="C5" t="s"><v>6</v></c></row>'
        )
        raw = _build_minimal_xlsx(
            [
                ("Лист1", sheet1),
                ("EmptyHeader", sheet_no_header),
                ("NoGroups", sheet_no_groups),
                ("Лист4", sheet_later),
                ("ЛистEarly", sheet_early),
            ],
            shared_strings=shared,
        )
        groups, min_iso, max_iso = parse_xlsx_exam_bytes(raw, source_name="test.xlsx")
        assert min_iso == "2026-12-20"
        assert max_iso == "2027-01-19"
        assert len(groups["О735Б"]["exams"]) == 4
        assert groups["О735Б"]["exams"][0]["subject"] == "ФИЗИКА"
        assert groups["О735Б"]["session_start"] == "2026-12-20"
        assert groups["Е461С"]["exams"] == []
        assert groups["Е461С"]["session_start"] == "2027-01-19"

        no_wb = _build_minimal_xlsx([("S1", sheet1)], shared_strings=None, include_workbook=False)
        g_empty, mn, mx = parse_xlsx_exam_bytes(no_wb)
        assert g_empty == {} and mn is None and mx is None

        missing_t = _build_minimal_xlsx([("S1", sheet1)], shared_strings=shared, missing_sheet_target=True)
        g_m, _, _ = parse_xlsx_exam_bytes(missing_t)
        assert g_m == {}


class _FakeResp:
    def __init__(self, status: int, text_data: str = "", bytes_data: bytes = b""):
        self.status = status
        self._text = text_data
        self._bytes = bytes_data

    async def text(self) -> str:
        return self._text

    async def read(self) -> bytes:
        return self._bytes

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeClient:
    def __init__(self, responses: dict[str, _FakeResp | Exception]):
        self.responses = responses
        self.closed = False

    def get(self, url: str, **kwargs):
        res = self.responses[url]
        if isinstance(res, Exception):
            raise res
        return res

    async def close(self):
        self.closed = True


class TestExamFetchCacheAndFormatting:
    @pytest.mark.asyncio
    async def test_fetch_and_parse_variants(self):
        shared = ["ДАТА", "СМЕНА", "О735Б", "28.12.2026 Понедельник", "утро", "ФИЗИКА Иванов И.И. 322*"]
        sheet_xml = (
            '<row r="3"><c r="A3" t="s"><v>0</v></c><c r="B3" t="s"><v>1</v></c><c r="C3" t="s"><v>2</v></c></row>'
            '<row r="4"><c r="A4" t="s"><v>3</v></c><c r="B4" t="s"><v>4</v></c><c r="C4" t="s"><v>5</v></c></row>'
        )
        xlsx1 = _build_minimal_xlsx([("S1", sheet_xml)], shared_strings=shared)

        shared2 = [
            "ДАТА",
            "СМЕНА",
            "О735Б",
            "21.12.2026 Понедельник",
            "утро",
            "ХИМИЯ Петров П.П. 101",
            "25.01.2027 Понедельник",
            "НОВГ1",
        ]
        sheet_xml2 = (
            '<row r="3"><c r="A3" t="s"><v>0</v></c><c r="B3" t="s"><v>1</v></c><c r="C3" t="s"><v>2</v></c></row>'
            '<row r="4"><c r="A4" t="s"><v>3</v></c><c r="B4" t="s"><v>4</v></c><c r="C4" t="s"><v>5</v></c></row>'
            '<row r="5"><c r="A5" t="s"><v>6</v></c></row>'
        )
        sheet_xml2_nodates = '<row r="3"><c r="A3" t="s"><v>0</v></c><c r="B3" t="s"><v>7</v></c></row>'
        xlsx2 = _build_minimal_xlsx(
            [("S1", sheet_xml2), ("S2", sheet_xml2_nodates)],
            shared_strings=shared2,
        )

        page = (
            '<a href="https://voenmeh.ru/1.xlsx">1</a>'
            '<a href="https://voenmeh.ru/fail404.xlsx">2</a>'
            '<a href="https://voenmeh.ru/badzip.xlsx">3</a>'
            '<a href="https://voenmeh.ru/2.xlsx">4</a>'
        )
        client = _FakeClient(
            {
                "https://voenmeh.ru/obrazovanie/exam/": _FakeResp(200, text_data=page),
                "https://voenmeh.ru/1.xlsx": _FakeResp(200, bytes_data=xlsx1),
                "https://voenmeh.ru/fail404.xlsx": _FakeResp(404),
                "https://voenmeh.ru/badzip.xlsx": _FakeResp(200, bytes_data=b"not-a-zip"),
                "https://voenmeh.ru/2.xlsx": _FakeResp(200, bytes_data=xlsx2),
            }
        )
        res = await fetch_and_parse_exam_schedules(session=client)  # type: ignore[arg-type]
        assert res is not None
        assert res["total_groups"] == 2
        assert res["total_exams"] == 2
        assert res["groups"]["О735Б"]["session_start"] == "2026-12-21"
        assert res["groups"]["О735Б"]["session_end"] == "2027-01-25"

        bad_cli = _FakeClient({"https://voenmeh.ru/obrazovanie/exam/": _FakeResp(500)})
        assert await fetch_and_parse_exam_schedules(session=bad_cli) is None  # type: ignore[arg-type]

        empty_cli = _FakeClient({"https://voenmeh.ru/obrazovanie/exam/": _FakeResp(200, text_data="<html></html>")})
        assert await fetch_and_parse_exam_schedules(session=empty_cli) is None  # type: ignore[arg-type]

        empty_xlsx = _build_minimal_xlsx([("S1", '<row r="1"><c r="A1"><v>hi</v></c></row>')])
        assert (
            await fetch_and_parse_exam_schedules(
                session=_FakeClient(  # type: ignore[arg-type]
                    {
                        "https://voenmeh.ru/obrazovanie/exam/": _FakeResp(
                            200, text_data='<a href="https://voenmeh.ru/e.xlsx">e</a>'
                        ),
                        "https://voenmeh.ru/e.xlsx": _FakeResp(200, bytes_data=empty_xlsx),
                    }
                )
            )
            is None
        )

        err_client = _FakeClient({"https://voenmeh.ru/obrazovanie/exam/": RuntimeError("net")})
        with patch("core.exam_schedule.aiohttp.ClientSession", return_value=err_client):
            assert await fetch_and_parse_exam_schedules() is None

    @pytest.mark.asyncio
    async def test_redis_cache_roundtrip_and_errors(self):
        assert await save_exam_schedule(None, {"groups": {}}) is False
        assert await load_exam_schedule(None) is None

        r = AsyncMock()
        r.set = AsyncMock(side_effect=RuntimeError("redis down"))
        assert await save_exam_schedule(r, {"groups": {}}) is False

        r_ok = AsyncMock()
        payload = {"groups": {"О735Б": {"session_start": "2026-12-28", "exams": []}}}
        r_ok.set = AsyncMock(return_value=True)
        assert await save_exam_schedule(r_ok, payload) is True

        r_ok.get = AsyncMock(return_value=MagicMock())
        assert await load_exam_schedule(r_ok) is None

        r_ok.get = AsyncMock(return_value=json.dumps(payload).encode("utf-8"))
        assert await load_exam_schedule(r_ok) == payload

        r_ok.get = AsyncMock(return_value=json.dumps(payload))
        assert await load_exam_schedule(r_ok) == payload
        r_ok.get = AsyncMock(return_value=json.dumps([1, 2, 3]))
        assert await load_exam_schedule(r_ok) is None
        r_ok.get = AsyncMock(side_effect=RuntimeError("boom"))
        assert await load_exam_schedule(r_ok) is None

        with patch("core.exam_schedule.fetch_and_parse_exam_schedules", new=AsyncMock(return_value=payload)):
            assert await refresh_exam_schedule(r_ok) == payload
        with patch("core.exam_schedule.fetch_and_parse_exam_schedules", new=AsyncMock(return_value=None)):
            assert await refresh_exam_schedule(r_ok) is None

    def test_dates_plurals_countdown_hash_and_image_context(self):
        assert plural_ru(1, "день", "дня", "дней") == "день"
        assert plural_ru(2, "день", "дня", "дней") == "дня"
        assert plural_ru(5, "день", "дня", "дней") == "дней"
        assert plural_ru(12, "день", "дня", "дней") == "дней"

        assert format_human_date(None) == ""
        assert format_human_date("bad-iso") == "bad-iso"
        assert format_human_date("2027-01-19", lang="ru") == "19 января"
        assert format_human_date("2027-01-19", lang="en") == "19 Jan"
        assert format_human_date("2027-01-19", lang="zh") == "1月19日"

        assert format_days_until(-1, lang="ru") == "прошёл"
        assert format_days_until(0, lang="ru") == "сегодня!"
        assert format_days_until(1, lang="ru") == "завтра"
        assert format_days_until(2, lang="ru") == "через 2 дня"
        assert format_days_until(-1, lang="en") == "passed"
        assert format_days_until(0, lang="en") == "today!"
        assert format_days_until(1, lang="en") == "tomorrow"
        assert format_days_until(5, lang="en") == "in 5 days"
        assert format_days_until(-1, lang="zh") == "已结束"
        assert format_days_until(0, lang="zh") == "今天！"
        assert format_days_until(1, lang="zh") == "明天"
        assert format_days_until(5, lang="zh") == "5天后"

        h1 = compute_exams_hash({"session_start": "2026-12-28", "exams": [{"subject": "А"}]})
        h2 = compute_exams_hash({"session_start": "2026-12-28", "exams": [{"subject": "Б"}]})
        assert len(h1) == 10 and h1 != h2

        entry_3 = {
            "session_start": "2026-12-28",
            "session_end": "2027-01-30",
            "exams": [
                {
                    "date_iso": "2027-01-19",
                    "date_label": "19.01.2027",
                    "weekday": "Вторник",
                    "shift": "утро",
                    "subject": "ЗИ",
                    "teacher": "Князьков А.В.",
                    "room": "256*",
                },
                {
                    "date_iso": "2027-01-22",
                    "date_label": "22.01.2027",
                    "weekday": "Пятница",
                    "shift": "вечер",
                    "subject": "ПРОЕКТ",
                    "teacher": "",
                    "room": "",
                },
                {
                    "date_iso": "2027-01-26",
                    "date_label": "26.01.2027",
                    "weekday": "Вторник",
                    "shift": "день",
                    "subject": "СЕТИ",
                    "teacher": "Иванов И.И.",
                    "room": "101",
                },
            ],
        }
        ctx_ru3 = build_exam_image_context("О735Б", entry_3, lang="ru")
        assert ctx_ru3["show_summary"] is True
        assert ctx_ru3["compact_grid"] is False
        assert ctx_ru3["summary_count_label"] == "3 экзамена"
        assert ctx_ru3["session_period_label"] == "28 декабря — 30 января"
        assert [(e["time_label"], e["shift_label"]) for e in ctx_ru3["exams"]] == [
            ("Утро", "смена"),
            ("Вечер", "смена"),
            ("День", "смена"),
        ]
        assert ctx_ru3["exams"][0]["room_display"] == "ауд. 256*"
        assert ctx_ru3["exams"][1]["room_display"] == ""
        assert all("10:00" not in e["time_label"] and "14:00" not in e["time_label"] for e in ctx_ru3["exams"])

        ctx_ru_empty_shift = build_exam_image_context(
            "О735Б",
            {"exams": [{**entry_3["exams"][0], "shift": ""}]},
            lang="ru",
        )
        assert ctx_ru_empty_shift["exams"][0]["time_label"] == "Экзамен"
        assert ctx_ru_empty_shift["exams"][0]["shift_label"] == ""

        ctx_en1 = build_exam_image_context(
            "О735Б",
            {"exams": [entry_3["exams"][0]]},
            lang="en",
        )
        assert ctx_en1["summary_count_label"] == "1 exam"
        assert ctx_en1["compact_grid"] is True
        assert ctx_en1["session_period_label"] == ""
        assert ctx_en1["exams"][0]["time_label"] == "Morning"
        assert ctx_en1["exams"][0]["shift_label"] == "shift"

        ctx_en2 = build_exam_image_context(
            "О735Б",
            {"exams": entry_3["exams"]},
            lang="en",
        )
        assert ctx_en2["show_summary"] is True
        assert ctx_en2["summary_count_label"] == "3 exams"
        assert [(e["time_label"], e["shift_label"]) for e in ctx_en2["exams"]] == [
            ("Morning", "shift"),
            ("Evening", "shift"),
            ("Den'", "shift"),
        ]
        ctx_en_pair = build_exam_image_context("О735Б", {"exams": entry_3["exams"][:2]}, lang="en")
        assert ctx_en_pair["show_summary"] is False
        assert ctx_en_pair["summary_count_label"] == "2 exams"

        ctx_zh = build_exam_image_context("О735Б", entry_3, lang="zh")
        assert ctx_zh["summary_count_label"] == "3 场考试"
        assert [(e["time_label"], e["shift_label"]) for e in ctx_zh["exams"]][:2] == [
            ("上午", "场次"),
            ("下午", "场次"),
        ]
        assert ctx_zh["exams"][2]["shift_label"] == "场次"
        ctx_zh_empty = build_exam_image_context(
            "О735Б",
            {"exams": [{**entry_3["exams"][0], "shift": ""}]},
            lang="zh",
        )
        assert ctx_zh_empty["exams"][0]["time_label"] == "考试"
        assert ctx_zh_empty["exams"][0]["shift_label"] == ""

    def test_is_date_in_session_and_formatting(self):
        assert is_date_in_session_period(date(2026, 12, 29), None, "О735Б", date(2027, 2, 9)) == (False, [])
        assert is_date_in_session_period(date(2026, 12, 29), {"groups": "bad"}, "О735Б", date(2027, 2, 9)) == (False, [])
        assert is_date_in_session_period(date(2026, 12, 29), {"groups": {}}, "О735Б", date(2027, 2, 9)) == (False, [])
        assert is_date_in_session_period(
            date(2026, 12, 29), {"groups": {}, "default_session_start": "bad-date"}, "О735Б", date(2027, 2, 9)
        ) == (False, [])

        exam_data = {
            "default_session_start": "2026-12-28",
            "groups": {
                "О735Б": {
                    "session_start": "2026-12-28",
                    "session_end": "2027-01-30",
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "date_label": "19.01.2027",
                            "weekday": "Вторник",
                            "shift": "утро",
                            "subject": "ЗИ",
                            "teacher": "Князьков А.В.",
                            "room": "256*",
                        },
                        {
                            "date_iso": "2027-01-22",
                            "date_label": "22.01.2027",
                            "weekday": "",
                            "shift": "",
                            "subject": "ПРОЕКТ",
                            "teacher": "",
                            "room": "",
                        },
                        {
                            "date_iso": "2027-01-23",
                            "date_label": "23.01.2027",
                            "weekday": "Суббота",
                            "shift": "вечер",
                            "subject": "СЕТИ",
                            "teacher": "",
                            "room": "",
                        },
                        {
                            "date_iso": "2027-01-24",
                            "date_label": "24.01.2027",
                            "weekday": "Воскресенье",
                            "shift": "день",
                            "subject": "ФИЛОСОФИЯ",
                            "teacher": "",
                            "room": "",
                        },
                    ],
                }
            },
        }
        assert is_date_in_session_period(date(2026, 12, 20), exam_data, "О735Б", date(2027, 2, 9)) == (False, [])
        assert is_date_in_session_period(date(2027, 1, 18), exam_data, "О735Б", date(2027, 2, 9)) == (True, [])
        in_sess, lessons = is_date_in_session_period(date(2027, 1, 19), exam_data, "О735Б", date(2027, 2, 9))
        assert in_sess is True and len(lessons) == 1
        assert lessons[0]["start_time_raw"] == ""
        assert lessons[0]["end_time_raw"] == ""
        assert lessons[0]["time"] == "Утренняя смена"
        assert lessons[0]["shift"] == "утро"
        _, empty_shift_lessons = is_date_in_session_period(date(2027, 1, 22), exam_data, "О735Б", date(2027, 2, 9))
        assert empty_shift_lessons[0]["time"] == "Экзамен"
        _, eve_lessons = is_date_in_session_period(date(2027, 1, 23), exam_data, "О735Б", date(2027, 2, 9))
        assert eve_lessons[0]["time"] == "Вечерняя смена"
        _, custom_lessons = is_date_in_session_period(date(2027, 1, 24), exam_data, "О735Б", date(2027, 2, 9))
        assert custom_lessons[0]["time"] == "День"
        assert is_date_in_session_period(date(2027, 1, 10), exam_data, "Е132Б", date(2027, 2, 9)) == (True, [])
        assert is_date_in_session_period(date(2027, 2, 9), exam_data, "О735Б", date(2027, 2, 9)) == (False, [])

        assert "не найдено" in format_group_exam_schedule("О735Б", None)
        entry_o735b = exam_data["groups"]["О735Б"]
        b_text = format_group_exam_schedule("О735Б", entry_o735b, for_broadcast=True, today=date(2027, 1, 19))
        assert "28 декабря — 30 января" in b_text
        assert "сегодня" in b_text
        assert ", утро" in b_text and ", вечер" in b_text
        assert "10:00" not in b_text and "14:00" not in b_text
        assert "Точное время начала уточняйте" in b_text
        assert "Перешли расписание в чат О735Б" in b_text

        tmrw = format_group_exam_schedule("О735Б", entry_o735b, lang="ru", today=date(2027, 1, 18))
        assert "завтра" in tmrw
        fut = format_group_exam_schedule("О735Б", entry_o735b, lang="ru", today=date(2027, 1, 10))
        assert "До ближайшего экзамена" in fut
        past = format_group_exam_schedule("О735Б", entry_o735b, lang="ru", today=date(2027, 2, 1))
        assert "уже прошли" in past

        # en / zh countdown & no-date / invalid-date branch coverage
        for lng in ("en", "zh"):
            txt_today = format_group_exam_schedule("О735Б", entry_o735b, lang=lng, today=date(2027, 1, 19))
            assert "10:00" not in txt_today and "14:00" not in txt_today
            if lng == "en":
                assert ", morning" in txt_today and ", evening" in txt_today
                assert "Confirm exact start time" in txt_today
            else:
                assert ", 上午" in txt_today and ", 下午" in txt_today
                assert "具体开考时间" in txt_today
            format_group_exam_schedule("О735Б", entry_o735b, lang=lng, today=date(2027, 1, 18))
            format_group_exam_schedule("О735Б", entry_o735b, lang=lng, today=date(2027, 1, 10))
            format_group_exam_schedule("О735Б", entry_o735b, lang=lng, today=date(2027, 2, 1))

        no_dates = format_group_exam_schedule(
            "О735Б",
            {
                "session_start": None,
                "session_end": None,
                "exams": [
                    {"date_iso": "bad", "date_label": "01.02", "subject": "X", "teacher": "", "room": ""},
                    {"date_iso": None, "date_label": "02.02", "subject": "Y", "teacher": "", "room": ""},
                ],
            },
            lang="ru",
        )
        assert "01.02" in no_dates and "02.02" in no_dates and "Источник:" in no_dates

        assert build_exam_share_url("О735Б", username="bstu_timetable_bot").startswith("https://t.me/share/url?")
        fall, spring = resolve_semester_dates(date(2027, 1, 15))
        assert fall == date(2026, 9, 1) and spring == date(2027, 2, 8)
        assert classify_widget_feature("show_exams_btn") == "exams"


class TestExamImageRenderAndTasks:
    @pytest.mark.asyncio
    async def test_generate_exam_schedule_image_variants(self, tmp_path):
        entry = {
            "session_start": "2026-12-28",
            "session_end": "2027-01-30",
            "exams": [
                {
                    "date_iso": "2027-01-19",
                    "weekday": "Вторник",
                    "shift": "утро",
                    "subject": "ЗИ",
                    "teacher": "Князьков А.В.",
                    "room": "256*",
                }
            ],
        }
        mock_tpl = MagicMock()
        mock_tpl.render.return_value = "<html>ok</html>"
        out = str(tmp_path / "exam.png")

        with (
            patch("core.image_generator._load_schedule_template", return_value=mock_tpl),
            patch("core.image_generator._get_bg_image_data", return_value=""),
            patch("core.image_generator._render_html_to_png", new=AsyncMock(return_value=True)) as mock_png,
        ):
            assert await generate_exam_schedule_image("О735Б", entry, out, user_theme="orbit", lang="") is True
            assert mock_tpl.render.call_args.kwargs["week_slug"] == "even"
            assert mock_png.await_count == 1

            assert await generate_exam_schedule_image("О735Б", entry, out, user_theme="winter", lang="zh") is True
            assert mock_tpl.render.call_args.kwargs["week_slug"] == "odd"

        with patch("core.image_generator._load_schedule_template", side_effect=RuntimeError("no tpl")):
            assert await generate_exam_schedule_image("О735Б", entry, out) is False

    @pytest.mark.asyncio
    async def test_ensure_exam_card_file_and_delivery_helpers(self, tmp_path):
        entry = {"exams": [{"subject": "ЗИ", "date_iso": "2027-01-19"}]}
        with patch("bot.tasks.MEDIA_PATH", tmp_path):
            gen_dir = tmp_path / "generated"
            gen_dir.mkdir(parents=True, exist_ok=True)

            # Cached non-empty raw file exists -> returns compressed path directly
            cached_raw = gen_dir / "EXAMS_HIT.png"
            cached_raw.write_bytes(b"pngbytes")
            with patch("bot.utils.image_compression.get_telegram_safe_image_path", return_value=str(cached_raw)):
                res = await _ensure_exam_card_file("О735Б", entry, "winter", "ru", "EXAMS_HIT")
                assert res == cached_raw

            # Render failure -> None
            with patch("core.image_generator.generate_exam_schedule_image", new=AsyncMock(return_value=False)):
                res_fail = await _ensure_exam_card_file("О735Б", entry, "winter", "ru", "EXAMS_MISS")
                assert res_fail is None

            # Render creates file -> replaces raw_path and returns safe path
            async def _fake_gen(*, output_path, **kwargs):
                Path(output_path).write_bytes(b"freshpng")
                return True

            with (
                patch("core.image_generator.generate_exam_schedule_image", side_effect=_fake_gen),
                patch("bot.utils.image_compression.get_telegram_safe_image_path", side_effect=lambda p: p),
            ):
                res_ok = await _ensure_exam_card_file("О735Б", entry, "winter", "ru", "EXAMS_FRESH")
                assert res_ok == (gen_dir / "EXAMS_FRESH.png").resolve()

            # Concurrent requests for the same key deduplicate behind per-key lock
            render_calls = 0

            async def _fake_conc_gen(*, output_path, **kwargs):
                nonlocal render_calls
                render_calls += 1
                await asyncio.sleep(0.02)
                Path(output_path).write_bytes(b"dedup_png")
                return True

            with (
                patch("core.image_generator.generate_exam_schedule_image", side_effect=_fake_conc_gen),
                patch("bot.utils.image_compression.get_telegram_safe_image_path", side_effect=lambda p: p),
            ):
                conc_results = await asyncio.gather(
                    _ensure_exam_card_file("О735Б", entry, "winter", "ru", "EXAMS_CONC"),
                    _ensure_exam_card_file("О735Б", entry, "winter", "ru", "EXAMS_CONC"),
                    _ensure_exam_card_file("О735Б", entry, "winter", "ru", "EXAMS_CONC"),
                )
                assert conc_results == [(gen_dir / "EXAMS_CONC.png").resolve()] * 3
                assert render_calls == 1

        # _deliver_exam_photo error handling
        bot = AsyncMock()
        bot.send_photo = AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="fid1")]))
        status, msg = await _deliver_exam_photo(bot, 1, "fid1", {}, "follow", None)
        assert status == "ok" and msg is not None and bot.send_message.await_count == 1
        status_no_fw, _ = await _deliver_exam_photo(bot, 1, "fid1", {}, "", None)
        assert status_no_fw == "ok" and bot.send_message.await_count == 1

        bot.send_photo = AsyncMock(side_effect=TelegramForbiddenError(method=MagicMock(), message="forbidden"))
        with patch("bot.tasks._mark_user_as_blocked", new=AsyncMock()) as m_blk:
            assert (await _deliver_exam_photo(bot, 1, "fid1", {}, "", None))[0] == "blocked"
            m_blk.assert_awaited_once()

        bot.send_photo = AsyncMock(side_effect=TelegramBadRequest(method=MagicMock(), message="chat not found"))
        with patch("bot.tasks._mark_user_as_blocked", new=AsyncMock()) as m_blk:
            assert (await _deliver_exam_photo(bot, 1, "fid1", {}, "", None))[0] == "blocked"
            m_blk.assert_awaited_once()

        bot.send_photo = AsyncMock(side_effect=TelegramBadRequest(method=MagicMock(), message="wrong file_id"))
        assert (await _deliver_exam_photo(bot, 1, "fid1", {}, "", None))[0] == "bad_request"

        bot.send_photo = AsyncMock(side_effect=RetryAfter(method=MagicMock(), message="flood", retry_after=5))
        with pytest.raises(RateLimitExceeded):
            await _deliver_exam_photo(bot, 1, "fid1", {}, "", None)

        bot.send_photo = AsyncMock(side_effect=TimeoutError("read timeout"))
        assert (await _deliver_exam_photo(bot, 1, "fid1", {}, "", None))[0] == "timeout"

        bot.send_photo = AsyncMock(side_effect=RuntimeError("unexpected"))
        with pytest.raises(RuntimeError):
            await _deliver_exam_photo(bot, 1, "fid1", {}, "", None)

    @pytest.mark.asyncio
    async def test_send_exam_card_and_actor(self, tmp_path):
        exam_data = {
            "groups": {
                "О735Б": {
                    "session_start": "2026-12-28",
                    "session_end": "2027-01-30",
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "date_label": "19.01.2027",
                            "weekday": "Вторник",
                            "shift": "утро",
                            "subject": "ЗИ",
                            "teacher": "Князьков А.В.",
                            "room": "256*",
                        }
                    ],
                }
            }
        }
        r = AsyncMock()
        r.aclose = AsyncMock()

        # 1. Missing exams -> early skip
        r.get = AsyncMock(return_value=None)
        with patch("bot.tasks.get_redis_client", return_value=r):
            await _send_exam_card(1, "О735Б")
            r.aclose.assert_awaited_once()

        # 2. Cached file_id HIT
        r.get = AsyncMock(side_effect=[json.dumps(exam_data), "cached_fid"])
        bot = AsyncMock()
        with (
            patch("bot.tasks.get_redis_client", return_value=r),
            patch("bot.tasks.get_worker_bot", new=AsyncMock(return_value=bot)),
            patch("bot.tasks._deliver_exam_photo", new=AsyncMock(return_value=("ok", None))) as mock_deliv,
        ):
            await _send_exam_card(1, "О735Б", user_theme="winter", lang="ru", for_broadcast=True)
            assert mock_deliv.await_args.args[2] == "cached_fid"

        # 3. Cached file_id raises -> fresh render + save file_id (plus custom reply_markup_json + empty aclose fallback)
        r2 = AsyncMock()
        r2.aclose = AsyncMock(side_effect=RuntimeError("close fail"))
        r2.get = AsyncMock(side_effect=[json.dumps(exam_data), RuntimeError("get fid fail")])
        r2.set = AsyncMock(return_value=True)
        img_file = tmp_path / "card.png"
        img_file.write_bytes(b"png")
        markup_json = json.dumps({"inline_keyboard": [[{"text": "Share", "url": "https://t.me/share/url"}]]})
        bot_msg = SimpleNamespace(photo=[SimpleNamespace(file_id="new_fid")])
        with (
            patch("bot.tasks.get_redis_client", return_value=r2),
            patch("bot.tasks.get_worker_bot", new=AsyncMock(return_value=bot)),
            patch("bot.tasks._ensure_exam_card_file", new=AsyncMock(return_value=img_file)),
            patch("bot.tasks._deliver_exam_photo", new=AsyncMock(return_value=("ok", bot_msg))),
        ):
            await _send_exam_card(1, "О735Б", reply_markup_json=markup_json)
            r2.set.assert_awaited_once()

        # 4. Bad cached file_id -> deleted, then fresh upload error & empty photo / r.set failure paths
        r3 = AsyncMock()
        r3.get = AsyncMock(side_effect=[json.dumps(exam_data), "stale_fid"])
        r3.delete = AsyncMock(side_effect=RuntimeError("del fail"))
        r3.set = AsyncMock(side_effect=RuntimeError("set fail"))
        with (
            patch("bot.tasks.get_redis_client", return_value=r3),
            patch("bot.tasks.get_worker_bot", new=AsyncMock(return_value=bot)),
            patch("bot.tasks._ensure_exam_card_file", new=AsyncMock(return_value=img_file)),
            patch(
                "bot.tasks._deliver_exam_photo",
                new=AsyncMock(
                    side_effect=[
                        ("bad_request", RuntimeError("stale")),
                        ("bad_request", RuntimeError("upload bad")),
                    ]
                ),
            ),
        ):
            with pytest.raises(RuntimeError):
                await _send_exam_card(1, "О735Б")

        # Non-shareable group (markup=None), long caption -> followup_text, ok with empty photos / blocked on upload
        r4 = AsyncMock()
        long_data = {
            "groups": {
                "ТЕСТ": {
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "subject": "S" * 1100,
                            "teacher": "",
                            "room": "",
                            "weekday": "",
                            "shift": "",
                        }
                    ]
                }
            }
        }
        r4.get = AsyncMock(side_effect=[json.dumps(long_data), None])
        with (
            patch("bot.tasks.get_redis_client", return_value=r4),
            patch("bot.tasks.get_worker_bot", new=AsyncMock(return_value=bot)),
            patch("core.bot_identity.is_shareable_group", return_value=False),
            patch("bot.tasks._ensure_exam_card_file", new=AsyncMock(return_value=img_file)),
            patch("bot.tasks._deliver_exam_photo", new=AsyncMock(return_value=("ok", SimpleNamespace(photo=[])))) as d4,
        ):
            await _send_exam_card(1, "ТЕСТ")
            assert d4.await_args.args[4] != ""

        r_no_aclose = SimpleNamespace(get=AsyncMock(return_value=None))
        with patch("bot.tasks.get_redis_client", return_value=r_no_aclose):
            await _send_exam_card(1, "О735Б")

        r5 = AsyncMock()
        r5.get = AsyncMock(side_effect=[json.dumps(exam_data), None])
        r5.set = AsyncMock(side_effect=RuntimeError("set fail"))
        with (
            patch("bot.tasks.get_redis_client", return_value=r5),
            patch("bot.tasks.get_worker_bot", new=AsyncMock(return_value=bot)),
            patch("bot.tasks._ensure_exam_card_file", new=AsyncMock(return_value=img_file)),
            patch(
                "bot.tasks._deliver_exam_photo",
                new=AsyncMock(return_value=("ok", SimpleNamespace(photo=[SimpleNamespace(file_id="f9")]))),
            ),
        ):
            await _send_exam_card(1, "О735Б")

        r6 = AsyncMock()
        r6.get = AsyncMock(side_effect=[json.dumps(exam_data), None])
        with (
            patch("bot.tasks.get_redis_client", return_value=r6),
            patch("bot.tasks.get_worker_bot", new=AsyncMock(return_value=bot)),
            patch("bot.tasks._ensure_exam_card_file", new=AsyncMock(return_value=img_file)),
            patch("bot.tasks._deliver_exam_photo", new=AsyncMock(return_value=("blocked", None))),
        ):
            await _send_exam_card(1, "О735Б")

        # 5. Render error -> graceful fallback to text message
        r7 = AsyncMock()
        r7.get = AsyncMock(side_effect=[json.dumps(exam_data), None])
        with (
            patch("bot.tasks.get_redis_client", return_value=r7),
            patch("bot.tasks.get_worker_bot", new=AsyncMock(return_value=bot)),
            patch("bot.tasks._ensure_exam_card_file", side_effect=RuntimeError("chromium boom")),
            patch("bot.tasks._send_message", new=AsyncMock()) as m_txt,
        ):
            await _send_exam_card(1, "О735Б")
            m_txt.assert_awaited_once()

        # Actor wrapper invokes run_async
        with patch("bot.tasks.run_async", side_effect=lambda coro: coro.close()) as m_run:
            send_exam_card_task(1, "О735Б", "winter", "ru", True, None)
            m_run.assert_called_once()


class TestManagerAndSchedulerSession:
    @pytest.mark.asyncio
    async def test_manager_session_suppression_and_cache(self):
        exam_data = {
            "default_session_start": "2026-12-28",
            "groups": {
                "О735Б": {
                    "session_start": "2026-12-28",
                    "session_end": "2027-01-30",
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "date_label": "19.01.2027",
                            "weekday": "Вторник",
                            "shift": "утро",
                            "subject": "ЭКЗАМЕН ЗИ",
                            "teacher": "Князьков А.В.",
                            "room": "256*",
                        }
                    ],
                }
            },
        }
        redis_mock = AsyncMock()
        redis_mock.get = AsyncMock(return_value=json.dumps(exam_data).encode("utf-8"))

        sched_data = {
            "О735Б": {
                "odd": {"Вторник": [{"subject": "ОБЫЧНАЯ ПАРА", "start_time_raw": "09:00"}]},
                "even": {"Вторник": [{"subject": "ОБЫЧНАЯ ПАРА", "start_time_raw": "09:00"}]},
            },
            "__teachers_index__": {
                "Иванов И.И.": [{"day": "Вторник", "week_code": "0", "subject": "ОБЫЧНАЯ ПАРА", "start_time_raw": "09:00"}],
                "Князьков А.В.": [],
            },
        }
        tm = TimetableManager(sched_data, redis_mock)

        normal = await tm.get_schedule_for_day("О735Б", target_date=date(2026, 12, 8))
        assert normal is not None and normal["is_session_period"] is False
        assert normal["lessons"][0]["subject"] == "ОБЫЧНАЯ ПАРА"

        cached_exam = await tm.get_exam_schedule()
        assert cached_exam == exam_data
        assert redis_mock.get.await_count >= 1

        sess_empty = await tm.get_schedule_for_day("О735Б", target_date=date(2027, 1, 12))
        assert sess_empty is not None and sess_empty["is_session_period"] is True and sess_empty["lessons"] == []

        sess_exam = await tm.get_schedule_for_day("О735Б", target_date=date(2027, 1, 19))
        assert sess_exam is not None and sess_exam["is_session_period"] is True
        assert sess_exam["lessons"][0]["subject"] == "ЭКЗАМЕН ЗИ"
        assert sess_exam["lessons"][0]["start_time_raw"] == ""
        assert sess_exam["lessons"][0]["end_time_raw"] == ""
        assert sess_exam["lessons"][0]["time"] == "Утренняя смена"

        t_sess = await tm.get_teacher_schedule("Иванов И.И.", target_date=date(2027, 1, 12))
        assert t_sess is not None and t_sess["is_session_period"] is True and t_sess["lessons"] == []

        t_exam = await tm.get_teacher_schedule("Князьков А.В.", target_date=date(2027, 1, 19))
        assert t_exam is not None and len(t_exam["lessons"]) == 1
        assert t_exam["lessons"][0]["is_exam"] is True
        assert t_exam["lessons"][0]["groups"] == ["О735Б"]
        assert t_exam["lessons"][0]["start_time_raw"] == ""
        assert t_exam["lessons"][0]["time"] == "Утренняя смена"

    @pytest.mark.asyncio
    async def test_scheduler_skips_empty_session_days_and_updates_exams(self):
        udm = AsyncMock()
        rows = [(1, "О735Б", "ru", "student"), (2, "О736Б", "ru", "student")]
        udm.get_users_for_evening_notify = AsyncMock(return_value=rows)
        udm.get_users_for_morning_summary = AsyncMock(return_value=rows)
        udm.async_session_maker = None

        tm = MagicMock()
        tm.redis = None
        exam_lesson = {"subject": "ЭКЗ", "start_time_raw": "10:00", "time": "10:00"}
        tm.get_schedule_for_day = AsyncMock(
            side_effect=[
                {"is_session_period": True, "lessons": [], "error": None},
                {"is_session_period": True, "lessons": [exam_lesson], "error": None},
                {"is_session_period": True, "lessons": [], "error": None},
                {"is_session_period": True, "lessons": [exam_lesson], "error": None},
            ]
        )

        with (
            patch("bot.scheduler._safe_group_chat_rows", new=AsyncMock(return_value=[])),
            patch("bot.scheduler._fetch_window_weather", new=AsyncMock(return_value=None)),
            patch("bot.scheduler.send_message_task") as mock_send,
        ):
            await evening_broadcast(udm, tm)
            await morning_summary_broadcast(udm, tm)
            assert mock_send.send.call_count == 2
            assert mock_send.send.call_args_list[0].args[0] == 2
            assert mock_send.send.call_args_list[1].args[0] == 2

        with patch("bot.scheduler.refresh_exam_schedule", new=AsyncMock(return_value={"total_groups": 5})):
            await update_exam_schedule_job(AsyncMock())
        with patch("bot.scheduler.refresh_exam_schedule", new=AsyncMock(return_value=None)):
            await update_exam_schedule_job(AsyncMock())
        with patch("bot.scheduler.refresh_exam_schedule", new=AsyncMock(side_effect=RuntimeError("err"))):
            await update_exam_schedule_job(AsyncMock())

    @pytest.mark.asyncio
    async def test_exam_reminders_briefing_formatter_and_teacher_grouping(self):
        # 1. get_teacher_exams_for_date edge cases & grouping
        assert get_teacher_exams_for_date(date(2027, 1, 19), None, "Иванов И.И.") == []
        assert get_teacher_exams_for_date(date(2027, 1, 19), {"groups": {}}, "") == []
        assert get_teacher_exams_for_date(date(2027, 1, 19), {"groups": "bad"}, "Иванов И.И.") == []

        teacher_exam_data = {
            "groups": {
                "О736Б": {
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "shift": "утро",
                            "subject": "БСФ",
                            "teacher": "Орлов Н.Ю.; Шишкин А.А.",
                            "room": "406",
                        },
                        {
                            "date_iso": "2027-01-15",
                            "shift": "утро",
                            "subject": "ДРУГОЙ ДЕНЬ",
                            "teacher": "Шишкин А.А.",
                            "room": "101",
                        },
                        {
                            "date_iso": "2027-01-19",
                            "shift": "утро",
                            "subject": "ЧУЖОЙ ЭКЗ",
                            "teacher": "Петров П.П.",
                            "room": "202",
                        },
                    ]
                },
                "О735Б": {
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "shift": "утро",
                            "subject": "БСФ",
                            "teacher": "Орлов Н.Ю.; Шишкин А.А.",
                            "room": "406",
                        },
                        {
                            "date_iso": "2027-01-19",
                            "shift": "утро",
                            "subject": "БСФ",
                            "teacher": "Орлов Н.Ю.; Шишкин А.А.",
                            "room": "406",
                        },
                    ]
                },
            }
        }
        # Classroom exams lookup & strict * distinction
        assert get_classroom_exams_for_date(date(2027, 1, 19), None, "ВЦ 371") == []
        assert get_classroom_exams_for_date(date(2027, 1, 19), {"groups": {}}, "") == []
        assert get_classroom_exams_for_date(date(2027, 1, 19), {"groups": "bad"}, "ВЦ 371") == []
        room_exam_data = {
            "groups": {
                "О736Б": {
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "shift": "вечер",
                            "subject": "БД",
                            "teacher": "Петров П.П.",
                            "room": "ВЦ 371",
                        },
                        {
                            "date_iso": "2027-01-19",
                            "shift": "утро",
                            "subject": "СЕТИ",
                            "teacher": "Иванов И.И.",
                            "room": "ВЦ 371*; 406",
                        },
                        {
                            "date_iso": "2027-01-15",
                            "shift": "утро",
                            "subject": "ДРУГОЙ ДЕНЬ",
                            "teacher": "Иванов И.И.",
                            "room": "ВЦ 371",
                        },
                        {
                            "date_iso": "2027-01-19",
                            "shift": "утро",
                            "subject": "ПУСТАЯ АУД",
                            "teacher": "Сидоров С.С.",
                            "room": "",
                        },
                    ]
                },
                "О735Б": {
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "shift": "вечер",
                            "subject": "БД",
                            "teacher": "Петров П.П.",
                            "room": "ВЦ 371",
                        },
                        {
                            "date_iso": "2027-01-19",
                            "shift": "вечер",
                            "subject": "БД",
                            "teacher": "Петров П.П.",
                            "room": "ВЦ 371",
                        },
                    ]
                },
            }
        }
        r_plain = get_classroom_exams_for_date(date(2027, 1, 19), room_exam_data, "ВЦ 371")
        assert len(r_plain) == 1 and r_plain[0]["groups"] == ["О735Б", "О736Б"]
        r_star = get_classroom_exams_for_date(date(2027, 1, 19), room_exam_data, "ВЦ 371*")
        assert len(r_star) == 1 and r_star[0]["subject"] == "СЕТИ"
        assert get_classroom_exams_for_date(date(2027, 1, 19), room_exam_data, "999") == []

        # get_group_last_exam_date edge cases
        assert get_group_last_exam_date(None, "О735Б") is None
        assert get_group_last_exam_date({"groups": "bad"}, "О735Б") is None
        assert get_group_last_exam_date({"groups": {}}, "") is None
        assert get_group_last_exam_date(room_exam_data, "О736Б") == date(2027, 1, 19)
        assert get_group_last_exam_date(room_exam_data, "MISSING") is None

        # TimetableManager classroom session/vacation + И437С gap between Jan 25 & Jan 28 exams
        i437_exam_data = {
            "default_session_start": "2026-12-28",
            "groups": {
                "И437С": {
                    "session_start": "2026-12-28",
                    "session_end": "2027-01-28",
                    "exams": [
                        {
                            "date_iso": "2027-01-25",
                            "shift": "утро",
                            "subject": "СТАТ. РАДИОТЕХН",
                            "teacher": "А А.А.",
                            "room": "322*",
                        },
                        {
                            "date_iso": "2027-01-28",
                            "shift": "утро",
                            "subject": "ВЫЧ.УСТР.И СИСТ",
                            "teacher": "Б Б.Б.",
                            "room": "322*",
                        },
                    ],
                }
            },
        }
        r_i437 = AsyncMock()
        r_i437.get = AsyncMock(return_value=json.dumps(i437_exam_data).encode("utf-8"))
        tm_i437 = TimetableManager(
            {
                "И437С": {"odd": {"Вторник": [{"subject": "СТАРАЯ ПАРА"}]}, "even": {}},
                "__classrooms_index__": {
                    "322*": [{"day": "Понедельник", "week_code": "0", "subject": "ОСЕНЬ", "start_time_raw": "09:00"}]
                },
            },
            r_i437,
        )
        mid_gap = await tm_i437.get_schedule_for_day("И437С", target_date=date(2027, 1, 26))
        assert mid_gap is not None and mid_gap["is_session_period"] is True and mid_gap["is_vacation_period"] is False
        cls_exam = await tm_i437.get_classroom_schedule("322*", target_date=date(2027, 1, 25))
        assert cls_exam is not None and cls_exam["is_session_period"] is True
        assert [x["subject"] for x in cls_exam["lessons"]] == ["СТАТ. РАДИОТЕХН"]
        cls_vac = await tm_i437.get_classroom_schedule("322*", target_date=date(2027, 2, 1))
        assert cls_vac is not None and cls_vac["is_vacation_period"] is True and cls_vac["lessons"] == []

        from bot.text_formatters import format_classroom_schedule_text

        cls_txt = format_classroom_schedule_text(cls_exam, lang="ru")
        assert "Утренняя смена" in cls_txt and "Точное время начала уточняйте" in cls_txt

        t_exams = get_teacher_exams_for_date(date(2027, 1, 19), teacher_exam_data, "Шишкин А.А.")
        assert len(t_exams) == 1
        assert t_exams[0]["groups"] == ["О735Б", "О736Б"]
        assert t_exams[0]["start_time_raw"] == ""
        assert t_exams[0]["end_time_raw"] == ""
        assert t_exams[0]["time"] == "Утренняя смена"

        # Sorting puts morning before evening when a teacher has both shifts on one day
        both_shifts_data = {
            "groups": {
                "О735Б": {
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "shift": "вечер",
                            "subject": "АЛГЕБРА",
                            "teacher": "Шишкин А.А.",
                            "room": "101",
                        },
                        {
                            "date_iso": "2027-01-19",
                            "shift": "утро",
                            "subject": "ЯДЕРКА",
                            "teacher": "Шишкин А.А.",
                            "room": "102",
                        },
                    ]
                }
            }
        }
        t_sorted = get_teacher_exams_for_date(date(2027, 1, 19), both_shifts_data, "Шишкин А.А.")
        assert [item["shift"] for item in t_sorted] == ["утро", "вечер"]

        # 2. build_schedule_briefing for exam days across locales & roles
        ex1 = {"is_exam": True, "start_time_raw": "10:00", "end_time_raw": "13:00"}
        ex2 = {"is_exam": True, "start_time_raw": "14:00", "end_time_raw": "17:00"}
        ex_no_t = {"is_exam": True, "start_time_raw": "", "end_time_raw": ""}
        ex_morn = {"is_exam": True, "start_time_raw": "", "end_time_raw": "", "shift": "утро"}
        ex_eve = {"is_exam": True, "start_time_raw": "", "end_time_raw": "", "shift": "вечер"}
        assert "1 экзамен" in build_schedule_briefing([ex1], user_type="student", lang="ru")
        assert "ни пуха ни пера" in build_schedule_briefing([ex1, ex2], user_type="student", lang="ru")
        assert "5 экзаменов" in build_schedule_briefing([ex1] * 5, user_type="teacher", lang="ru")
        assert "начало" not in build_schedule_briefing([ex_no_t], user_type="teacher", lang="ru")
        ru_morn = build_schedule_briefing([ex_morn], user_type="student", lang="ru")
        assert "смена: утро" in ru_morn and "10:00" not in ru_morn and "начало в" not in ru_morn
        ru_dup = build_schedule_briefing([ex_morn, ex_morn], user_type="student", lang="ru")
        assert "смена: утро" in ru_dup
        ru_mixed = build_schedule_briefing([ex_morn, ex_eve], user_type="student", lang="ru")
        assert "смены: утро, вечер" in ru_mixed
        assert "1 exam" in build_schedule_briefing([ex1], user_type="student", lang="en")
        assert "2 exams" in build_schedule_briefing([ex1, ex2], user_type="teacher", lang="en")
        assert "starts at" not in build_schedule_briefing([ex_no_t], user_type="teacher", lang="en")
        assert "morning shift" in build_schedule_briefing([ex_morn], user_type="student", lang="en")
        assert "morning, evening shift" in build_schedule_briefing([ex_morn, ex_eve], user_type="teacher", lang="en")
        assert "1 场考试" in build_schedule_briefing([ex1], user_type="student", lang="zh")
        assert "开始" not in build_schedule_briefing([ex_no_t], user_type="teacher", lang="zh")
        assert "上午场" in build_schedule_briefing([ex_morn], user_type="student", lang="zh")
        assert "上午、下午场" in build_schedule_briefing([ex_morn, ex_eve], user_type="teacher", lang="zh")

        # format_schedule_text & format_teacher_schedule_text with shift-only exams (no fake times)
        shift_lessons = [
            {
                "subject": "ЭКОНОМИКА",
                "type": "Экзамен",
                "time": "Утренняя смена",
                "start_time_raw": "",
                "end_time_raw": "",
                "shift": "утро",
                "room": "432*",
                "teachers": "Бондарева А.И.",
                "groups": ["А441С"],
                "is_exam": True,
            },
            {
                "subject": "СЕТИ",
                "type": "Экзамен",
                "time": "Вечерняя смена",
                "start_time_raw": "",
                "end_time_raw": "",
                "shift": "вечер",
                "room": "101",
                "teachers": "Иванов И.И.",
                "groups": ["А441С"],
                "is_exam": True,
            },
            {
                "subject": "ФИЛОСОФИЯ",
                "type": "Экзамен",
                "time": "День",
                "start_time_raw": "",
                "end_time_raw": "",
                "shift": "день",
                "room": "",
                "teachers": "",
                "groups": ["А441С"],
                "is_exam": True,
            },
        ]
        day_info_base = {
            "group": "А441С",
            "teacher": "Бондарева А.И.",
            "date": date(2026, 12, 28),
            "week_name": "Четная",
            "week_number": 18,
            "lessons": shift_lessons,
        }
        st_ru = format_schedule_text(day_info_base, lang="ru")
        assert "Утренняя смена" in st_ru and "Вечерняя смена" in st_ru and "День" in st_ru
        assert "Точное время начала уточняйте" in st_ru and "10:00" not in st_ru and "14:00" not in st_ru
        st_en = format_schedule_text(day_info_base, lang="en")
        assert "Morning shift" in st_en and "Evening shift" in st_en and "Confirm exact start time" in st_en
        st_zh = format_schedule_text(day_info_base, lang="zh")
        assert "上午场" in st_zh and "下午场" in st_zh and "具体开考时间" in st_zh
        tt_ru = format_teacher_schedule_text(day_info_base, lang="ru")
        assert "Утренняя смена" in tt_ru and "Точное время начала уточняйте" in tt_ru and "10:00" not in tt_ru

        # 3. generate_reminder_text with reminder_type="exam"
        lesson_ex = {
            "subject": "ФИЗИКА",
            "type": "Экзамен",
            "time": "10:00 (утро)",
            "start_time_raw": "10:00",
            "end_time_raw": "13:00",
            "room": "322*",
            "teachers": "Иванов И.И.",
            "is_exam": True,
        }
        with patch("bot.text_formatters.random.choice", side_effect=lambda seq: seq[0]):
            txt_ru = generate_reminder_text(lesson_ex, "exam", None, reminder_time_minutes=20, lang="ru")
            assert txt_ru is not None and "20 минут" in txt_ru and "ФИЗИКА" in txt_ru
        with patch("bot.text_formatters.random.choice", side_effect=lambda seq: seq[-1]):
            txt_no_min = generate_reminder_text(lesson_ex, "exam", None, reminder_time_minutes=20, lang="ru")
            assert txt_no_min is not None and "ни пуха ни пера" in txt_no_min
        with patch(
            "bot.text_formatters.i18n.get",
            side_effect=["bad-non-list", "🎓 <b>{text}</b>\n\n", "<i>с {teachers}</i>", ""],
        ):
            txt_fb = generate_reminder_text(lesson_ex, "exam", None, reminder_time_minutes=15, lang="ru")
            assert txt_fb is not None and "15 minutes" in txt_fb

        # generate_dynamic_header works cleanly on an exam day
        fixed_now = MOSCOW_TZ.localize(datetime(2027, 1, 19, 9, 40, 0))

        class _FakeDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now if tz is None else fixed_now.astimezone(tz)

        with patch("bot.text_formatters.datetime", _FakeDT):
            hdr, bar = generate_dynamic_header([lesson_ex], date(2027, 1, 19), lang="ru")
            assert "10:00" in hdr and "0/1" in bar

        # Shift-only exam returns ("", "") cleanly without logging errors
        with (
            patch("bot.text_formatters.datetime", _FakeDT),
            patch("bot.text_formatters.logging") as mock_log,
        ):
            hdr_shift, bar_shift = generate_dynamic_header(shift_lessons, date(2027, 1, 19), lang="ru")
            assert (hdr_shift, bar_shift) == ("", "")
            mock_log.error.assert_not_called()

        # 4. minutely_reminders_checker dispatches "exam" reminders at 09:40 & skips invalid-time exams
        udm = AsyncMock()
        udm.get_users_for_lesson_reminders_with_type = AsyncMock(
            return_value=[(101, "О735Б", 20, "ru", "student"), (202, "Иванов И.И.", 20, "ru", "teacher")]
        )
        tm = MagicMock()
        tm.get_schedule_for_day = AsyncMock(
            return_value={
                "error": None,
                "lessons": [
                    {"subject": "БЕЗ ВРЕМЕНИ", "start_time_raw": "", "is_exam": True},
                    lesson_ex,
                    {
                        "subject": "ВЕЧЕРНИЙ ЭКЗ",
                        "time": "14:00 (вечер)",
                        "start_time_raw": "14:00",
                        "end_time_raw": "17:00",
                        "is_exam": True,
                    },
                ],
            }
        )
        tm.get_teacher_schedule = AsyncMock(return_value={"error": None, "lessons": [lesson_ex]})

        with (
            patch("bot.scheduler._safe_group_chat_rows", new=AsyncMock(return_value=[])),
            patch("bot.scheduler.datetime", _FakeDT),
            patch("bot.scheduler.send_lesson_reminder_task") as mock_rem,
        ):
            await minutely_reminders_checker(udm, tm)
            assert mock_rem.send.call_count == 2
            assert all(c.args[2] == "exam" for c in mock_rem.send.call_args_list)

        # End-to-end: is_date_in_session_period emits shift-only exams -> NO false 09:40 reminder
        session_exam_data = {
            "default_session_start": "2026-12-28",
            "groups": {
                "А441С": {
                    "session_start": "2026-12-28",
                    "session_end": "2027-01-30",
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "shift": "утро",
                            "subject": "ЭКОНОМИКА",
                            "teacher": "Бондарева А.И.",
                            "room": "432*",
                        }
                    ],
                }
            },
        }
        _, real_exam_lessons = is_date_in_session_period(date(2027, 1, 19), session_exam_data, "А441С", date(2027, 2, 8))
        udm_only_bad = AsyncMock()
        udm_only_bad.get_users_for_lesson_reminders_with_type = AsyncMock(return_value=[(101, "А441С", 20, "ru", "student")])
        tm.get_schedule_for_day = AsyncMock(return_value={"error": None, "lessons": real_exam_lessons})
        with (
            patch("bot.scheduler._safe_group_chat_rows", new=AsyncMock(return_value=[])),
            patch("bot.scheduler.datetime", _FakeDT),
            patch("bot.scheduler.send_lesson_reminder_task") as mock_rem2,
        ):
            await minutely_reminders_checker(udm_only_bad, tm)
            mock_rem2.send.assert_not_called()


class TestDialogsUserDataAndBroadcast:
    @pytest.mark.asyncio
    async def test_alive_students_query(self):
        udm = UserDataManager(db_url="sqlite+aiosqlite:///:memory:")
        await udm.init_db()
        try:
            await udm.register_user(1, "s1")
            await udm.set_user_group(1, "О735Б")
            await udm.set_user_theme(1, "winter")
            await udm.register_user(2, "t1")
            await udm.set_user_group(2, "Иванов И.И.")
            await udm.set_user_type(2, "teacher")
            await udm.register_user(3, "b1")
            await udm.set_user_group(3, "А164Б")
            await udm.set_user_blocked(3, True)
            await udm.register_user(4, "nogrp")

            rows = await udm.get_alive_students_with_group_theme_lang()
            assert rows == [(1, "О735Б", "winter", "ru")]
        finally:
            await udm.close()

    @pytest.mark.asyncio
    async def test_schedule_view_exams_button_and_session_caption(self):
        assert _when_show_exams_btn({"show_exams_btn": True}, None, None) is True
        assert _when_show_session_exams({"show_session_exams": True}, None, None) is True

        exam_data = {
            "groups": {
                "О735Б": {
                    "session_start": "2026-12-28",
                    "session_end": "2027-01-30",
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "date_label": "19.01.2027",
                            "weekday": "Вторник",
                            "shift": "утро",
                            "subject": "ЗИ",
                            "teacher": "",
                            "room": "",
                        }
                    ],
                }
            }
        }
        udm = AsyncMock()
        udm.get_user_language = AsyncMock(return_value="ru")
        udm.get_user_group = AsyncMock(return_value="О735Б")
        udm.get_user_type = AsyncMock(return_value="student")
        udm.get_user_theme = AsyncMock(return_value="orbit")

        tm = MagicMock()
        tm._schedules = {"О735Б": {}}
        tm.get_exam_schedule = AsyncMock(return_value=exam_data)
        tm.get_schedule_for_day = AsyncMock(
            return_value={
                "date": date(2027, 1, 12),
                "week_name": "Нечетная",
                "week_number": 20,
                "is_session_period": True,
                "lessons": [],
            }
        )
        cb = AsyncMock()
        cb.from_user = SimpleNamespace(id=10)
        cb.message = AsyncMock()
        dm = MagicMock()
        dm.current_context.return_value = SimpleNamespace(
            dialog_data={DialogDataKeys.GROUP: "О735Б", DialogDataKeys.CURRENT_DATE_ISO: "2027-01-12"}
        )
        dm.middleware_data = {"manager": tm, "user_data_manager": udm}
        dm.event = SimpleNamespace(from_user=SimpleNamespace(id=10))
        dm.start_data = None

        sched_ctx = await get_schedule_data(dm)
        assert sched_ctx["show_session_exams"] is True
        assert "экзаменационная сессия" in sched_ctx["empty_caption"]

        with patch("bot.tasks.send_exam_card_task") as mock_card_task:
            await on_exams_click(cb, MagicMock(), dm)
            mock_card_task.send.assert_called_once()
            assert mock_card_task.send.call_args.args[:4] == (10, "О735Б", "orbit", "ru")

        # Found exams, but no user_id -> text fallback
        cb_anon = AsyncMock()
        cb_anon.from_user = None
        cb_anon.message = AsyncMock()
        dm_anon = MagicMock()
        dm_anon.current_context.return_value = SimpleNamespace(dialog_data={DialogDataKeys.GROUP: "О735Б"})
        dm_anon.middleware_data = {"manager": tm, "user_data_manager": udm}
        await on_exams_click(cb_anon, MagicMock(), dm_anon)
        assert "Расписание экзаменов — О735Б" in cb_anon.message.answer.await_args.args[0]

        # Not found / missing manager
        cb2 = AsyncMock()
        cb2.from_user = None
        cb2.message = AsyncMock()
        dm2 = MagicMock()
        dm2.current_context.return_value = SimpleNamespace(dialog_data={DialogDataKeys.GROUP: "Е132Б"})
        dm2.middleware_data = {}
        await on_exams_click(cb2, MagicMock(), dm2)
        assert "пока не найдено" in cb2.message.answer.await_args.args[0]

    @pytest.mark.asyncio
    async def test_admin_exam_broadcast_flow(self):
        exam_data = {
            "total_groups": 1,
            "total_exams": 1,
            "default_session_start": "2026-12-28",
            "updated_at": "2026-12-06T22:00:00",
            "groups": {
                "О735Б": {
                    "session_start": "2026-12-28",
                    "session_end": "2027-01-30",
                    "exams": [
                        {
                            "date_iso": "2027-01-19",
                            "date_label": "19.01.2027",
                            "weekday": "Вторник",
                            "shift": "утро",
                            "subject": "ЗИ",
                            "teacher": "",
                            "room": "",
                        }
                    ],
                },
                "EMPTY": {"session_start": "2026-12-28", "exams": []},
            },
        }
        assert _pick_exam_sample_group(exam_data, "NOPE") == "О735Б"
        assert _pick_exam_sample_group({"groups": {"А164Б": {"exams": [{"subject": "X"}]}}}, None) == "А164Б"
        assert _pick_exam_sample_group({"groups": {}}, None) is None

        udm_r = AsyncMock()
        udm_r._get_redis_client = AsyncMock(return_value="r_udm")
        assert await _get_exam_redis(MagicMock(middleware_data={"redis_client": "r_direct"})) == "r_direct"
        assert await _get_exam_redis(MagicMock(middleware_data={"user_data_manager": udm_r})) == "r_udm"
        assert await _get_exam_redis(MagicMock(middleware_data={})) is None

        r_empty = AsyncMock()
        r_empty.get = AsyncMock(return_value=None)
        udm = AsyncMock()
        udm.get_alive_students_with_group_theme_lang = AsyncMock(
            return_value=[(1, "О735Б", "winter", "ru"), (2, "NOPE", "dark", "en")]
        )
        udm.get_user_group = AsyncMock(return_value="О735Б")
        udm.get_user_theme = AsyncMock(return_value="winter")
        udm.get_user_language = AsyncMock(return_value="ru")
        mgr = MagicMock()
        mgr.middleware_data = {
            "redis_client": r_empty,
            "user_data_manager": udm,
            "bot": AsyncMock(),
            "manager": SimpleNamespace(_exam_schedule_cache="old"),
        }
        mgr.switch_to = AsyncMock()

        res_empty = await get_exam_broadcast_data(mgr)
        assert res_empty["has_exam_data"] is False

        cb = AsyncMock()
        cb.from_user = SimpleNamespace(id=999)
        cb.message = AsyncMock()
        await on_exam_test_self(cb, MagicMock(), mgr)
        cb.answer.assert_awaited()
        await on_exam_confirm_send(cb, MagicMock(), mgr)

        with patch("bot.dialogs.admin_menu.refresh_exam_schedule", new=AsyncMock(return_value=None)):
            await on_exam_refresh(cb, MagicMock(), mgr)
            assert "Не удалось" in cb.message.answer.await_args.args[0]
        with patch("bot.dialogs.admin_menu.refresh_exam_schedule", new=AsyncMock(return_value=exam_data)):
            await on_exam_refresh(cb, MagicMock(), mgr)
            assert "обновлено" in cb.message.answer.await_args.args[0]
            assert mgr.middleware_data["manager"]._exam_schedule_cache is None

        mgr_no_tm = MagicMock(middleware_data={"redis_client": r_empty})
        with patch("bot.dialogs.admin_menu.refresh_exam_schedule", new=AsyncMock(return_value=exam_data)):
            await on_exam_refresh(cb, MagicMock(), mgr_no_tm)

        r_full = AsyncMock()
        r_full.get = AsyncMock(return_value=json.dumps(exam_data))
        res_no_udm = await get_exam_broadcast_data(MagicMock(middleware_data={"redis_client": r_full}))
        assert res_no_udm["matched_count"] == 0
        mgr.middleware_data["redis_client"] = r_full
        res_full = await get_exam_broadcast_data(mgr)
        assert res_full["has_exam_data"] is True and res_full["matched_count"] == 1
        assert "уник. картинок под темы" in res_full["exam_status_text"]

        with patch("bot.dialogs.admin_menu.send_exam_card_task") as mock_task:
            await on_exam_test_self(cb, MagicMock(), mgr)
            assert mock_task.send.call_count == 1
            assert mock_task.send.call_args.args[:4] == (999, "О735Б", "winter", "ru")

        r_no_exams = AsyncMock()
        r_no_exams.get = AsyncMock(return_value=json.dumps({"groups": {"EMPTY": {"exams": []}}}))
        mgr.middleware_data["redis_client"] = r_no_exams
        await on_exam_test_self(cb, MagicMock(), mgr)
        mgr.middleware_data["redis_client"] = r_full
        no_ex_mgr = MagicMock(middleware_data={"redis_client": r_no_exams, "user_data_manager": udm})
        await on_exam_confirm_send(cb, MagicMock(), no_ex_mgr)

        udm.get_alive_students_with_group_theme_lang = AsyncMock(
            return_value=[(i + 1, "О735Б", "winter" if i % 2 == 0 else "orbit", "ru") for i in range(51)]
        )
        with patch("bot.dialogs.admin_menu.send_exam_card_task") as mock_task:
            await on_exam_confirm_send(cb, MagicMock(), mgr)
            await asyncio.sleep(0.05)
            assert mock_task.send.call_count == 51
            mgr.middleware_data["bot"].send_message.assert_awaited()

        with patch("bot.dialogs.admin_menu.send_exam_card_task") as mock_task:
            mock_task.send.side_effect = RuntimeError("rabbit down")
            await on_exam_confirm_send(cb, MagicMock(), mgr)
            await asyncio.sleep(0.05)
            assert "Ошибка рассылки экзаменов" in mgr.middleware_data["bot"].send_message.await_args.args[1]
