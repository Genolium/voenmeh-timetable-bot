"""Zero-UI умный поиск из любого текстового сообщения в личке (группа, аудитория, преподаватель)."""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from aiogram import F, Router
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.text_formatters import (
    format_classroom_schedule_text,
    format_schedule_text,
    format_teacher_schedule_text,
)
from core.bot_identity import build_group_share_url, build_teacher_share_url, is_shareable_group
from core.config import MOSCOW_TZ
from core.event_tracker import track_event
from core.i18n import i18n
from core.manager import TimetableManager
from core.text_utils import normalize_classroom_query, normalize_group_name, transliterate_failed_search
from core.user_data import UserDataManager

logger = logging.getLogger(__name__)

smart_search_router = Router(name="smart_search_router")

_ROOM_PATTERN = re.compile(
    r"^(?:(?:аудитория|ауд\.?|кабинет|каб\.?|лаб\.?|улк|гк|ск|тмп)\s*[-№#.]?\s*)?\d{2,4}\s*[*а-яёa-z]{0,2}$",
    re.IGNORECASE,
)


def resolve_smart_query(raw_text: str, manager: TimetableManager) -> tuple[str, list[str]] | None:
    """Классифицирует свободный ввод пользователя: group | classroom | teacher."""
    clean = (raw_text or "").strip()
    if len(clean) < 2 or len(clean) > 64 or clean.startswith("/"):
        return None

    schedules = getattr(manager, "_schedules", None)
    if isinstance(schedules, dict) and any(ch.isdigit() for ch in clean):
        norm_group = normalize_group_name(clean)
        if norm_group and norm_group in schedules and not norm_group.startswith("__"):
            return "group", [norm_group]

    if _ROOM_PATTERN.fullmatch(clean):
        rooms = manager.find_classrooms(clean)
        if rooms:
            norm_clean = normalize_classroom_query(clean)
            exact = next((r for r in rooms if r.upper() == clean.upper()), None)
            if not exact:
                norm_exact = [r for r in rooms if normalize_classroom_query(r) == norm_clean]
                if len(norm_exact) == 1:
                    exact = norm_exact[0]
            if exact:
                return "classroom", [exact]
            if len(rooms) == 1:
                return "classroom", [rooms[0]]

    if not any(ch.isdigit() for ch in clean):
        teachers = manager.find_teachers(clean)
        if not teachers and clean.isascii():
            teachers = manager.find_teachers(transliterate_failed_search(clean))
        if not teachers and len(clean) >= 4:
            teachers = manager.find_teachers_fuzzy(clean, limit=5, score_cutoff=74)
        if teachers:
            return "teacher", teachers[:5]

    return None


@smart_search_router.message(F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def on_smart_chat_search(
    message: Message,
    manager: TimetableManager | None = None,
    user_data_manager: UserDataManager | None = None,
    **data: Any,
) -> None:
    """Отвечает на быстрый ввод номера группы, аудитории или фамилии преподавателя прямо в чат."""
    if manager is None or not message.text:
        return

    resolved = resolve_smart_query(message.text, manager)
    if resolved is None:
        return

    kind, matches = resolved
    user_id = message.from_user.id if message.from_user else None
    lang = "ru"
    if user_data_manager and user_id:
        try:
            lang = await user_data_manager.get_user_language(user_id) or "ru"
        except Exception:
            lang = "ru"

    track_event(
        {"manager": manager, "user_data_manager": user_data_manager, **data},
        user_id,
        "domain",
        "search",
        "smart_chat_search",
        {"search_type": kind, "found": True, "results": len(matches)},
    )

    today = datetime.now(MOSCOW_TZ).date()
    target = matches[0]
    if kind == "group":
        info = await manager.get_schedule_for_day(target, today)
        text = format_schedule_text(info or {}, lang=lang)
        kb = (
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=i18n.get("btn_share_group", lang=lang), url=build_group_share_url(target, lang=lang)
                        ),
                        InlineKeyboardButton(text=i18n.get("btn_send_to_chat", lang=lang), switch_inline_query=target),
                    ]
                ]
            )
            if is_shareable_group(target)
            else None
        )
        await message.answer(text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=kb)
        return

    if kind == "classroom":
        info = await manager.get_classroom_schedule(target, today)
        await message.answer(
            format_classroom_schedule_text(info or {}, lang=lang),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    if len(matches) == 1:
        info = await manager.get_teacher_schedule(target, today)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=i18n.get("btn_share_teacher", lang=lang),
                        url=build_teacher_share_url(target, lang=lang),
                    ),
                    InlineKeyboardButton(text=i18n.get("btn_send_to_chat", lang=lang), switch_inline_query=target),
                ]
            ]
        )
        await message.answer(
            format_teacher_schedule_text(info or {}, lang=lang),
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=kb,
        )
        return

    list_lines = "\n".join(f"• <b>{name}</b>" for name in matches)
    rows = [[InlineKeyboardButton(text=f"🧑‍🏫 {name}", switch_inline_query_current_chat=name)] for name in matches[:3]]
    await message.answer(
        f"{i18n.get('smart_search_multiple_teachers', lang=lang)}\n\n{list_lines}",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
