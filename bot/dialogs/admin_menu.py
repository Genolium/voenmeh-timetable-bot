import asyncio
import html
import logging
import os
import random
import re
import tempfile
import uuid
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ContentType,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import ManagedTextInput, MessageInput, TextInput
from aiogram_dialog.widgets.kbd import Button, Column, Row, Select, SwitchTo
from aiogram_dialog.widgets.text import Const, Format, Jinja

from bot.dialogs.schedule_view import cleanup_old_cache, get_cache_info
from bot.scheduler import evening_broadcast, morning_summary_broadcast
from bot.tasks import (
    build_input_media_group,
    copy_message_task,
    send_exam_card_task,
    send_media_group_task,
    send_media_task,
    send_message_task,
    send_wrapped_card_task,
)
from bot.text_formatters import generate_reminder_text
from core.admin_reports import build_growth_virality_report
from core.bot_identity import build_startgroup_url
from core.config import ADMIN_IDS, MOSCOW_TZ
from core.db.backups import BackupError, create_db_backup, maybe_decompress_gzip, restore_db_backup
from core.event_tracker import get_event_analytics, track_event
from core.exam_schedule import build_exam_share_url, load_exam_schedule, refresh_exam_schedule
from core.i18n import i18n
from core.manager import TimetableManager
from core.metrics import TASKS_SENT_TO_QUEUE
from core.semester_settings import SemesterSettingsManager
from core.subscription_filter import SubscriptionFilterManager
from core.user_data import UserDataManager

from .constants import WidgetIds
from .states import Admin

logger = logging.getLogger(__name__)

# Генерация полного расписания отключена; переменная сохраняется для совместимости тестов UI
active_generations: dict[Any, Any] = {}
_background_tasks: set[asyncio.Task[Any]] = set()
_TEMPLATE_PLACEHOLDERS = ("{user_id}", "{username}", "{group}", "{last_active}")


def _spawn_background_task(coro: Any) -> asyncio.Task[Any]:
    task: asyncio.Task[Any] = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _has_template_placeholders(text: str) -> bool:
    return any(ph in text for ph in _TEMPLATE_PLACEHOLDERS)


def _is_cancel(text: str) -> bool:
    raw = (text or "").strip().lower().lstrip("/")
    return raw in {"отмена", "cancel", "отменить"}


async def on_override_input(message: Message, message_input: MessageInput, manager: DialogManager) -> None:
    """Админская коррекция: group|YYYY-MM-DD|HH:MM-HH:MM|subject|room|type."""
    parts = [part.strip() for part in (message.text or "").split("|")]
    if len(parts) != 6:
        await message.answer(
            "Формат: <code>группа|YYYY-MM-DD|HH:MM-HH:MM|предмет|аудитория|тип</code>",
            parse_mode="HTML",
        )
        return
    group, date_str, time_str, subject, room, lesson_type = parts
    try:
        from datetime import datetime as _datetime

        target_date = _datetime.strptime(date_str, "%Y-%m-%d").date()
        start_raw, end_raw = [part.strip() for part in time_str.replace("–", "-").split("-", 1)]
        _datetime.strptime(start_raw, "%H:%M")
        _datetime.strptime(end_raw, "%H:%M")
    except ValueError:
        await message.answer("❌ Неверная дата или время.")
        return
    redis_client = manager.middleware_data.get("redis_client")
    if not redis_client:
        await message.answer("❌ Redis недоступен.")
        return
    from core.schedule_overrides import set_group_override

    await set_group_override(
        redis_client,
        group,
        target_date,
        [
            {
                "time": f"{start_raw}-{end_raw}",
                "start_time_raw": start_raw,
                "end_time_raw": end_raw,
                "subject": subject,
                "type": lesson_type,
                "room": room,
                "teachers": "",
                "groups": [group.upper()],
            }
        ],
    )
    await message.answer(
        f"✅ Коррекция сохранена для <b>{html.escape(group.upper(), quote=False)}</b> на {html.escape(date_str, quote=False)}.",
        parse_mode="HTML",
    )
    await manager.switch_to(Admin.menu)


async def on_test_morning(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    timetable_manager = cast(TimetableManager, manager.middleware_data.get("manager"))
    await callback.answer("🚀 Запускаю постановку задач на утреннюю рассылку...")
    await morning_summary_broadcast(user_data_manager, timetable_manager)
    cb_msg: Any = callback.message
    await cb_msg.answer("✅ Задачи для утренней рассылки поставлены в очередь.")


async def on_test_evening(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    timetable_manager = cast(TimetableManager, manager.middleware_data.get("manager"))
    await callback.answer("🚀 Запускаю постановку задач на вечернюю рассылку...")
    await evening_broadcast(user_data_manager, timetable_manager)
    cb_msg: Any = callback.message
    await cb_msg.answer("✅ Задачи для вечерней рассылки поставлены в очередь.")


async def on_test_reminders_for_week(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    bot = cast(Bot, manager.middleware_data.get("bot"))
    admin_id = callback.from_user.id
    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    timetable_manager = cast(TimetableManager, manager.middleware_data.get("manager"))

    await callback.answer("🚀 Начинаю тест планировщика напоминаний...")

    test_users = await user_data_manager.get_users_for_lesson_reminders()
    if not test_users:
        await bot.send_message(
            admin_id,
            "❌ Не найдено ни одного пользователя с подпиской на напоминания для теста.",
        )
        return

    test_user_id, test_group_name, _, _ = random.choice(test_users)
    await bot.send_message(
        admin_id,
        f"ℹ️ Тестирую логику для случайного пользователя: <code>{test_user_id}</code> "
        f"(группа <code>{html.escape(str(test_group_name), quote=False)}</code>)",
    )

    today_msk = datetime.now(MOSCOW_TZ).date()
    for i in range(7):
        test_date = today_msk + timedelta(days=i)
        await bot.send_message(
            admin_id,
            f"--- 🗓️ <b>Тест для даты: {test_date.strftime('%A, %d.%m.%Y')}</b> ---",
        )
        schedule_info = await timetable_manager.get_schedule_for_day(test_group_name, target_date=test_date)

        if not (schedule_info and not schedule_info.get("error") and schedule_info.get("lessons")):
            await bot.send_message(admin_id, "<i>Нет пар — нет напоминаний. ✅</i>")
            continue

        try:
            lessons = sorted(schedule_info["lessons"], key=lambda x: x.get("start_time_raw", ""))
            first = lessons[0]
            preview = generate_reminder_text(first, "first", None, 20, "ru")
            await bot.send_message(admin_id, preview or "<i>Не удалось сформировать напоминание</i>")
        except Exception as e:
            await bot.send_message(admin_id, f"⚠️ Ошибка обработки расписания: {e}")

    await bot.send_message(admin_id, "✅ <b>Тестирование планировщика напоминаний завершено.</b>")


async def on_test_alert(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    bot = cast(Bot, manager.middleware_data.get("bot"))
    admin_id = callback.from_user.id
    await callback.answer("🧪 Отправляю тестовый алёрт...")
    text = (
        "ALERTMANAGER: FIRING (1 alert)\n\n"
        "⚠️ ScheduleStale [critical]\n"
        "No update > 1h\n"
        "source=scheduler\n"
        "startsAt=now"
    )
    await bot.send_message(admin_id, text)


async def on_generate_full_schedule(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Массовая генерация отключена."""
    await callback.answer("❌ Массовая генерация отключена")
    bot = cast(Bot, manager.middleware_data.get("bot"))
    try:
        await bot.send_message(
            callback.from_user.id,
            "❌ Массовая генерация изображений отключена. Доступна только генерация по запросу пользователя.",
        )
    except Exception:
        pass


async def on_check_graduated_groups(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Запуск проверки выпустившихся групп."""
    bot = cast(Bot, manager.middleware_data.get("bot"))
    admin_id = callback.from_user.id
    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    timetable_manager = cast(TimetableManager, manager.middleware_data.get("manager"))

    # Создаем правильный Redis-клиент
    from redis.asyncio import Redis

    redis_url = os.getenv("REDIS_URL")
    redis_password = os.getenv("REDIS_PASSWORD")
    redis_client = None

    await callback.answer("🔍 Запускаю проверку выпустившихся групп...")

    try:
        from_url: Any = Redis.from_url
        redis_client = from_url(redis_url, password=redis_password, decode_responses=False)
        await bot.send_message(admin_id, "🔍 Начинаю проверку выпустившихся групп...")
        # Импортируем функцию из scheduler
        from bot.scheduler import handle_graduated_groups

        await handle_graduated_groups(user_data_manager, timetable_manager, redis_client)
        await bot.send_message(admin_id, "✅ Проверка выпустившихся групп завершена!")
    except Exception as e:
        await bot.send_message(admin_id, f"❌ Ошибка при проверке выпустившихся групп: {html.escape(str(e))}")
        import traceback

        tb_text = html.escape(traceback.format_exc()[-3500:])
        await bot.send_message(admin_id, f"🔍 Детали ошибки:\n<code>{tb_text}</code>")
    finally:
        try:
            if redis_client is not None:
                await redis_client.aclose()
        except Exception:
            pass


async def on_semester_settings(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Переход к настройкам семестров."""
    await manager.switch_to(Admin.semester_settings)


BASE_BACKUP_TEXT = (
    "💾 <b>Резервные копии базы данных</b>\n\n"
    "• <b>Создать бэкап</b> — получите SQL-файл с текущим состоянием БД.\n"
    "• <b>Загрузить бэкап</b> — восстановите базу из SQL или .gz файла. "
    "Текущие данные будут перезаписаны."
)


async def get_backup_menu_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    status = dialog_manager.dialog_data.get("backup_status")
    text = BASE_BACKUP_TEXT
    if status:
        text = f"{BASE_BACKUP_TEXT}\n\n{status}"
    return {"backup_status": text}


async def on_backup_create(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await callback.answer("⏳ Генерирую бэкап...", show_alert=False)
    await manager.switch_to(Admin.backup_create_confirm)

    backup_path: Path | None = None
    cb_msg: Any = callback.message
    try:
        async with _restore_lock:
            backup_path = await create_db_backup(output_dir=Path("/app/data"))
        document = FSInputFile(backup_path)
        await cb_msg.answer_document(
            document,
            caption=f"✅ Резервная копия создана: <code>{html.escape(backup_path.name, quote=False)}</code>",
        )
        manager.dialog_data["backup_status"] = (
            "✅ Бэкап успешно создан. Файл отправлен в этот чат. " "Сохраните его в безопасном месте."
        )
    except BackupError as exc:
        error_text = f"❌ Не удалось создать резервную копию: {html.escape(str(exc), quote=False)}"
        manager.dialog_data["backup_status"] = error_text
        await cb_msg.answer(error_text)
    except Exception as exc:  # pragma: no cover - неожиданные ошибки
        error_text = f"❌ Ошибка создания бэкапа: {html.escape(str(exc), quote=False)}"
        manager.dialog_data["backup_status"] = error_text
        await cb_msg.answer(error_text)
    finally:
        if backup_path and backup_path.exists():
            try:
                backup_path.unlink()
            except OSError:
                pass
        await manager.switch_to(Admin.backup_menu)


MAX_RESTORE_BYTES = 20 * 1024 * 1024
RESTORE_CONFIRM_WORD = "RESTORE"


_restore_lock = asyncio.Lock()


def _cleanup_restore_dir(raw_path: str | None) -> None:
    if not raw_path:
        return
    import shutil

    path = Path(raw_path)
    try:
        if path.parent.name.startswith("voenmeh_restore_"):
            shutil.rmtree(path.parent, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _is_sql_backup_name(name: str | None) -> bool:
    lower = (name or "").lower()
    return lower.endswith(".sql") or lower.endswith(".sql.gz") or lower.endswith(".gz")


async def on_backup_upload_received(message: Message, widget: MessageInput, manager: DialogManager) -> None:
    document = message.document
    if not document:
        await message.answer("❌ Отправьте документ с расширением .sql или .sql.gz.")
        return

    file_name = document.file_name or ""
    if not _is_sql_backup_name(file_name):
        await message.answer("❌ Нужен файл .sql или .sql.gz.")
        return

    file_size = getattr(document, "file_size", None) or 0
    if file_size > MAX_RESTORE_BYTES:
        await message.answer("❌ Файл слишком большой (лимит 20 МБ).")
        return

    _cleanup_restore_dir(manager.dialog_data.pop("backup_restore_path", None))
    tmp_dir = Path(tempfile.mkdtemp(prefix="voenmeh_restore_"))
    safe_name = "backup.sql.gz" if file_name.lower().endswith(".gz") else "backup.sql"
    tmp_path = tmp_dir / safe_name
    assert message.bot is not None
    try:
        await message.bot.download(document, destination=tmp_path)
    except Exception:
        _cleanup_restore_dir(str(tmp_path))
        raise
    if tmp_path.exists() and tmp_path.stat().st_size > MAX_RESTORE_BYTES:
        _cleanup_restore_dir(str(tmp_path))
        await message.answer("❌ Файл слишком большой (лимит 20 МБ).")
        return
    manager.dialog_data["backup_restore_path"] = str(tmp_path)
    manager.dialog_data["backup_upload_status"] = (
        f"Файл <code>{html.escape(file_name, quote=False)}</code> принят.\n"
        f"Для восстановления базы введите <b>{RESTORE_CONFIRM_WORD}</b>."
    )
    await manager.switch_to(Admin.backup_upload_confirm)


async def on_backup_restore_typed(message: Message, widget: MessageInput, manager: DialogManager) -> None:
    if (message.text or "").strip() != RESTORE_CONFIRM_WORD:
        await message.answer(f"Введите {RESTORE_CONFIRM_WORD} для подтверждения или нажмите Отмена.")
        return

    async with _restore_lock:
        raw_path = manager.dialog_data.get("backup_restore_path")
        if not raw_path:
            await message.answer("❌ Файл восстановления не найден. Загрузите бэкап заново.")
            await manager.switch_to(Admin.backup_menu)
            return
        tmp_path = Path(raw_path)
        try:
            target_path = await asyncio.to_thread(maybe_decompress_gzip, tmp_path)
            await restore_db_backup(target_path)
            status = (
                "✅ База данных успешно восстановлена из резервной копии.\n"
                "Перезагрузите сервисы, если изменения не применились автоматически."
            )
        except BackupError as exc:
            status = f"❌ Не удалось применить резервную копию: {html.escape(str(exc), quote=False)}"
        except Exception as exc:
            status = f"❌ Не удалось применить резервную копию: {html.escape(str(exc), quote=False)}"
        finally:
            _cleanup_restore_dir(raw_path)
            manager.dialog_data.pop("backup_restore_path", None)

    manager.dialog_data["backup_upload_status"] = status
    manager.dialog_data["backup_status"] = status
    await message.answer(status)
    await manager.switch_to(Admin.backup_menu)


async def get_backup_upload_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    status = dialog_manager.dialog_data.get(
        "backup_upload_status",
        "ℹ️ Ожидаем результат восстановления...",
    )
    return {"backup_upload_status": status}


async def get_sub_filter_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    session_factory: Any = dialog_manager.middleware_data.get("session_factory")
    redis_client = dialog_manager.middleware_data.get("redis_client")
    mgr = SubscriptionFilterManager(session_factory, redis_client)

    is_enabled = await mgr.is_filter_enabled()
    channels = await mgr.get_required_channels()

    status_text = "🟢 <b>Включен</b>" if is_enabled else "🔴 <b>Выключен</b>"
    toggle_btn_text = "🔴 Выключить фильтр" if is_enabled else "🟢 Включить фильтр"

    if channels:
        lines = []
        for i, ch in enumerate(channels, 1):
            title = html.escape(str(ch.get("title", "Без названия")))
            link = html.escape(str(ch.get("invite_link") or ""), quote=True)
            cid = html.escape(str(ch.get("channel_id", "")))
            lines.append(f"{i}. <a href='{link}'>{title}</a> (<code>{cid}</code>)")
        channels_text = "\n".join(lines)
    else:
        channels_text = "<i>Каналы ещё не добавлены. При пустом списке фильтр не блокирует пользователей.</i>"

    return {
        "is_enabled": is_enabled,
        "status_text": status_text,
        "toggle_btn_text": toggle_btn_text,
        "channels": channels,
        "channels_count": len(channels),
        "channels_text": channels_text,
    }


async def on_toggle_sub_filter(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    session_factory: Any = manager.middleware_data.get("session_factory")
    redis_client = manager.middleware_data.get("redis_client")
    mgr = SubscriptionFilterManager(session_factory, redis_client)

    current_enabled = await mgr.is_filter_enabled()
    new_state = not current_enabled
    await mgr.set_filter_enabled(new_state)

    state_str = "включен" if new_state else "выключен"
    await callback.answer(f"Фильтр обязательной подписки {state_str}!", show_alert=False)


async def on_add_channel_input(message: Message, widget: ManagedTextInput[str], manager: DialogManager, data: str) -> None:
    raw = (message.text or "").strip()
    if _is_cancel(raw):
        await message.answer("↩️ Отменено")
        await manager.switch_to(Admin.sub_filter_menu)
        return

    session_factory: Any = manager.middleware_data.get("session_factory")
    redis_client = manager.middleware_data.get("redis_client")
    bot: Bot | None = manager.middleware_data.get("bot")
    mgr = SubscriptionFilterManager(session_factory, redis_client)

    clean_target = raw
    invite_link = None

    if raw.startswith("https://t.me/") or raw.startswith("t.me/"):
        path = raw.split("t.me/", 1)[1].strip("/")
        if path.startswith("+") or path.startswith("joinchat/"):
            invite_link = raw if raw.startswith("http") else f"https://{raw}"
            clean_target = path
        else:
            username = path.split("/")[0]
            clean_target = f"@{username}"
            invite_link = f"https://t.me/{username}"

    title = clean_target
    target_chat_id: str | int = clean_target
    if clean_target.startswith("+") or "joinchat/" in raw:
        await message.answer(
            "❌ Для проверки подписки нужен @username канала или его числовой ID. "
            "Пригласительные ссылки (t.me/+...) не позволяют проверить участника."
        )
        return
    if (clean_target.startswith("-") and clean_target[1:].isdigit()) or clean_target.isdigit():
        target_chat_id = int(clean_target)

    if bot and not (clean_target.startswith("+") or "joinchat/" in raw):
        try:
            chat = await bot.get_chat(target_chat_id)
            title = chat.title or chat.username or str(clean_target)
            clean_target = str(chat.id)
            if chat.username:
                invite_link = f"https://t.me/{chat.username}"
            elif chat.invite_link:
                invite_link = chat.invite_link
        except Exception as e:
            logger.warning(f"Failed to get_chat for {clean_target}: {e}")
            await message.answer(
                "⚠️ <i>Не удалось получить информацию о канале от Telegram API.\n"
                f"Канал добавлен с введённым значением: {html.escape(str(clean_target))}</i>",
                parse_mode="HTML",
            )

    if not invite_link:
        if clean_target.startswith("@"):
            invite_link = f"https://t.me/{clean_target.lstrip('@')}"
        else:
            invite_link = raw if raw.startswith("http") else f"https://t.me/{clean_target}"

    await mgr.add_required_channel(channel_id=str(clean_target), title=title, invite_link=invite_link)
    await message.answer(f"✅ Канал «{html.escape(str(title))}» успешно добавлен в обязательную подписку!", parse_mode="HTML")
    await manager.switch_to(Admin.sub_filter_menu)


async def on_delete_sub_filter_channel(callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str) -> None:
    session_factory: Any = manager.middleware_data.get("session_factory")
    redis_client = manager.middleware_data.get("redis_client")
    mgr = SubscriptionFilterManager(session_factory, redis_client)

    await mgr.remove_required_channel(item_id)
    await callback.answer("🗑 Канал удалён из списка обязательных", show_alert=False)


async def on_edit_fall_semester(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Переход к редактированию даты осеннего семестра."""
    await manager.switch_to(Admin.edit_fall_semester)


async def on_edit_spring_semester(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Переход к редактированию даты весеннего семестра."""
    await manager.switch_to(Admin.edit_spring_semester)


async def on_fall_semester_input(message: Message, widget: ManagedTextInput[str], manager: DialogManager, data: str) -> None:
    """Обработка ввода даты осеннего семестра."""
    try:
        # Парсим дату в формате DD.MM.YYYY
        date_obj = datetime.strptime((message.text or "").strip(), "%d.%m.%Y").date()

        # Получаем менеджер настроек
        session_factory: Any = manager.middleware_data.get("session_factory")
        settings_manager = SemesterSettingsManager(session_factory)

        # Получаем текущие настройки
        current_settings = await settings_manager.get_semester_settings()
        spring_start = current_settings[1] if current_settings else date(2025, 2, 9)

        # Обновляем настройки
        assert message.from_user is not None
        success = await settings_manager.update_semester_settings(date_obj, spring_start, message.from_user.id)

        if success:
            await message.answer("✅ Дата начала осеннего семестра успешно обновлена!")
        else:
            await message.answer("❌ Ошибка при обновлении настроек.")

    except ValueError:
        await message.answer("❌ Неверный формат даты. Используйте формат ДД.ММ.ГГГГ (например, 01.09.2024)")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")

    await manager.switch_to(Admin.semester_settings)


async def on_spring_semester_input(message: Message, widget: ManagedTextInput[str], manager: DialogManager, data: str) -> None:
    """Обработка ввода даты весеннего семестра."""
    try:
        # Парсим дату в формате DD.MM.YYYY
        date_obj = datetime.strptime((message.text or "").strip(), "%d.%m.%Y").date()

        # Получаем менеджер настроек
        session_factory: Any = manager.middleware_data.get("session_factory")
        settings_manager = SemesterSettingsManager(session_factory)

        # Получаем текущие настройки
        current_settings = await settings_manager.get_semester_settings()
        fall_start = current_settings[0] if current_settings else date(2024, 9, 1)

        # Обновляем настройки
        assert message.from_user is not None
        success = await settings_manager.update_semester_settings(fall_start, date_obj, message.from_user.id)

        if success:
            await message.answer("✅ Дата начала весеннего семестра успешно обновлена!")
        else:
            await message.answer("❌ Ошибка при обновлении настроек.")

    except ValueError:
        await message.answer("❌ Неверный формат даты. Используйте формат ДД.ММ.ГГГГ (например, 09.02.2025)")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")

    await manager.switch_to(Admin.semester_settings)


# --- Сегментированная рассылка с шаблонами ---
async def build_segment_users(
    user_data_manager: UserDataManager,
    group_prefix: str | None,
    days_active: int | None,
    user_type: str | None = None,
) -> list[int]:
    """Строит список пользователей для сегментированной рассылки одним SQL-запросом."""
    return await user_data_manager.get_segment_user_ids(
        group_prefix=group_prefix, days_active=days_active, user_type=user_type
    )


def render_template(template_text: str, user_info: Any) -> str:
    placeholders = {
        "user_id": str(user_info.user_id),
        "username": html.escape(str(user_info.username or "N/A")),
        "group": html.escape(str(user_info.group or "N/A")),
        "last_active": (user_info.last_active_date.strftime("%d.%m.%Y") if user_info.last_active_date else "N/A"),
    }
    text = template_text
    for key, value in placeholders.items():
        text = text.replace(f"{{{key}}}", value)
    return text


async def on_segment_criteria_input(
    message: Message, widget: ManagedTextInput[str], manager: DialogManager, data: str
) -> None:
    dialog_data = manager.dialog_data
    # ожидаем ввод в формате: PREFIX|DAYS (например: О7|7). Пусто для всех
    raw = (message.text or "").strip()
    if "|" in raw:
        prefix, days_str = raw.split("|", 1)
        days = None
        try:
            days = int(days_str) if days_str.strip() else None
        except ValueError:
            days = None
        dialog_data["segment_group_prefix"] = prefix.strip()
        dialog_data["segment_days_active"] = days
    else:
        dialog_data["segment_group_prefix"] = raw
        dialog_data["segment_days_active"] = None
    await manager.switch_to(Admin.template_input)


async def on_template_input_message(message: Message, message_input: MessageInput, manager: DialogManager) -> None:
    if message.content_type == ContentType.TEXT:
        manager.dialog_data["segment_template"] = message.text or ""
        manager.dialog_data["segment_message_type"] = "text"
        # Очищаем данные медиа если они были
        manager.dialog_data.pop("segment_message_chat_id", None)
        manager.dialog_data.pop("segment_message_id", None)
    else:
        # Для медиа сообщений сохраняем информацию для копирования
        manager.dialog_data["segment_message_type"] = "media"
        manager.dialog_data["segment_message_chat_id"] = message.chat.id
        manager.dialog_data["segment_message_id"] = message.message_id
        # Очищаем текстовый шаблон если он был
        manager.dialog_data.pop("segment_template", None)
    await manager.switch_to(Admin.preview)


async def get_preview_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    user_data_manager = cast(UserDataManager, dialog_manager.middleware_data.get("user_data_manager"))
    prefix = dialog_manager.dialog_data.get("segment_group_prefix")
    days_active = dialog_manager.dialog_data.get("segment_days_active")
    template = dialog_manager.dialog_data.get("segment_template", "")
    message_type = dialog_manager.dialog_data.get("segment_message_type", "text")
    users = await build_segment_users(user_data_manager, prefix, days_active)

    preview_text = ""
    if users and message_type == "text":
        info = await user_data_manager.get_full_user_info(users[0])
        preview_text = render_template(template, info)
    elif message_type == "media":
        preview_text = "📎 Медиа сообщение будет скопировано всем пользователям сегмента"

    dialog_manager.dialog_data["segment_selected_ids"] = users
    return {
        "preview_text": preview_text or "(не удалось сформировать превью)",
        "selected_count": len(users),
    }


async def on_confirm_segment_send(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    bot = cast(Bot, manager.middleware_data.get("bot"))
    admin_id = callback.from_user.id
    udm = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    message_type = manager.dialog_data.get("segment_message_type", "text")
    user_ids = list(manager.dialog_data.pop("segment_selected_ids", []))
    template = manager.dialog_data.get("segment_template", "")
    from_chat_id = manager.dialog_data.get("segment_message_chat_id")
    message_id = manager.dialog_data.get("segment_message_id")
    await callback.answer("🚀 Рассылка по сегменту поставлена в очередь...")

    # Запускаем постановку задач в фоне, чтобы не блокировать event loop
    async def _process_segment_broadcast():
        count = 0

        if message_type == "text":
            needs_user_info = _has_template_placeholders(template)
            for uid in user_ids:
                if needs_user_info:
                    info = await udm.get_full_user_info(uid)
                    if not info:
                        continue
                    text = render_template(template, info)
                else:
                    text = template
                send_message_task.send(uid, text)
                TASKS_SENT_TO_QUEUE.labels(actor_name="send_message_task").inc()
                count += 1

                # Периодически уступаем управление event loop
                if count % 50 == 0:
                    await asyncio.sleep(0)
        else:  # media
            if from_chat_id and message_id:
                for uid in user_ids:
                    copy_message_task.send(uid, from_chat_id, message_id)
                    TASKS_SENT_TO_QUEUE.labels(actor_name="copy_message_task").inc()
                    count += 1

                    # Периодически уступаем управление event loop
                    if count % 50 == 0:
                        await asyncio.sleep(0)

        message_type_text = "текстовых" if message_type == "text" else "медиа"
        await bot.send_message(
            admin_id,
            f"✅ Отправка {message_type_text} сообщений по сегменту запущена. Поставлено задач: {count}",
        )

    # Запускаем в фоне
    _spawn_background_task(_process_segment_broadcast())

    # Сразу возвращаемся в меню
    await manager.switch_to(Admin.menu)


async def on_period_selected(callback: CallbackQuery, widget: Select, manager: DialogManager, item_id: str) -> None:
    """Обновляет период в `dialog_data` при нажатии на кнопку."""
    manager.dialog_data["stats_period"] = int(item_id)


async def get_stats_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """Собирает и форматирует все данные для дашборда статистики."""
    user_data_manager = cast(UserDataManager, dialog_manager.middleware_data.get("user_data_manager"))
    period = dialog_manager.dialog_data.get("stats_period", 7)

    (
        total_users,
        dau,
        wau,
        mau,
        subscribed_total,
        unsubscribed_total,
        subs_breakdown,
        top_groups,
        group_dist,
    ) = await asyncio.gather(
        user_data_manager.get_total_users_count(),
        user_data_manager.get_active_users_by_period(days=1),
        user_data_manager.get_active_users_by_period(days=7),
        user_data_manager.get_active_users_by_period(days=30),
        user_data_manager.get_subscribed_users_count(),
        user_data_manager.get_unsubscribed_count(),
        user_data_manager.get_subscription_breakdown(),
        user_data_manager.get_top_groups(limit=5),
        user_data_manager.get_group_distribution(),
    )
    new_users = await user_data_manager.get_new_users_count(days=period)
    active_users = await user_data_manager.get_active_users_by_period(days=period)

    blocked_count = 0
    if hasattr(user_data_manager, "get_blocked_users_count"):
        blocked_count = await user_data_manager.get_blocked_users_count(days=period)

    users_without_group = 0
    if hasattr(user_data_manager, "get_users_without_group_count"):
        users_without_group = await user_data_manager.get_users_without_group_count()

    total_users_val = total_users if isinstance(total_users, (int, float)) else 0
    new_users_val = new_users if isinstance(new_users, (int, float)) else 0
    blocked_count_val = blocked_count if isinstance(blocked_count, (int, float)) else 0
    users_without_group_val = users_without_group if isinstance(users_without_group, (int, float)) else 0

    users_with_group = max(0, total_users_val - users_without_group_val)
    conv_pct = round((users_with_group / total_users_val * 100), 1) if total_users_val > 0 else 0.0
    net_growth = new_users_val - blocked_count_val
    net_growth_str = f"+{net_growth}" if net_growth >= 0 else str(net_growth)

    # Топ функций
    top_features = []
    try:
        from core.analytics import get_top_features

        redis_client = await user_data_manager._get_redis_client()
        top_features = await get_top_features(redis_client, days=period, limit=4)
    except Exception:
        pass

    if top_features:
        top_features_text = "\n".join([f"  - {html.escape(str(name))}: <b>{count}</b>" for _, name, count in top_features])
    else:
        top_features_text = "  - Нет данных"

    period_map = {1: "День", 7: "Неделя", 30: "Месяц"}

    top_groups_list = top_groups if isinstance(top_groups, list) else []
    top_groups_text = "\n".join([f"  - {html.escape(str(g or 'Не указана'))}: {c}" for g, c in top_groups_list])

    subs_breakdown_dict = subs_breakdown if isinstance(subs_breakdown, dict) else {}
    subs_breakdown_text = (
        f"  - Вечер: {subs_breakdown_dict.get('evening', 0)}\n"
        f"  - Утро: {subs_breakdown_dict.get('morning', 0)}\n"
        f"  - Пары: {subs_breakdown_dict.get('reminders', 0)}"
    )

    group_dist_dict = group_dist if isinstance(group_dist, dict) else {}
    group_dist_text = "\n".join([f"  - {html.escape(str(category))}: {count}" for category, count in group_dist_dict.items()])

    stats_text = (
        f"📊 <b>Статистика бота</b> (Период: <b>{period_map.get(period, '')}</b>)\n\n"
        f"👤 <b>Общая картина</b>\n"
        f"  - Всего пользователей: <b>{total_users}</b>\n"
        f"  - Новых за период: <b>{new_users}</b>\n\n"
        f"🏃‍♂️ <b>Активность</b>\n"
        f"  - Активных за период: <b>{active_users}</b>\n"
        f"  - DAU / WAU / MAU: <b>{dau} / {wau} / {mau}</b>\n\n"
        f"🚪 <b>Отток и воронка</b>\n"
        f"  - Заблокировали за период: <b>{blocked_count}</b>\n"
        f"  - Чистый прирост: <b>{net_growth_str}</b>\n"
        f"  - Без группы: <b>{users_without_group}</b> (онбординг: <b>{conv_pct}%</b>)\n\n"
        f"🔔 <b>Вовлеченность</b>\n"
        f"  - С подписками: <b>{subscribed_total}</b>\n"
        f"  - Отписались от всего: <b>{unsubscribed_total}</b>\n"
        f"  <u>Разбивка по подпискам:</u>\n{subs_breakdown_text}\n\n"
        f"🏆 <b>Топ функций</b>\n"
        f"{top_features_text}\n\n"
        f"🎓 <b>Группы</b>\n"
        f"  <u>Топ-5 групп:</u>\n{top_groups_text}\n"
        f"  <u>Распределение по размеру:</u>\n{group_dist_text}"
    )

    return {
        "stats_text": stats_text,
        "period": period,
        "periods": [("День", 1), ("Неделя", 7), ("Месяц", 30)],
    }


async def on_send_stats_chart(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Генерирует и отправляет график динамики за выбранный период."""
    await callback.answer("⏳ Генерирую график...", show_alert=False)
    user_data_manager: UserDataManager | None = manager.middleware_data.get("user_data_manager")
    period = manager.dialog_data.get("stats_period", 7)
    period_title = {1: "1 день", 7: "7 дней", 30: "30 дней"}.get(period, f"{period} дн.")

    dates: list[Any] = []
    new_users: list[int] = []
    active_users: list[int] = []
    if user_data_manager and hasattr(user_data_manager, "get_activity_history"):
        try:
            dates, new_users, active_users = await user_data_manager.get_activity_history(days=period)
        except Exception as e:
            logger.error(f"Error fetching activity history: {e}")

    cb_msg: Any = callback.message
    try:
        from core.analytics import generate_dynamics_chart

        chart_buf = await asyncio.to_thread(
            generate_dynamics_chart,
            dates=dates,
            new_users=new_users,
            active_users=active_users,
            period_title=period_title,
        )
        photo = BufferedInputFile(chart_buf.getvalue(), filename=f"stats_chart_{period}d.png")
        await cb_msg.answer_photo(
            photo=photo,
            caption=f"📈 <b>График динамики активности за {period_title}</b>",
            parse_mode="HTML",
        )
    except Exception as e:
        logger.error(f"Error generating stats chart: {e}")
        await cb_msg.answer("❌ Не удалось сгенерировать график. Проверьте логи.")


async def on_analytics_period_selected(callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str) -> None:
    manager.dialog_data["analytics_period"] = int(item_id)


def format_event_analytics_text(stats: dict[str, Any], period_label: str) -> str:
    """Форматирует продуктовую аналитику из user_events для экрана админ-панели."""
    top_features = stats.get("top_features") or []
    if top_features:
        features_text = "\n".join(
            f"  • {html.escape(str(label))}: <b>{ev_cnt}</b> ({u_cnt} юз.)" for _, label, ev_cnt, u_cnt in top_features
        )
    else:
        features_text = "  • Пока нет событий за период"

    ob = stats.get("onboarding") or {}
    ob_start = int(ob.get("started", 0))
    ob_role = int(ob.get("role_selected", 0))
    ob_group = int(ob.get("group_selected", 0))
    ob_conv = f" ({round(ob_group / ob_start * 100, 1)}%)" if ob_start > 0 else ""

    sg = stats.get("sub_gate") or {}
    sg_shown = int(sg.get("shown", 0))
    sg_passed = int(sg.get("passed", 0))
    sg_failed = int(sg.get("failed", 0))
    sg_conv = f" ({round(sg_passed / sg_shown * 100, 1)}%)" if sg_shown > 0 else ""

    srch = stats.get("search") or {}
    srch_total = int(srch.get("total", 0))
    srch_empty = int(srch.get("not_found", 0))
    srch_empty_pct = f" ({round(srch_empty / srch_total * 100, 1)}%)" if srch_total > 0 else ""

    top_sources = stats.get("top_sources") or []
    if top_sources:
        sources_text = "\n".join(f"  • <code>{html.escape(str(src))}</code>: <b>{cnt}</b>" for src, cnt in top_sources)
    else:
        sources_text = "  • Нет UTM-источников за период"

    dau_1d = stats.get("dau_1d", 0)
    wau_7d = stats.get("wau_7d", 0)
    mau_30d = stats.get("mau_30d", 0)

    return (
        f"🔎 <b>Продуктовая аналитика</b> (Период: <b>{html.escape(period_label)}</b>)\n\n"
        f"⚡ <b>События (user_events)</b>\n"
        f"  • Всего событий: <b>{stats.get('total_events', 0)}</b>\n"
        f"  • Уникальных юзеров: <b>{stats.get('unique_users', 0)}</b>\n"
        f"  • Честный DAU / WAU / MAU: <b>{dau_1d} / {wau_7d} / {mau_30d}</b>\n\n"
        f"🏆 <b>Топ разделов и фич</b>\n{features_text}\n\n"
        f"🎯 <b>Воронка онбординга</b>\n"
        f"  • Старт → Роль → Группа: <b>{ob_start} → {ob_role} → {ob_group}</b>{ob_conv}\n\n"
        f"📢 <b>Гейт подписки</b>\n"
        f"  • Показан → Прошли / Отказ: <b>{sg_shown} → {sg_passed} / {sg_failed}</b>{sg_conv}\n\n"
        f"🔍 <b>Поиск и темы</b>\n"
        f"  • Поисков: <b>{srch_total}</b>, не найдено: <b>{srch_empty}</b>{srch_empty_pct}\n"
        f"  • Смен тем: <b>{stats.get('theme_changes', 0)}</b>\n\n"
        f"🔗 <b>Источники (/start UTM)</b>\n{sources_text}"
    )


async def get_analytics_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """Загружает продуктовую аналитику из таблицы user_events."""
    user_data_manager = dialog_manager.middleware_data.get("user_data_manager")
    period = int(dialog_manager.dialog_data.get("analytics_period", 7))
    period_map = {1: "День", 7: "Неделя", 30: "Месяц"}
    period_label = period_map.get(period, f"{period} дн.")

    session_factory = getattr(user_data_manager, "async_session_maker", None)
    if session_factory is None:
        analytics_text = "🔎 <b>Продуктовая аналитика</b>\n\n⚠️ База данных событий недоступна."
    else:
        try:
            stats = await get_event_analytics(session_factory, days=period)
            analytics_text = format_event_analytics_text(stats, period_label)
        except Exception as exc:
            logger.error("Error fetching event analytics: %s", exc)
            analytics_text = "🔎 <b>Продуктовая аналитика</b>\n\n❌ Не удалось загрузить аналитику событий."

    return {
        "analytics_text": analytics_text,
        "period": period,
        "periods": [("День", 1), ("Неделя", 7), ("Месяц", 30)],
    }


_BROADCAST_KIND_LABELS = {
    "text": "текст (HTML)",
    "photo": "фото с HTML-подписью",
    "video": "видео с HTML-подписью",
    "animation": "GIF с HTML-подписью",
    "document": "документ с HTML-подписью",
    "audio": "аудио с HTML-подписью",
    "voice": "голосовое",
    "video_note": "кружок",
    "sticker": "стикер",
    "media_group": "альбом с HTML-подписью",
    "copy": "медиа как есть (HTML не разбирается)",
}

_MEDIA_GROUP_BUFFERS: dict[str, list[Message]] = {}
_MEDIA_GROUP_COLLECT_DELAY: float = 0.6

_BROADCAST_PREVIEW_METHODS = {
    "photo": "answer_photo",
    "video": "answer_video",
    "animation": "answer_animation",
    "document": "answer_document",
    "audio": "answer_audio",
    "voice": "answer_voice",
    "video_note": "answer_video_note",
    "sticker": "answer_sticker",
}

_BROADCAST_NO_CAPTION_KINDS = {"sticker", "video_note"}
_URL_BTN_RE = re.compile(r"^\[([^|\]]+)\|\s*(https?://[^\s\]]+)\]\s*$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _plain_text_len(html_text: str) -> int:
    if not html_text:
        return 0
    return len(html.unescape(_HTML_TAG_RE.sub("", html_text)))


def _extract_rich_text(message: Message, *, is_caption: bool) -> str:
    raw = (message.caption if is_caption else message.text) or ""
    entities = getattr(message, "caption_entities" if is_caption else "entities", None)
    if isinstance(entities, (list, tuple)) and len(entities) > 0:
        html_val = getattr(message, "html_text", None)
        if isinstance(html_val, str) and html_val:
            return html_val
    return raw


def _split_inline_url_button(raw_text: str) -> tuple[str, dict[str, str] | None]:
    if not raw_text:
        return "", None
    lines = raw_text.rstrip().splitlines()
    if not lines:
        return raw_text, None
    match = _URL_BTN_RE.match(lines[-1].strip())
    if not match:
        return raw_text, None
    body = "\n".join(lines[:-1]).rstrip()
    return body, {"text": html.unescape(match.group(1).strip()), "url": html.unescape(match.group(2).strip())}


def _build_broadcast_markup(button_data: dict[str, str] | None) -> InlineKeyboardMarkup | None:
    if not button_data or not button_data.get("text") or not button_data.get("url"):
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=button_data["text"], url=button_data["url"])]])


def _markup_json(button_data: dict[str, str] | None) -> str | None:
    markup = _build_broadcast_markup(button_data)
    return markup.model_dump_json() if markup else None


def extract_broadcast_payload(message: Message) -> dict[str, Any]:
    """Сериализует сообщение админа для повторной HTML-отправки с поддержкой длинных подписей и URL-кнопки."""
    content_type = message.content_type
    if content_type == ContentType.TEXT:
        rich_text = _extract_rich_text(message, is_caption=False)
        body, btn = _split_inline_url_button(rich_text)
        payload: dict[str, Any] = {"kind": "text", "text": body}
        if btn:
            payload["button"] = btn
        return payload

    rich_caption = _extract_rich_text(message, is_caption=True)
    caption, btn = _split_inline_url_button(rich_caption)
    followup_text = ""
    if caption and _plain_text_len(caption) > 1024:
        followup_text = caption
        caption = ""

    def _media_payload(kind: str, file_id: str) -> dict[str, Any]:
        res: dict[str, Any] = {"kind": kind, "file_id": file_id, "caption": caption}
        if followup_text:
            res["followup_text"] = followup_text
        if btn:
            res["button"] = btn
        return res

    if content_type == ContentType.PHOTO and message.photo:
        return _media_payload("photo", message.photo[-1].file_id)
    video = message.video
    if content_type == ContentType.VIDEO and video:
        return _media_payload("video", video.file_id)
    animation = message.animation
    if content_type == ContentType.ANIMATION and animation:
        return _media_payload("animation", animation.file_id)
    document = message.document
    if content_type == ContentType.DOCUMENT and document:
        return _media_payload("document", document.file_id)
    audio = message.audio
    if content_type == ContentType.AUDIO and audio:
        return _media_payload("audio", audio.file_id)
    voice = message.voice
    if content_type == ContentType.VOICE and voice:
        return _media_payload("voice", voice.file_id)
    video_note = message.video_note
    if content_type == ContentType.VIDEO_NOTE and video_note:
        return {"kind": "video_note", "file_id": video_note.file_id}
    sticker = message.sticker
    if content_type == ContentType.STICKER and sticker:
        return {"kind": "sticker", "file_id": sticker.file_id}
    return {
        "kind": "copy",
        "from_chat_id": message.chat.id,
        "message_id": message.message_id,
    }


def _extract_media_group_item(message: Message) -> dict[str, str] | None:
    content_type = message.content_type
    if content_type == ContentType.PHOTO and message.photo:
        return {"kind": "photo", "file_id": message.photo[-1].file_id}
    if content_type == ContentType.VIDEO and message.video:
        return {"kind": "video", "file_id": message.video.file_id}
    if content_type == ContentType.DOCUMENT and message.document:
        return {"kind": "document", "file_id": message.document.file_id}
    if content_type == ContentType.AUDIO and message.audio:
        return {"kind": "audio", "file_id": message.audio.file_id}
    return None


def extract_media_group_payload(messages: list[Message]) -> dict[str, Any]:
    """Собирает несколько сообщений одного media_group_id в единый payload альбома."""
    ordered = sorted(messages, key=lambda m: getattr(m, "message_id", 0))
    items: list[dict[str, str]] = []
    for msg in ordered:
        item = _extract_media_group_item(msg)
        if item:
            items.append(item)
    if len(items) < 2:
        return extract_broadcast_payload(ordered[0])

    rich_caption = ""
    for msg in ordered:
        cand = _extract_rich_text(msg, is_caption=True)
        if cand:
            rich_caption = cand
            break

    caption, btn = _split_inline_url_button(rich_caption)
    followup_text = ""
    if caption and _plain_text_len(caption) > 1024:
        followup_text = caption
        caption = ""
    if btn and not followup_text:
        # Telegram sendMediaGroup не поддерживает reply_markup напрямую — выносим текст/кнопку следом
        followup_text = caption or btn["text"]
        caption = ""

    payload: dict[str, Any] = {"kind": "media_group", "items": items[:10], "caption": caption}
    if followup_text:
        payload["followup_text"] = followup_text
    if btn:
        payload["button"] = btn
    return payload


async def send_broadcast_preview(message: Message, payload: dict[str, Any]) -> None:
    """Показывает админу, как Telegram разберёт HTML, кнопку и перенос длинной подписи, до подтверждения."""
    kind = payload.get("kind")
    markup = _build_broadcast_markup(payload.get("button"))
    if kind == "text":
        kwargs_text: dict[str, Any] = {"parse_mode": "HTML"}
        if markup:
            kwargs_text["reply_markup"] = markup
        await message.reply(payload.get("text") or "(пусто)", **kwargs_text)
        return
    if kind == "copy":
        await message.reply("📎 Это сообщение будет скопировано как есть. HTML-теги в нём не разберутся.")
        return
    if kind == "media_group":
        media = build_input_media_group(payload.get("items") or [], caption=payload.get("caption") or "")
        await message.answer_media_group(media=media)
        followup_mg = payload.get("followup_text") or ""
        if followup_mg:
            follow_mg_kwargs: dict[str, Any] = {"parse_mode": "HTML"}
            if markup:
                follow_mg_kwargs["reply_markup"] = markup
            await message.answer(followup_mg, **follow_mg_kwargs)
            await message.answer(
                "ℹ️ <i>Длинная подпись или кнопка-ссылка уйдут отдельным сообщением сразу после альбома.</i>",
                parse_mode="HTML",
            )
        return
    method_name = _BROADCAST_PREVIEW_METHODS.get(kind or "")
    if not method_name:
        await message.reply("📎 Неизвестный тип медиа — будет скопировано как есть.")
        return
    method = getattr(message, method_name)
    file_id = payload["file_id"]
    if kind in _BROADCAST_NO_CAPTION_KINDS:
        await method(file_id)
        return
    caption = payload.get("caption") or ""
    followup_text = payload.get("followup_text") or ""
    kwargs: dict[str, Any] = {"parse_mode": "HTML"}
    if caption:
        kwargs["caption"] = caption
    if markup and not followup_text:
        kwargs["reply_markup"] = markup
    await method(file_id, **kwargs)
    if followup_text:
        follow_kwargs: dict[str, Any] = {"parse_mode": "HTML"}
        if markup:
            follow_kwargs["reply_markup"] = markup
        await message.answer(followup_text, **follow_kwargs)
        await message.answer(
            "ℹ️ <i>Подпись длиннее 1024 символов — бот автоматически отправит медиа и следом полный HTML-текст.</i>",
            parse_mode="HTML",
        )


def _parse_broadcast_handler_args(*args, **kwargs):
    if len(args) == 2:
        return args[0], args[1]
    if len(args) == 3:
        return args[0], args[2]
    return kwargs.get("message"), kwargs.get("manager")


_BROADCAST_TARGET_LABELS: dict[str, str] = {
    "all": "Всем пользователям",
    "student": "Только студентам (группам)",
    "teacher": "Только преподавателям",
    "groups": "Групповым чатам (беседам)",
}

_BROADCAST_TARGET_BY_WIDGET: dict[str, str] = {
    "go_broadcast_all": "all",
    "go_broadcast_students": "student",
    "go_broadcast_teachers": "teacher",
    "go_broadcast_groups": "groups",
}


async def on_broadcast_target_selected(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    target = _BROADCAST_TARGET_BY_WIDGET.get(button.widget_id or "", "all")
    manager.dialog_data["broadcast_target"] = target
    await manager.switch_to(Admin.broadcast)


async def on_broadcast_received(*args, **kwargs):
    # Support both aiogram-dialog callback signature (message, message_input, manager)
    # and test signature (message, manager)
    message, manager = _parse_broadcast_handler_args(*args, **kwargs)
    media_group_id = getattr(message, "media_group_id", None)
    if isinstance(media_group_id, str) and media_group_id:
        group_key = f"{message.chat.id}:{media_group_id}"
        if group_key in _MEDIA_GROUP_BUFFERS:
            _MEDIA_GROUP_BUFFERS[group_key].append(message)
            return
        _MEDIA_GROUP_BUFFERS[group_key] = [message]
        try:
            await asyncio.sleep(_MEDIA_GROUP_COLLECT_DELAY)
        finally:
            collected = _MEDIA_GROUP_BUFFERS.pop(group_key, [message])
        payload = extract_media_group_payload(collected)
    else:
        payload = extract_broadcast_payload(message)

    user_data_manager: UserDataManager = manager.middleware_data.get("user_data_manager")
    target = manager.dialog_data.get("broadcast_target", "all")
    if target == "groups":
        from core.group_chat_manager import GroupChatManager

        gcm = GroupChatManager(user_data_manager.async_session_maker)
        all_users = await gcm.get_active_chat_ids()
    elif target in ("student", "teacher"):
        all_users = await user_data_manager.get_segment_user_ids(user_type=target)
    else:
        all_users = await user_data_manager.get_all_user_ids()
    manager.dialog_data["broadcast_payload"] = payload
    manager.dialog_data["broadcast_user_ids"] = all_users

    try:
        await send_broadcast_preview(message, payload)
    except TelegramBadRequest as e:
        err_text = str(e)
        lower_err = err_text.lower()
        if "too long" in lower_err:
            prefix = "❌ Telegram отклонил сообщение. Никому не отправлено."
            hint = "Превышен лимит длины Telegram (4096 символов для текста)."
        elif "url" in lower_err or "button" in lower_err:
            prefix = "❌ Telegram отклонил сообщение. Никому не отправлено."
            hint = "Некорректная ссылка в кнопке. Формат: <code>[Текст | https://example.com]</code>."
        else:
            prefix = "❌ Telegram не разобрал HTML. Сообщение никому не отправлено."
            hint = (
                "Проверьте HTML-теги. Допустимы: <code>&lt;b&gt;</code>, <code>&lt;i&gt;</code>, "
                "<code>&lt;u&gt;</code>, <code>&lt;s&gt;</code>, <code>&lt;code&gt;</code>, "
                '<code>&lt;pre&gt;</code>, <code>&lt;a href="https://..."&gt;</code>.'
            )
        await message.reply(
            f"{prefix}\n<code>{html.escape(err_text)}</code>\n\n{hint}",
            parse_mode="HTML",
        )
        return
    except Exception as e:
        logger.error("Broadcast preview failed: %s", e)
        await message.reply(f"❌ Не удалось показать превью: {e}\nРассылка не запущена.")
        return

    await manager.switch_to(Admin.confirm_send)


async def on_test_broadcast_self(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Отправляет превью-тест текущей рассылки в личку самому администратору."""
    payload = manager.dialog_data.get("broadcast_payload") or {}
    if not payload or not callback.from_user:
        await callback.answer("Нет данных рассылки", show_alert=True)
        return
    markup_json = _markup_json(payload.get("button"))
    kind = payload.get("kind")
    uid = callback.from_user.id
    if kind == "text":
        send_message_task.send(uid, payload.get("text") or "", markup_json)
    elif kind == "copy" and payload.get("from_chat_id") and payload.get("message_id"):
        copy_message_task.send(uid, payload["from_chat_id"], payload["message_id"])
    elif kind == "media_group" and payload.get("items"):
        send_media_group_task.send(
            uid,
            payload["items"],
            payload.get("caption") or "",
            payload.get("followup_text") or "",
            markup_json,
        )
    elif payload.get("file_id"):
        send_media_task.send(
            uid,
            str(kind or ""),
            str(payload["file_id"]),
            payload.get("caption") or "",
            payload.get("followup_text") or "",
            markup_json,
        )
    await callback.answer("🧪 Тест поставлен в очередь — придёт в личку!")


async def get_broadcast_confirm_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    payload = dialog_manager.dialog_data.get("broadcast_payload") or {}
    user_ids = dialog_manager.dialog_data.get("broadcast_user_ids") or []
    kind = payload.get("kind") or "text"
    target = dialog_manager.dialog_data.get("broadcast_target") or "all"
    if kind == "media_group":
        kind_label = f"альбом ({len(payload.get('items') or [])} медиа) с HTML-подписью"
    else:
        kind_label = _BROADCAST_KIND_LABELS.get(kind, kind)
    return {
        "recipient_count": len(user_ids),
        "kind_label": kind_label,
        "target_label": _BROADCAST_TARGET_LABELS.get(target, target),
    }


async def on_confirm_broadcast_send(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    bot = cast(Bot, manager.middleware_data.get("bot"))
    admin_id = callback.from_user.id
    udm = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    payload = manager.dialog_data.pop("broadcast_payload", None) or {}
    user_ids = list(manager.dialog_data.pop("broadcast_user_ids", None) or [])
    target = manager.dialog_data.get("broadcast_target") or "all"

    if not payload:
        await callback.answer("Нет данных рассылки", show_alert=True)
        await manager.switch_to(Admin.menu)
        return

    await callback.answer("🚀 Рассылка поставлена в очередь...")
    track_event(
        manager.middleware_data,
        admin_id,
        "domain",
        "broadcast",
        "broadcast_started",
        {"target": target, "kind": str(payload.get("kind") or "text"), "recipients": len(user_ids)},
    )
    markup_json = _markup_json(payload.get("button"))

    async def _process_broadcast():
        sent_count = 0
        kind = payload.get("kind")
        try:
            if kind == "text":
                template = payload.get("text") or ""
                needs_user_info = target != "groups" and _has_template_placeholders(template)
                for user_id in user_ids:
                    if not needs_user_info:
                        text = template
                    else:
                        user_info = await udm.get_full_user_info(user_id)
                        if not user_info:
                            continue
                        text = render_template(template, user_info)
                    if markup_json:
                        send_message_task.send(user_id, text, markup_json)
                    else:
                        send_message_task.send(user_id, text)
                    TASKS_SENT_TO_QUEUE.labels(actor_name="send_message_task").inc()
                    sent_count += 1
                    if sent_count % 50 == 0:
                        await asyncio.sleep(0)
            elif kind == "copy":
                from_chat_id = payload.get("from_chat_id")
                message_id = payload.get("message_id")
                if from_chat_id and message_id:
                    for user_id in user_ids:
                        copy_message_task.send(user_id, from_chat_id, message_id)
                        TASKS_SENT_TO_QUEUE.labels(actor_name="copy_message_task").inc()
                        sent_count += 1
                        if sent_count % 50 == 0:
                            await asyncio.sleep(0)
            elif kind == "media_group":
                items = payload.get("items") or []
                caption_template = payload.get("caption") or ""
                followup_template = payload.get("followup_text") or ""
                needs_mg_info = target != "groups" and (
                    _has_template_placeholders(caption_template) or _has_template_placeholders(followup_template)
                )
                if items:
                    for user_id in user_ids:
                        caption = caption_template
                        followup = followup_template
                        if needs_mg_info:
                            user_info = await udm.get_full_user_info(user_id)
                            if user_info:
                                if caption:
                                    caption = render_template(caption, user_info)
                                if followup:
                                    followup = render_template(followup, user_info)
                        send_media_group_task.send(user_id, items, caption, followup, markup_json)
                        TASKS_SENT_TO_QUEUE.labels(actor_name="send_media_group_task").inc()
                        sent_count += 1
                        if sent_count % 50 == 0:
                            await asyncio.sleep(0)
            else:
                file_id = payload.get("file_id")
                caption_template = payload.get("caption") or ""
                followup_template = payload.get("followup_text") or ""
                media_kind = str(kind or "")
                needs_media_info = target != "groups" and (
                    _has_template_placeholders(caption_template) or _has_template_placeholders(followup_template)
                )
                if file_id:
                    for user_id in user_ids:
                        caption = caption_template
                        followup = followup_template
                        if needs_media_info:
                            user_info = await udm.get_full_user_info(user_id)
                            if user_info:
                                if caption:
                                    caption = render_template(caption, user_info)
                                if followup:
                                    followup = render_template(followup, user_info)
                        if followup or markup_json:
                            send_media_task.send(user_id, media_kind, str(file_id), caption, followup, markup_json)
                        else:
                            send_media_task.send(user_id, media_kind, str(file_id), caption)
                        TASKS_SENT_TO_QUEUE.labels(actor_name="send_media_task").inc()
                        sent_count += 1
                        if sent_count % 50 == 0:
                            await asyncio.sleep(0)

            await bot.send_message(admin_id, f"✅ Рассылка запущена. Поставлено задач: {sent_count}")
        except Exception as e:
            await bot.send_message(admin_id, f"❌ Ошибка при рассылке: {html.escape(str(e), quote=False)}")

    _spawn_background_task(_process_broadcast())
    await manager.switch_to(Admin.menu)


async def _get_exam_redis(manager: DialogManager) -> Any:
    redis_client = manager.middleware_data.get("redis_client")
    if redis_client is not None:
        return redis_client
    udm = manager.middleware_data.get("user_data_manager")
    if udm and hasattr(udm, "_get_redis_client"):
        return await udm._get_redis_client()
    return None


def _pick_exam_sample_group(exam_data: dict[str, Any], preferred_group: str | None) -> str | None:
    groups = exam_data.get("groups") or {}
    pref_up = str(preferred_group or "").strip().upper()
    if pref_up and (groups.get(pref_up) or {}).get("exams"):
        return pref_up
    if (groups.get("О735Б") or {}).get("exams"):
        return "О735Б"
    return next((grp for grp, entry in groups.items() if (entry or {}).get("exams")), None)


async def get_exam_broadcast_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """Готовит статус кэша расписания экзаменов и статистику охвата студентов."""
    redis_client = await _get_exam_redis(dialog_manager)
    exam_data = await load_exam_schedule(redis_client)
    udm = cast(UserDataManager | None, dialog_manager.middleware_data.get("user_data_manager"))

    if not exam_data:
        return {
            "exam_status_text": (
                "🎓 <b>Рассылка экзаменов по группам</b>\n\n"
                "Статус: <b>не загружено</b>\n"
                "Нажмите «🔄 Обновить с сайта», чтобы распарсить расписание с "
                "<code>voenmeh.ru/obrazovanie/exam/</code>."
            ),
            "has_exam_data": False,
            "matched_count": 0,
        }

    groups = exam_data.get("groups") or {}
    matched_count = 0
    matched_groups: set[str] = set()
    unique_cards: set[tuple[str, str, str]] = set()
    if udm and hasattr(udm, "get_alive_students_with_group_theme_lang"):
        students = await udm.get_alive_students_with_group_theme_lang()
        for _, grp, theme, lang in students:
            grp_up = str(grp or "").strip().upper()
            if (groups.get(grp_up) or {}).get("exams"):
                matched_count += 1
                matched_groups.add(grp_up)
                unique_cards.add((grp_up, theme or "standard", lang or "ru"))

    updated_raw = str(exam_data.get("updated_at") or "")[:19].replace("T", " ")
    text = (
        "🎓 <b>Персональная рассылка экзаменов</b>\n\n"
        f"• Групп в Excel: <b>{exam_data.get('total_groups', len(groups))}</b> "
        f"(экзаменов: <b>{exam_data.get('total_exams', 0)}</b>)\n"
        f"• Начало сессии по умолч.: <code>{html.escape(str(exam_data.get('default_session_start') or '—'))}</code>\n"
        f"• Обновлено: <code>{html.escape(updated_raw or '—')}</code>\n"
        f"• Получателей в боте: <b>{matched_count}</b> чел. "
        f"(<b>{len(matched_groups)}</b> групп · <b>{len(unique_cards)}</b> уник. картинок под темы)\n\n"
        "<i>Каждый студент получит картинку со своими экзаменами в его теме бота и кнопку «📤 Поделиться с группой».</i>"
    )
    return {
        "exam_status_text": text,
        "has_exam_data": matched_count > 0,
        "matched_count": matched_count,
    }


async def on_exam_refresh(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Скачивает и парсит актуальное расписание экзаменов с сайта ВОЕНМЕХ."""
    await callback.answer("⏳ Загружаю расписание экзаменов...")
    redis_client = await _get_exam_redis(manager)
    payload = await refresh_exam_schedule(redis_client)
    tm = manager.middleware_data.get("manager")
    if tm is not None:
        tm._exam_schedule_cache = None
    cb_msg: Any = callback.message
    if not payload:
        await cb_msg.answer("❌ Не удалось загрузить расписание экзаменов с сайта.")
        return
    await cb_msg.answer(
        f"✅ Расписание экзаменов обновлено: <b>{payload.get('total_groups', 0)}</b> групп, "
        f"<b>{payload.get('total_exams', 0)}</b> экзаменов.",
        parse_mode="HTML",
    )


async def on_exam_test_self(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Отправляет админу тестовую карточку расписания экзаменов в его теме."""
    redis_client = await _get_exam_redis(manager)
    exam_data = await load_exam_schedule(redis_client)
    if not exam_data:
        await callback.answer("Сначала обновите расписание экзаменов", show_alert=True)
        return
    udm = cast(UserDataManager | None, manager.middleware_data.get("user_data_manager"))
    admin_id = callback.from_user.id
    preferred = await udm.get_user_group(admin_id) if udm else None
    sample_group = _pick_exam_sample_group(exam_data, preferred)
    if not sample_group:
        await callback.answer("В кэше нет групп с экзаменами", show_alert=True)
        return
    admin_theme = (await udm.get_user_theme(admin_id)) if udm and hasattr(udm, "get_user_theme") else "standard"
    admin_lang = (await udm.get_user_language(admin_id)) if udm and hasattr(udm, "get_user_language") else "ru"
    lang = admin_lang or "ru"
    markup_json = _markup_json(
        {"text": i18n.get("btn_share_group", lang=lang), "url": build_exam_share_url(sample_group, lang=lang)}
    )
    send_exam_card_task.send(admin_id, sample_group, admin_theme or "standard", lang, True, markup_json)
    await callback.answer(f"🧪 Тест для {sample_group} (тема: {admin_theme or 'standard'}) поставлен в очередь!")


async def on_exam_confirm_send(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Запускает массовую персонализированную рассылку карточек экзаменов по группам и темам."""
    redis_client = await _get_exam_redis(manager)
    exam_data = await load_exam_schedule(redis_client)
    udm = cast(UserDataManager | None, manager.middleware_data.get("user_data_manager"))
    if not exam_data or not udm:
        await callback.answer("Нет данных для рассылки", show_alert=True)
        return

    groups_map = exam_data.get("groups") or {}
    students = await udm.get_alive_students_with_group_theme_lang()
    recipients = sorted(
        (
            (uid, str(grp).strip().upper(), theme or "standard", lang or "ru")
            for uid, grp, theme, lang in students
            if (groups_map.get(str(grp or "").strip().upper()) or {}).get("exams")
        ),
        key=lambda item: (item[1], item[2], item[3]),
    )
    if not recipients:
        await callback.answer("Нет подходящих получателей", show_alert=True)
        return

    bot = cast(Bot, manager.middleware_data.get("bot"))
    admin_id = callback.from_user.id
    broadcast_id = f"exams:{uuid.uuid4().hex[:12]}"
    track_event(
        manager.middleware_data,
        admin_id,
        "domain",
        "broadcast",
        "broadcast_started",
        {"target": "exams", "kind": "exam_card", "recipients": len(recipients), "broadcast_id": broadcast_id},
    )
    await callback.answer("🚀 Персональная рассылка карточек экзаменов запущена...")

    async def _process_exam_broadcast() -> None:
        sent_count = 0
        markup_cache: dict[tuple[str, str], str | None] = {}
        try:
            for uid, grp_up, theme, lang in recipients:
                markup_key = (grp_up, lang)
                if markup_key not in markup_cache:
                    markup_cache[markup_key] = _markup_json(
                        {
                            "text": i18n.get("btn_share_group", lang=lang),
                            "url": build_exam_share_url(grp_up, lang=lang),
                        }
                    )
                send_exam_card_task.send(uid, grp_up, theme, lang, True, markup_cache[markup_key], broadcast_id=broadcast_id)
                TASKS_SENT_TO_QUEUE.labels(actor_name="send_exam_card_task").inc()
                sent_count += 1
                if sent_count % 50 == 0:
                    await asyncio.sleep(0)
            await bot.send_message(
                admin_id,
                f"✅ Персональная рассылка карточек экзаменов поставлена в очередь для <b>{sent_count}</b> студентов.",
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.error("Exam broadcast error: %s", exc)
            await bot.send_message(admin_id, f"❌ Ошибка рассылки экзаменов: {html.escape(str(exc))}")

    _spawn_background_task(_process_exam_broadcast())
    await manager.switch_to(Admin.menu)


async def get_growth_dashboard_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """Готовит данные для экрана «Виральность и рост» в /admin."""
    udm = dialog_manager.middleware_data.get("user_data_manager")
    session_factory = dialog_manager.middleware_data.get("session_factory") or getattr(udm, "async_session_maker", None)
    days = int(dialog_manager.dialog_data.get("growth_period", 7) or 7)
    if not session_factory:
        text = "❌ База данных недоступна."
    else:
        text = await build_growth_virality_report(session_factory, days=days)
    return {
        "growth_text": text,
        "period": days,
        "periods": [("7 дн.", 7), ("30 дн.", 30)],
    }


async def on_growth_period_selected(callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str) -> None:
    manager.dialog_data["growth_period"] = int(item_id)


def _format_small_group_invite_text(group: str, count: int) -> str:
    safe_group = html.escape(group)
    return (
        f"👥 <b>В твоей группе {safe_group} в боте пока только {count} чел.</b>\n\n"
        "Закинь бота прямо в учебную беседу группы — он будет сам присылать пары на завтра, "
        "изменения расписания и даты экзаменов без спама меню.\n\n"
        "👇 Нажми кнопку ниже и выбери чат вашей группы:"
    )


async def get_small_groups_broadcast_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """Готовит статус сегментированной рассылки «Однокурсники 2.0» для групп < 8 человек."""
    udm = cast(UserDataManager | None, dialog_manager.middleware_data.get("user_data_manager"))
    rows = await udm.get_small_groups_students(max_group_size=7) if (udm and hasattr(udm, "get_small_groups_students")) else []
    groups_cnt = len({g for _, g, _, _ in rows})
    text = (
        "👥 <b>Связка «Однокурсники 2.0» (группы &lt; 8 чел.)</b>\n\n"
        f"• Неполных групп: <b>{groups_cnt}</b>\n"
        f"• Студентов-проводников в боте: <b>{len(rows)}</b>\n\n"
        "<i>Каждому уйдёт персональное сообщение с числом одногруппников в боте "
        "и кнопкой «➕ В беседу группы» (1-клик ?startgroup).</i>"
    )
    return {
        "small_groups_status": text,
        "has_small_groups": len(rows) > 0,
        "matched_count": len(rows),
    }


async def on_small_groups_test_self(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    udm = cast(UserDataManager | None, manager.middleware_data.get("user_data_manager"))
    admin_id = callback.from_user.id
    grp = (await udm.get_user_group(admin_id)) if udm else None
    sample_group = grp or "О735Б"
    lang = ((await udm.get_user_language(admin_id)) if udm else None) or "ru"
    markup_json = _markup_json(
        {"text": i18n.get("btn_add_to_group_chat", lang=lang), "url": build_startgroup_url(sample_group)}
    )
    send_message_task.send(admin_id, _format_small_group_invite_text(sample_group, 2), markup_json)
    await callback.answer(f"🧪 Тест для {sample_group} поставлен в очередь!")


async def on_small_groups_confirm_send(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    udm = cast(UserDataManager | None, manager.middleware_data.get("user_data_manager"))
    rows = await udm.get_small_groups_students(max_group_size=7) if (udm and hasattr(udm, "get_small_groups_students")) else []
    if not rows:
        await callback.answer("Нет подходящих получателей", show_alert=True)
        return
    bot = cast(Bot, manager.middleware_data.get("bot"))
    admin_id = callback.from_user.id
    track_event(
        manager.middleware_data,
        admin_id,
        "domain",
        "broadcast",
        "broadcast_started",
        {"target": "small_groups_chat_invite", "recipients": len(rows)},
    )
    await callback.answer("🚀 Рассылка «Однокурсники 2.0» запущена...")

    async def _process_small_groups() -> None:
        sent_count = 0
        markup_cache: dict[tuple[str, str], str | None] = {}
        try:
            for uid, grp, cnt, lang in rows:
                m_key = (grp, lang)
                if m_key not in markup_cache:
                    markup_cache[m_key] = _markup_json(
                        {"text": i18n.get("btn_add_to_group_chat", lang=lang), "url": build_startgroup_url(grp)}
                    )
                send_message_task.send(uid, _format_small_group_invite_text(grp, cnt), markup_cache[m_key])
                TASKS_SENT_TO_QUEUE.labels(actor_name="send_message_task").inc()
                sent_count += 1
                if sent_count % 50 == 0:
                    await asyncio.sleep(0)
            await bot.send_message(
                admin_id,
                f"✅ Рассылка «Однокурсники 2.0» поставлена в очередь для <b>{sent_count}</b> студентов.",
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.error("Small groups broadcast error: %s", exc)
            await bot.send_message(admin_id, f"❌ Ошибка рассылки неполных групп: {html.escape(str(exc))}")

    _spawn_background_task(_process_small_groups())
    await manager.switch_to(Admin.menu)


async def get_wrapped_broadcast_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """Готовит статус ручного запуска рассылки Voenmeh Wrapped 2026."""
    udm = cast(UserDataManager | None, dialog_manager.middleware_data.get("user_data_manager"))
    students = await udm.get_alive_students_with_group_theme_lang() if udm else []
    groups_cnt = len({str(g).strip().upper() for _, g, _, _ in students if g})
    text = (
        "✨ <b>Рассылка Voenmeh Wrapped 2026</b>\n\n"
        f"• Студентов с группой: <b>{len(students)}</b>\n"
        f"• Уникальных групп: <b>{groups_cnt}</b>\n\n"
        "<i>Каждому студенту уйдёт персональная карточка итогов семестра в его теме "
        "с кнопкой «📤 Поделиться итогами». Сначала нажми «🧪 Тест себе»!</i>"
    )
    return {
        "wrapped_status": text,
        "has_wrapped_targets": len(students) > 0,
        "matched_count": len(students),
    }


async def on_wrapped_test_self(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Отправляет админу тестовую карточку Voenmeh Wrapped 2026."""
    udm = cast(UserDataManager | None, manager.middleware_data.get("user_data_manager"))
    admin_id = callback.from_user.id
    grp = (await udm.get_user_group(admin_id)) if udm else None
    sample_group = str(grp or "О735Б").strip().upper()
    theme = ((await udm.get_user_theme(admin_id)) if udm else None) or "standard"
    lang = ((await udm.get_user_language(admin_id)) if udm else None) or "ru"
    cnt, rank = 0, 0
    days_in_bot, theme_share_pct = 0, 0.0
    if udm and hasattr(udm, "get_group_social_stats"):
        gs = await udm.get_group_social_stats(sample_group)
        if isinstance(gs, tuple) and len(gs) == 2:
            cnt, rank = int(gs[0]), int(gs[1])
    if udm and hasattr(udm, "get_user_wrapped_personal"):
        personal = await udm.get_user_wrapped_personal(admin_id, theme)
        if isinstance(personal, tuple) and len(personal) == 2:
            days_in_bot, theme_share_pct = int(personal[0]), float(personal[1])
    send_wrapped_card_task.send(admin_id, sample_group, theme, lang, cnt, rank, 0, days_in_bot, theme_share_pct)
    await callback.answer(f"🧪 Тест Wrapped для {sample_group} поставлен в очередь!")


async def on_wrapped_confirm_send(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Запускает ручную массовую рассылку карточек Voenmeh Wrapped 2026."""
    udm = cast(UserDataManager | None, manager.middleware_data.get("user_data_manager"))
    students = await udm.get_alive_students_with_group_theme_lang() if udm else []
    recipients = sorted(
        ((uid, str(grp).strip().upper(), theme or "standard", lang or "ru") for uid, grp, theme, lang in students if grp),
        key=lambda item: (item[1], item[2], item[3]),
    )
    if not recipients:
        await callback.answer("Нет подходящих получателей", show_alert=True)
        return
    group_counts = Counter(grp for _, grp, _, _ in recipients)
    ranked_groups = sorted(group_counts.items(), key=lambda item: (-item[1], item[0]))
    group_ranks = {grp: idx for idx, (grp, _) in enumerate(ranked_groups, 1)}
    theme_counts = Counter(theme for _, _, theme, _ in recipients)
    total_recipients = len(recipients)
    raw_days = (
        await udm.get_alive_students_registration_days()
        if udm and hasattr(udm, "get_alive_students_registration_days")
        else {}
    )
    days_map = raw_days if isinstance(raw_days, dict) else {}
    bot = cast(Bot, manager.middleware_data.get("bot"))
    admin_id = callback.from_user.id
    broadcast_id = f"wrapped:{uuid.uuid4().hex[:12]}"
    track_event(
        manager.middleware_data,
        admin_id,
        "domain",
        "broadcast",
        "broadcast_started",
        {"target": "wrapped_2026", "recipients": total_recipients, "broadcast_id": broadcast_id},
    )
    await callback.answer("🚀 Рассылка Voenmeh Wrapped 2026 запущена...")

    async def _process_wrapped_broadcast() -> None:
        sent_count = 0
        try:
            for uid, grp_up, theme, lang in recipients:
                grp_cnt = group_counts.get(grp_up, 0)
                grp_rank = group_ranks.get(grp_up, 0)
                theme_pct = round(100.0 * theme_counts.get(theme, 0) / total_recipients, 1)
                send_wrapped_card_task.send(
                    uid,
                    grp_up,
                    theme,
                    lang,
                    grp_cnt,
                    grp_rank,
                    0,
                    int(days_map.get(uid, 0)),
                    theme_pct,
                    broadcast_id=broadcast_id,
                )
                TASKS_SENT_TO_QUEUE.labels(actor_name="send_wrapped_card_task").inc()
                sent_count += 1
                if sent_count % 50 == 0:
                    await asyncio.sleep(0)
            await bot.send_message(
                admin_id,
                f"✅ Voenmeh Wrapped 2026 поставлен в очередь для <b>{sent_count}</b> студентов.",
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.error("Wrapped broadcast error: %s", exc)
            await bot.send_message(admin_id, f"❌ Ошибка рассылки Wrapped: {html.escape(str(exc))}")

    _spawn_background_task(_process_wrapped_broadcast())
    await manager.switch_to(Admin.menu)


async def on_user_id_input(message: Message, widget: ManagedTextInput[str], manager: DialogManager, data: str) -> None:
    try:
        user_id = int(cast(str, message.text))
    except (ValueError, TypeError):
        await message.answer("❌ ID пользователя должно быть числом.")
        return

    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    user_info = await user_data_manager.get_full_user_info(user_id)

    if not user_info:
        await message.answer(f"❌ Пользователь с ID <code>{user_id}</code> не найден в базе.")
        return

    manager.dialog_data["found_user_info"] = {
        "user_id": user_info.user_id,
        "username": user_info.username,
        "group": user_info.group,
        "reg_date": user_info.registration_date.strftime("%Y-%m-%d %H:%M") if user_info.registration_date else "N/A",
        "last_active": user_info.last_active_date.strftime("%Y-%m-%d %H:%M") if user_info.last_active_date else "N/A",
    }
    await manager.switch_to(Admin.user_manage)


async def on_new_group_input(message: Message, widget: ManagedTextInput[str], manager: DialogManager, data: str) -> None:
    new_group = (message.text or "").upper()
    timetable_manager = cast(TimetableManager, manager.middleware_data.get("manager"))

    if new_group not in timetable_manager._schedules:
        await message.answer(f"❌ Группа <b>{html.escape(new_group)}</b> не найдена в расписании.")
        return

    user_id = manager.dialog_data["found_user_info"]["user_id"]
    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))

    await user_data_manager.set_user_group(user_id, new_group)
    await user_data_manager.set_user_type(user_id, "student")
    await message.answer(
        f"✅ Группа для пользователя <code>{user_id}</code> успешно изменена на <b>{html.escape(new_group)}</b>."
    )

    manager.dialog_data["found_user_info"]["group"] = new_group
    await manager.switch_to(Admin.user_manage)


async def get_user_manage_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    user_info = dialog_manager.dialog_data.get("found_user_info", {})
    if not user_info:
        return {}

    return {
        "user_info_text": (
            f"👤 <b>Пользователь:</b> <code>{user_info.get('user_id')}</code> "
            f"(@{html.escape(str(user_info.get('username')))})\n"
            f"🎓 <b>Группа:</b> {html.escape(str(user_info.get('group') or 'Не установлена'))}\n"
            f"📅 <b>Регистрация:</b> {html.escape(str(user_info.get('reg_date')))}\n"
            f"🏃‍♂️ <b>Последняя активность:</b> {html.escape(str(user_info.get('last_active')))}"
        )
    }


async def get_semester_settings_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """Получает данные для окна настроек семестров."""
    session_factory = dialog_manager.middleware_data.get("session_factory")
    if not session_factory:
        return {"semester_settings_text": "❌ Ошибка: не удалось подключиться к базе данных."}

    settings_manager = SemesterSettingsManager(session_factory)
    settings_text = await settings_manager.get_formatted_settings()

    return {"semester_settings_text": settings_text}


async def on_force_update_schedule(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Принудительное обновление расписания."""
    bot = cast(Bot, manager.middleware_data.get("bot"))
    admin_id = callback.from_user.id
    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    redis_client: Any = manager.middleware_data.get("redis_client")

    from bot.scheduler import monitor_schedule_changes
    from core import parser
    from core.config import REDIS_SCHEDULE_HASH_KEY

    await callback.answer("🚀 Запущено принудительное обновление...", show_alert=False)

    async def _process_force_update():
        try:
            await bot.send_message(admin_id, "🔄 <b>Принудительное обновление</b>\n\n1. Сбрасываю хеш и кэш заголовков...")
            # Сбрасываем хеш в Redis, чтобы бот "увидел" изменения
            await redis_client.delete(REDIS_SCHEDULE_HASH_KEY)
            # Сбрасываем заголовки ETag/Last-Modified и кэш voenmeh.su, чтобы сервер не вернул 304
            parser._LAST_ETAG = None
            parser._LAST_MODIFIED = None
            parser._LAST_VOENMEH_SU_UPDATED_AT = None

            await bot.send_message(admin_id, "2. Запрашиваю и обрабатываю новое расписание (это может занять время)...")
            await monitor_schedule_changes(user_data_manager, redis_client, bot)

            await bot.send_message(
                admin_id,
                "✅ <b>Обновление завершено!</b>\nЕсли были изменения, уведомления отправлены админам.",
            )
        except Exception as e:
            await bot.send_message(admin_id, f"❌ Критическая ошибка при обновлении: {html.escape(str(e), quote=False)}")

    _spawn_background_task(_process_force_update())


async def on_clear_cache(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    bot = cast(Bot, manager.middleware_data.get("bot"))
    admin_id = callback.from_user.id

    await callback.answer("🧹 Очищаю кэш картинок...")

    # Получаем информацию о кэше до очистки
    cache_info_before = await get_cache_info()

    # Очищаем кэш
    await cleanup_old_cache()

    # Получаем информацию о кэше после очистки
    cache_info_after = await get_cache_info()

    if "error" in cache_info_before or "error" in cache_info_after:
        await bot.send_message(admin_id, "❌ Ошибка при работе с кэшем")
        return

    freed_space = cache_info_before["total_size_mb"] - cache_info_after["total_size_mb"]
    freed_files = cache_info_before["total_files"] - cache_info_after["total_files"]

    # Формируем список файлов для отображения (ограничиваем до 5 файлов)
    files_before = cache_info_before.get("files", [])

    # Показываем только первые 5 файлов
    files_to_show = files_before[:5]
    files_text_before = (
        "\n".join([f"   • {html.escape(str(f), quote=False)}" for f in files_to_show]) if files_to_show else "   • Нет файлов"
    )
    if len(files_before) > 5:
        files_text_before += f"\n   ... и еще {len(files_before) - 5} файлов"

    # Добавляем информацию о Redis кэше
    redis_before = cache_info_before.get("redis_keys", 0)
    redis_after = cache_info_after.get("redis_keys", 0)
    redis_freed = redis_before - redis_after

    message = (
        f"✅ <b>Кэш очищен!</b>\n\n"
        f"📊 <b>До очистки:</b>\n"
        f"   • Файлов: {cache_info_before['total_files']}\n"
        f"   • Размер файлов: {cache_info_before['total_size_mb']} MB\n"
        f"   • Redis ключей: {redis_before}\n"
        f"   • Файлы:\n{files_text_before}\n\n"
        f"🧹 <b>После очистки:</b>\n"
        f"   • Файлов: {cache_info_after['total_files']}\n"
        f"   • Размер файлов: {cache_info_after['total_size_mb']} MB\n"
        f"   • Redis ключей: {redis_after}\n\n"
        f"💾 <b>Освобождено:</b>\n"
        f"   • Файлов: {freed_files}\n"
        f"   • Места: {freed_space} MB\n"
        f"   • Redis ключей: {redis_freed}"
    )

    await bot.send_message(admin_id, message, parse_mode="HTML")


async def on_cancel_generation(callback: CallbackQuery) -> None:
    """Отменяет генерацию изображений."""
    from core.config import ADMIN_IDS

    if not callback.from_user or not ADMIN_IDS or callback.from_user.id not in ADMIN_IDS:
        await callback.answer("⛔ Доступ запрещён", show_alert=True)
        return

    admin_id = callback.from_user.id

    if admin_id in active_generations:
        active_generations[admin_id]["cancelled"] = True
        await callback.answer("⏹️ Отмена генерации...")

        # Обновляем сообщение
        try:
            cb_msg: Any = callback.message
            await cb_msg.edit_text(
                "⏹️ <b>Генерация отменена</b>\n\n" "Процесс остановлен пользователем.",
                parse_mode="HTML",
            )
        except Exception:
            pass

        # Удаляем из активных генераций безопасно (защита от повторного клика)
        active_generations.pop(admin_id, None)
    else:
        await callback.answer("❌ Нет активной генерации для отмены")


# --- Функция отправки сообщения пользователю ---
async def on_send_message_to_user(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Переход к вводу сообщения для отправки пользователю."""
    await manager.switch_to(Admin.send_message_text)


async def on_message_to_user_input(message: Message, message_input: MessageInput, manager: DialogManager) -> None:
    """Обработчик ввода сообщения для отправки пользователю."""
    bot = cast(Bot, manager.middleware_data.get("bot"))
    user_id = manager.dialog_data.get("found_user_info", {}).get("user_id")

    if not user_id:
        await message.answer("❌ Ошибка: пользователь не найден")
        await manager.switch_to(Admin.enter_user_id)
        return

    try:
        # Отправляем сообщение пользователю
        if message.content_type == ContentType.TEXT:
            await bot.send_message(user_id, message.text or "")
        else:
            # Копируем медиа-сообщение
            await bot.copy_message(
                chat_id=user_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )

        await message.answer(f"✅ Сообщение отправлено пользователю {user_id}")
        await manager.switch_to(Admin.user_manage)
    except Exception as e:
        await message.answer(f"❌ Ошибка при отправке: {html.escape(str(e), quote=False)}")


async def on_admin_dialog_start(start_data: object, manager: DialogManager) -> None:
    user = getattr(manager.event, "from_user", None)
    if not user or user.id not in ADMIN_IDS:
        await manager.done()


admin_dialog = Dialog(
    # Главный экран: разделы
    Window(
        Const("👑 <b>Админ-панель</b>\n\nВыберите раздел:"),
        Row(
            SwitchTo(
                Const("📬 Рассылки"),
                id="section_broadcasts",
                state=Admin.broadcast_menu,
            ),
            SwitchTo(
                Const("🧪 Диагностика"),
                id="section_diagnostics",
                state=Admin.diagnostics_menu,
            ),
        ),
        Row(
            SwitchTo(Const("🧹 Кэш и генерация"), id="section_cache", state=Admin.cache_menu),
            SwitchTo(
                Const("⚙️ Настройки"),
                id="section_settings",
                state=Admin.semester_settings,
            ),
        ),
        Row(
            SwitchTo(Const("👤 Пользователи"), id="section_users", state=Admin.enter_user_id),
            SwitchTo(Const("✏️ Коррекция расписания"), id="section_override", state=Admin.schedule_override),
        ),
        Row(
            SwitchTo(Const("📊 Статистика"), id=WidgetIds.STATS, state=Admin.stats),
            SwitchTo(Const("💾 Бэкапы"), id="section_backups", state=Admin.backup_menu),
        ),
        Row(
            SwitchTo(Const("📢 Обязательная подписка"), id="section_sub_filter", state=Admin.sub_filter_menu),
        ),
        state=Admin.menu,
        parse_mode="HTML",
    ),
    # Раздел: Рассылки
    Window(
        Const("📬 Раздел ‘Рассылки’"),
        Button(Const("📣 Всем пользователям"), id="go_broadcast_all", on_click=on_broadcast_target_selected),
        Button(Const("🎓 Только студентам (группам)"), id="go_broadcast_students", on_click=on_broadcast_target_selected),
        Button(Const("🧑‍🏫 Только преподавателям"), id="go_broadcast_teachers", on_click=on_broadcast_target_selected),
        Button(Const("👥 Групповым чатам (беседам)"), id="go_broadcast_groups", on_click=on_broadcast_target_selected),
        SwitchTo(Const("🎯 Сегментированная"), id="go_segment", state=Admin.segment_menu),
        SwitchTo(Const("🎓 Рассылка экзаменов (по группам)"), id="go_exam_broadcast", state=Admin.exam_broadcast_menu),
        SwitchTo(
            Const("👥 Беседы неполных групп (< 8)"),
            id="go_small_groups_broadcast",
            state=Admin.small_groups_broadcast_menu,
        ),
        SwitchTo(
            Const("✨ Рассылка Wrapped 2026"),
            id="go_wrapped_broadcast",
            state=Admin.wrapped_broadcast_menu,
        ),
        SwitchTo(Const("◀️ Назад к разделам"), id="back_sections_broadcasts", state=Admin.menu),
        state=Admin.broadcast_menu,
    ),
    Window(
        Format("{exam_status_text}"),
        Button(Const("🔄 Обновить с сайта"), id="exam_refresh_btn", on_click=on_exam_refresh),
        Button(Const("🧪 Тест себе"), id="exam_test_btn", on_click=on_exam_test_self, when="has_exam_data"),
        SwitchTo(
            Const("🚀 Отправить всем группам"),
            id="exam_go_confirm",
            state=Admin.exam_broadcast_confirm,
            when="has_exam_data",
        ),
        SwitchTo(Const("◀️ Назад"), id="exam_back_broadcasts", state=Admin.broadcast_menu),
        getter=get_exam_broadcast_data,
        state=Admin.exam_broadcast_menu,
        parse_mode="HTML",
    ),
    Window(
        Format(
            "⚠️ <b>Подтверждение рассылки экзаменов</b>\n\n"
            "Каждому из <b>{matched_count}</b> студентов уйдёт персональное расписание его группы "
            "с кнопкой «📤 Поделиться с группой».\n\n"
            "Запустить рассылку?"
        ),
        Button(Const("✅ Подтвердить отправку"), id="exam_confirm_send_btn", on_click=on_exam_confirm_send),
        SwitchTo(Const("◀️ Отмена"), id="exam_cancel_confirm", state=Admin.exam_broadcast_menu),
        getter=get_exam_broadcast_data,
        state=Admin.exam_broadcast_confirm,
        parse_mode="HTML",
    ),
    # Раздел: Диагностика
    Window(
        Const("🧪 Раздел ‘Диагностика’"),
        Button(
            Const("⚙️ Тест утренней"),
            id=WidgetIds.TEST_MORNING,
            on_click=on_test_morning,
        ),
        Button(
            Const("⚙️ Тест вечерней"),
            id=WidgetIds.TEST_EVENING,
            on_click=on_test_evening,
        ),
        Button(
            Const("🧪 Тест напоминаний"),
            id=WidgetIds.TEST_REMINDERS,
            on_click=on_test_reminders_for_week,
        ),
        Button(Const("🧪 Тест алёрта"), id="test_alert2", on_click=on_test_alert),
        SwitchTo(Const("◀️ Назад к разделам"), id="back_sections_diag", state=Admin.menu),
        state=Admin.diagnostics_menu,
    ),
    # Раздел: Кэш и генерация
    Window(
        Const("🧹 Раздел 'Кэш и генерация'"),
        Button(Const("🗑️ Очистить кэш картинок"), id="clear_cache2", on_click=on_clear_cache),
        Button(
            Const("🔄 Обновить расписание"),
            id="force_update_sched",
            on_click=on_force_update_schedule,
        ),
        Button(
            Const("👥 Проверить выпустившиеся группы"),
            id="check_graduated2",
            on_click=on_check_graduated_groups,
        ),
        SwitchTo(Const("◀️ Назад к разделам"), id="back_sections_cache", state=Admin.menu),
        state=Admin.cache_menu,
    ),
    Window(
        Format("{stats_text}"),
        Row(
            Select(
                Jinja("{% if item[1] == period %}" "🔘 {{ item[0] }}" "{% else %}" "⚪️ {{ item[0] }}" "{% endif %}"),
                id="select_stats_period",
                item_id_getter=lambda item: str(item[1]),
                items="periods",
                on_click=on_period_selected,
            )
        ),
        Row(
            Button(Const("📈 График динамики"), id="stats_send_chart", on_click=on_send_stats_chart),
            SwitchTo(Const("🔎 Аналитика событий"), id="stats_to_analytics", state=Admin.analytics),
        ),
        Row(
            SwitchTo(Const("🚀 Виральность и рост"), id="stats_to_growth", state=Admin.growth_dashboard),
        ),
        SwitchTo(Const("◀️ В админ-панель"), id="stats_back", state=Admin.menu),
        getter=get_stats_data,
        state=Admin.stats,
        parse_mode="HTML",
    ),
    Window(
        Format("{analytics_text}"),
        Row(
            Select(
                Jinja("{% if item[1] == period %}" "🔘 {{ item[0] }}" "{% else %}" "⚪️ {{ item[0] }}" "{% endif %}"),
                id="select_analytics_period",
                item_id_getter=lambda item: str(item[1]),
                items="periods",
                on_click=on_analytics_period_selected,
            )
        ),
        Row(
            SwitchTo(Const("◀️ К статистике"), id="analytics_to_stats", state=Admin.stats),
            SwitchTo(Const("🏠 Админ-панель"), id="analytics_back_menu", state=Admin.menu),
        ),
        getter=get_analytics_data,
        state=Admin.analytics,
        parse_mode="HTML",
    ),
    Window(
        Format("{growth_text}"),
        Row(
            Select(
                Jinja("{% if item[1] == period %}" "🔘 {{ item[0] }}" "{% else %}" "⚪️ {{ item[0] }}" "{% endif %}"),
                id="select_growth_period",
                item_id_getter=lambda item: str(item[1]),
                items="periods",
                on_click=on_growth_period_selected,
            )
        ),
        Row(
            SwitchTo(Const("◀️ К статистике"), id="growth_to_stats", state=Admin.stats),
            SwitchTo(Const("🏠 Админ-панель"), id="growth_back_menu", state=Admin.menu),
        ),
        getter=get_growth_dashboard_data,
        state=Admin.growth_dashboard,
        parse_mode="HTML",
    ),
    Window(
        Format("{small_groups_status}"),
        Button(Const("🧪 Тест себе"), id="sg_test_btn", on_click=on_small_groups_test_self),
        SwitchTo(
            Const("🚀 Отправить неполным группам"),
            id="sg_go_confirm",
            state=Admin.small_groups_broadcast_confirm,
            when="has_small_groups",
        ),
        SwitchTo(Const("◀️ Назад"), id="sg_back_broadcasts", state=Admin.broadcast_menu),
        getter=get_small_groups_broadcast_data,
        state=Admin.small_groups_broadcast_menu,
        parse_mode="HTML",
    ),
    Window(
        Format(
            "⚠️ <b>Подтверждение рассылки «Однокурсники 2.0»</b>\n\n"
            "Каждому из <b>{matched_count}</b> студентов (в группах &lt; 8 чел.) уйдёт приглашение "
            "подключить бота в учебную беседу в 1 клик.\n\n"
            "Запустить рассылку?"
        ),
        Button(Const("✅ Подтвердить отправку"), id="sg_confirm_send_btn", on_click=on_small_groups_confirm_send),
        SwitchTo(Const("◀️ Отмена"), id="sg_cancel_confirm", state=Admin.small_groups_broadcast_menu),
        getter=get_small_groups_broadcast_data,
        state=Admin.small_groups_broadcast_confirm,
        parse_mode="HTML",
    ),
    Window(
        Format("{wrapped_status}"),
        Button(Const("🧪 Тест себе"), id="wrapped_test_btn", on_click=on_wrapped_test_self),
        SwitchTo(
            Const("🚀 Отправить Wrapped всем"),
            id="wrapped_go_confirm",
            state=Admin.wrapped_broadcast_confirm,
            when="has_wrapped_targets",
        ),
        SwitchTo(Const("◀️ Назад"), id="wrapped_back_broadcasts", state=Admin.broadcast_menu),
        getter=get_wrapped_broadcast_data,
        state=Admin.wrapped_broadcast_menu,
        parse_mode="HTML",
    ),
    Window(
        Format(
            "⚠️ <b>Подтверждение рассылки Voenmeh Wrapped 2026</b>\n\n"
            "Каждому из <b>{matched_count}</b> студентов уйдёт карточка итогов семестра в его теме.\n\n"
            "Запустить рассылку?"
        ),
        Button(Const("✅ Подтвердить отправку"), id="wrapped_confirm_send_btn", on_click=on_wrapped_confirm_send),
        SwitchTo(Const("◀️ Отмена"), id="wrapped_cancel_confirm", state=Admin.wrapped_broadcast_menu),
        getter=get_wrapped_broadcast_data,
        state=Admin.wrapped_broadcast_confirm,
        parse_mode="HTML",
    ),
    Window(
        Format("{backup_status}"),
        Button(Const("📥 Создать бэкап"), id="backup_create_btn", on_click=on_backup_create),
        SwitchTo(Const("📤 Загрузить бэкап"), id="backup_upload_btn", state=Admin.backup_upload_wait),
        SwitchTo(Const("◀️ В админ-панель"), id="back_from_backup_menu", state=Admin.menu),
        getter=get_backup_menu_data,
        state=Admin.backup_menu,
        parse_mode="HTML",
    ),
    Window(
        Const("⏳ Получаю файл бэкапа..."),
        SwitchTo(Const("◀️ Отмена"), id="cancel_backup_create", state=Admin.backup_menu),
        state=Admin.backup_create_confirm,
    ),
    Window(
        Const("📤 Отправьте SQL-файл резервной копии базы данных (поддерживается .sql и .gz)."),
        MessageInput(on_backup_upload_received, content_types=[ContentType.DOCUMENT]),
        SwitchTo(Const("◀️ Отмена"), id="cancel_backup_upload", state=Admin.backup_menu),
        state=Admin.backup_upload_wait,
    ),
    Window(
        Format("{backup_upload_status}"),
        MessageInput(on_backup_restore_typed, content_types=[ContentType.TEXT]),
        SwitchTo(Const("◀️ Отмена"), id="back_from_backup_status", state=Admin.backup_menu),
        getter=get_backup_upload_data,
        state=Admin.backup_upload_confirm,
        parse_mode="HTML",
    ),
    Window(
        Const("Введите критерии сегментации в формате PREFIX|DAYS (например: О7|7). Пусто — все."),
        TextInput(id="segment_input", type_factory=str, on_success=on_segment_criteria_input),
        SwitchTo(Const("◀️ В админ-панель"), id="segment_back", state=Admin.menu),
        state=Admin.segment_menu,
    ),
    Window(
        Const("Введите шаблон сообщения. Доступные плейсхолдеры: {user_id}, {username}, {group}"),
        MessageInput(on_template_input_message, content_types=[ContentType.ANY]),
        SwitchTo(Const("◀️ Назад"), id="template_back", state=Admin.segment_menu),
        state=Admin.template_input,
    ),
    Window(
        Format("Предпросмотр (1-й получатель):\n\n{preview_text}\n\nВсего получателей: {selected_count}"),
        Button(
            Const("🚀 Отправить"),
            id="confirm_segment_send",
            on_click=on_confirm_segment_send,
        ),
        SwitchTo(Const("◀️ Назад"), id="preview_back", state=Admin.template_input),
        getter=get_preview_data,
        state=Admin.preview,
        parse_mode="HTML",
    ),
    Window(
        Const(
            "Введите сообщение для рассылки: текст, фото, альбом (несколько фото/видео), видео или документ.\n\n"
            "Текст и подписи уходят как Telegram HTML (при пересылке сохраняется форматирование!).\n"
            "Подпись &gt; 1024 символов для медиа автоматически уйдёт отдельным текстом следом.\n"
            "Опционально последней строкой добавьте кнопку-ссылку:\n"
            "<code>[Открыть | https://t.me/bstu_timetable_bot]</code>\n"
            "Плейсхолдеры: {user_id}, {username}, {group}.\n\n"
            "Перед отправкой будет превью и подтверждение."
        ),
        MessageInput(on_broadcast_received, content_types=[ContentType.ANY]),
        SwitchTo(Const("◀️ В админ-панель"), id="broadcast_back", state=Admin.menu),
        state=Admin.broadcast,
        parse_mode="HTML",
    ),
    Window(
        Format(
            "⚠️ <b>Подтверждение рассылки</b>\n\n"
            "Аудитория: <b>{target_label}</b>\n"
            "Тип: {kind_label}\n"
            "Получателей: <b>{recipient_count}</b>\n\n"
            "Превью уже отправлено сообщением выше — так это увидят пользователи.\n"
            "Если всё выглядит правильно, нажмите «Отправить»."
        ),
        Button(
            Const("✅ Отправить"),
            id="confirm_broadcast_send",
            on_click=on_confirm_broadcast_send,
        ),
        Button(
            Const("🧪 Отправить тест себе"),
            id="test_broadcast_self",
            on_click=on_test_broadcast_self,
        ),
        SwitchTo(Const("❌ Отмена"), id="cancel_broadcast_send", state=Admin.broadcast_menu),
        getter=get_broadcast_confirm_data,
        state=Admin.confirm_send,
        parse_mode="HTML",
    ),
    Window(
        Const("✏️ Коррекция расписания\n\n" "Введите: группа|YYYY-MM-DD|HH:MM-HH:MM|предмет|аудитория|тип"),
        MessageInput(on_override_input, content_types=[ContentType.TEXT]),
        SwitchTo(Const("◀️ В админ-панель"), id="override_back", state=Admin.menu),
        state=Admin.schedule_override,
    ),
    Window(
        Const("Введите ID пользователя для управления:"),
        TextInput(id="input_user_id", type_factory=str, on_success=on_user_id_input),
        SwitchTo(Const("◀️ В админ-панель"), id="user_id_back", state=Admin.menu),
        state=Admin.enter_user_id,
    ),
    Window(
        Format("{user_info_text}"),
        Row(
            SwitchTo(
                Const("🔄 Сменить группу"),
                id="change_group",
                state=Admin.change_group_confirm,
            ),
            Button(
                Const("✉️ Отправить сообщение"),
                id="send_msg",
                on_click=on_send_message_to_user,
            ),
        ),
        SwitchTo(Const("◀️ Новый поиск"), id="back_to_user_search", state=Admin.enter_user_id),
        state=Admin.user_manage,
        getter=get_user_manage_data,
        parse_mode="HTML",
    ),
    Window(
        Const("✉️ Введите сообщение для отправки пользователю (текст или медиа):"),
        MessageInput(on_message_to_user_input, content_types=[ContentType.ANY]),
        SwitchTo(Const("◀️ Назад"), id="send_msg_back", state=Admin.user_manage),
        state=Admin.send_message_text,
    ),
    Window(
        Const("Введите новый номер группы для пользователя:"),
        TextInput(id="input_new_group", type_factory=str, on_success=on_new_group_input),
        SwitchTo(Const("◀️ Назад"), id="change_group_back", state=Admin.user_manage),
        state=Admin.change_group_confirm,
    ),
    Window(
        Format("{semester_settings_text}"),
        Button(
            Const("🍂 Изменить осенний семестр"),
            id="edit_fall_semester",
            on_click=on_edit_fall_semester,
        ),
        Button(
            Const("🌸 Изменить весенний семестр"),
            id="edit_spring_semester",
            on_click=on_edit_spring_semester,
        ),
        SwitchTo(Const("◀️ В админ-панель"), id="semester_back", state=Admin.menu),
        getter=get_semester_settings_data,
        state=Admin.semester_settings,
        parse_mode="HTML",
    ),
    Window(
        Const("Введите дату начала осеннего семестра в формате ДД.ММ.ГГГГ (например, 01.09.2024):"),
        TextInput(id="fall_semester_input", type_factory=str, on_success=on_fall_semester_input),
        SwitchTo(Const("◀️ Назад"), id="fall_semester_back", state=Admin.semester_settings),
        state=Admin.edit_fall_semester,
    ),
    Window(
        Const("Введите дату начала весеннего семестра в формате ДД.ММ.ГГГГ (например, 09.02.2025):"),
        TextInput(id="spring_semester_input", type_factory=str, on_success=on_spring_semester_input),
        SwitchTo(Const("◀️ Назад"), id="spring_semester_back", state=Admin.semester_settings),
        state=Admin.edit_spring_semester,
    ),
    # Меню обязательной подписки на каналы
    Window(
        Format(
            "<b>📢 Фильтр обязательной подписки на каналы</b>\n\n"
            "Статус: {status_text}\n\n"
            "📋 <b>Обязательные каналы ({channels_count}):</b>\n"
            "{channels_text}\n\n"
            "<i>Для удаления канала нажмите на кнопку с его названием ниже:</i>"
        ),
        Button(
            Format("{toggle_btn_text}"),
            id="toggle_sub_filter_btn",
            on_click=on_toggle_sub_filter,
        ),
        SwitchTo(
            Const("➕ Добавить канал"),
            id="go_add_channel",
            state=Admin.sub_filter_add_channel,
        ),
        Column(
            Select(
                Format("❌ {item[title]}"),
                id="del_sub_channel",
                item_id_getter=lambda x: str(x["channel_id"]),
                items="channels",
                on_click=on_delete_sub_filter_channel,
            ),
        ),
        SwitchTo(Const("◀️ В админ-панель"), id="back_from_sub_filter", state=Admin.menu),
        state=Admin.sub_filter_menu,
        getter=get_sub_filter_data,
        parse_mode="HTML",
    ),
    # Добавление обязательного канала
    Window(
        Const(
            "<b>➕ Добавление обязательного канала</b>\n\n"
            "Введите ссылку на канал (например, <code>@my_channel</code> или <code>https://t.me/my_channel</code>) "
            "или числовой ID канала (например, <code>-1001234567890</code>):\n\n"
            "⚠️ <i>Убедитесь, что бот предварительно добавлен в администраторы канала!</i>\n\n"
            "Отправьте /cancel для отмены."
        ),
        TextInput(id="add_sub_channel_input", type_factory=str, on_success=on_add_channel_input),
        SwitchTo(Const("◀️ Назад"), id="back_add_sub_channel", state=Admin.sub_filter_menu),
        state=Admin.sub_filter_add_channel,
        parse_mode="HTML",
    ),
    on_start=on_admin_dialog_start,
)
