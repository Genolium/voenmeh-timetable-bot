import html
import logging
from datetime import date, datetime, timedelta
from typing import Any, cast

from aiogram import Bot
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ContentType,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram_dialog import Dialog, DialogManager, StartMode, Window
from aiogram_dialog.widgets.input import MessageInput
from aiogram_dialog.widgets.kbd import Button, Column, Row, Select, SwitchTo, Url
from aiogram_dialog.widgets.link_preview import LinkPreview
from aiogram_dialog.widgets.media import StaticMedia
from aiogram_dialog.widgets.text import Const, Format, Jinja

from bot.text_formatters import (
    format_full_week_text,
    format_schedule_text,
    format_teacher_schedule_text,
    generate_dynamic_header,
)
from core.bot_identity import (
    build_group_deeplink,
    build_group_share_url,
    build_referral_share_url,
    build_startgroup_url,
    is_shareable_group,
)
from core.config import (
    GOST_REPORT_BOT_MENU_URL,
    MEDIA_PATH,
    MOSCOW_TZ,
    NO_LESSONS_IMAGE_PATH,
    SUBSCRIPTION_CHANNEL,
    news_channel_url,
)
from core.event_tracker import track_event
from core.exam_schedule import build_exam_share_url, format_group_exam_schedule, format_human_date
from core.i18n import i18n
from core.ics_exporter import build_ics_filename, collect_target_weeks, generate_schedule_ics
from core.image_cache_manager import ImageCacheManager
from core.manager import TimetableManager
from core.metrics import GROUP_POPULARITY, USER_ACTIVITY_DAILY
from core.user_schedule_rules import (
    UserScheduleRulesManager,
    apply_rules_to_lessons,
    apply_rules_to_weeks,
    rules_fingerprint,
)

from .constants import DialogDataKeys, WidgetIds
from .states import About, Feedback, FindMenu, MainMenu, Schedule, SettingsMenu


async def cleanup_old_cache():
    """Очищает ВСЕ картинки из кэша (файлы + Redis)."""
    redis_client = None
    try:
        # Получаем Redis клиент из middleware
        from core.config import get_redis_client

        redis_client = get_redis_client()

        # Создаем cache manager для полной очистки
        from core.image_cache_manager import ImageCacheManager

        cache_manager = ImageCacheManager(redis_client, cache_ttl_hours=24)

        # Получаем статистику до очистки
        stats_before = await cache_manager.get_cache_stats()

        # Очищаем файлы
        output_dir = MEDIA_PATH / "generated"
        deleted_files = 0
        deleted_size = 0

        if output_dir.exists():
            for file_path in output_dir.glob("*.png"):
                try:
                    file_size = file_path.stat().st_size
                    file_path.unlink()
                    deleted_files += 1
                    deleted_size += file_size
                    logging.info(f"Удален файл кэша: {file_path}")
                except Exception as e:
                    logging.error(f"Ошибка при удалении файла {file_path}: {e}")

        # Очищаем Redis кэш
        try:
            # Удаляем все ключи с префиксами кэша
            cache_data_pattern = f"{cache_manager.cache_data_prefix}*"
            cache_meta_pattern = f"{cache_manager.cache_metadata_prefix}*"

            # Находим все ключи
            data_keys = await redis_client.keys(cache_data_pattern)
            meta_keys = await redis_client.keys(cache_meta_pattern)

            # Удаляем их
            if data_keys:
                await redis_client.delete(*data_keys)
                logging.info(f"Удалено {len(data_keys)} ключей данных из Redis")
            if meta_keys:
                await redis_client.delete(*meta_keys)
                logging.info(f"Удалено {len(meta_keys)} ключей метаданных из Redis")

        except Exception as e:
            logging.error(f"Ошибка при очистке Redis кэша: {e}")

        # Получаем статистику после очистки
        stats_after = await cache_manager.get_cache_stats()

        logging.info(f"Очистка кэша завершена: удалено {deleted_files} файлов, {deleted_size / (1024 * 1024):.2f} MB")
        logging.info(f"Redis статистика: до - {stats_before}, после - {stats_after}")

    except Exception as e:
        logging.error(f"Ошибка при очистке кэша: {e}")
    finally:
        try:
            if redis_client is not None:
                await redis_client.aclose()
        except Exception:
            pass


async def get_cache_info():
    """Возвращает информацию о размере кэша (файлы + Redis)."""
    redis_client = None
    try:
        # Получаем Redis клиент
        from core.config import get_redis_client

        redis_client = get_redis_client()

        # Создаем cache manager для получения полной статистики
        from core.image_cache_manager import ImageCacheManager

        cache_manager = ImageCacheManager(redis_client, cache_ttl_hours=24)

        # Получаем полную статистику кэша
        cache_stats = await cache_manager.get_cache_stats()

        # Получаем информацию о файлах
        output_dir = MEDIA_PATH / "generated"
        file_list = []

        if output_dir.exists():
            for file_path in output_dir.glob("*.png"):
                try:
                    file_size = file_path.stat().st_size
                    file_list.append(f"{file_path.name} ({file_size / (1024 * 1024):.2f} MB)")
                except Exception as e:
                    logging.error(f"Ошибка при получении информации о файле {file_path}: {e}")

        # Формируем результат
        result = {
            "total_files": cache_stats.get("file_count", 0),
            "total_size_mb": cache_stats.get("file_size_mb", 0),
            "cache_dir": str(output_dir),
            "files": file_list,
            "redis_keys": cache_stats.get("redis_count", 0),
            "redis_size_mb": cache_stats.get("redis_size_mb", 0),
        }

        logging.info(f"Кэш содержит {result['total_files']} файлов, {result['redis_keys']} Redis ключей")

        return result
    except Exception as e:
        logging.error(f"Ошибка при получении информации о кэше: {e}")
        return {"error": str(e)}
    finally:
        try:
            if redis_client is not None:
                await redis_client.aclose()
        except Exception:
            pass


async def _get_user_rules_for_target(manager: DialogManager, user_id: int | None, group: str) -> list[dict[str, Any]]:
    """Загружает персональные правила только если пользователь смотрит свою сохранённую группу/профиль."""
    if not user_id or not group or group == "N/A":
        return []
    udm: Any = manager.middleware_data.get("user_data_manager")
    session_factory = getattr(udm, "async_session_maker", None) if udm else None
    if not session_factory:
        return []
    try:
        saved_group = await udm.get_user_group(user_id)
    except Exception:
        return []
    if not saved_group or str(saved_group).upper() != str(group).upper():
        return []
    redis_client = getattr(manager.middleware_data.get("manager"), "redis", None)
    try:
        rules_mgr = UserScheduleRulesManager(session_factory, redis_client)
        return await rules_mgr.get_rules(user_id, str(group))
    except Exception:
        return []


async def get_schedule_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = cast(TimetableManager, dialog_manager.middleware_data.get("manager"))
    user_data_manager: Any = dialog_manager.middleware_data.get("user_data_manager")
    user_id = dialog_manager.event.from_user.id if dialog_manager.event and dialog_manager.event.from_user else None

    # CRITICAL: Fetch user language from DB for proper localization
    lang = await user_data_manager.get_user_language(user_id) if user_data_manager and user_id else "ru"
    ctx = dialog_manager.current_context()
    ctx_data: dict[str, Any] = cast(dict[str, Any], ctx.dialog_data)
    start_data: Any = dialog_manager.start_data

    if DialogDataKeys.GROUP not in ctx_data:
        ctx_data[DialogDataKeys.GROUP] = start_data.get(DialogDataKeys.GROUP)

    if not ctx_data.get(DialogDataKeys.CURRENT_DATE_ISO):
        ctx_data[DialogDataKeys.CURRENT_DATE_ISO] = datetime.now(MOSCOW_TZ).date().isoformat()

    current_date = date.fromisoformat(ctx_data[DialogDataKeys.CURRENT_DATE_ISO])
    group: Any = ctx_data.get(DialogDataKeys.GROUP, "N/A")

    # Определяем тип пользователя для корректного отображения
    user_type = "student"  # По умолчанию
    if user_id and user_data_manager:
        try:
            user_type = await user_data_manager.get_user_type(user_id) or "student"
        except Exception:
            pass

    ctx.dialog_data["user_type"] = user_type

    saved_group = None
    if user_id and user_data_manager:
        try:
            saved_group = await user_data_manager.get_user_group(user_id)
        except Exception:
            saved_group = None

    raw_schedules = getattr(manager, "_schedules", None)
    if isinstance(raw_schedules, dict):
        is_group_target = str(group).upper() in raw_schedules
    else:
        # Mocks / incomplete managers: keep the previous role-based lookup.
        is_group_target = user_type != "teacher"
    ctx.dialog_data["is_group_target"] = is_group_target
    # Поиск чужой группы всегда идёт через групповое расписание, даже если
    # в профиле пользователь — преподаватель.
    if is_group_target:
        day_info = await manager.get_schedule_for_day(group, target_date=current_date) or {}
        render_as_teacher = False
    else:
        # Нормализуем имя преподавателя: если в индексе нет точного ключа,
        # подбираем ближайшее; сохраняем канонический вариант в БД только если
        # преподаватель смотрит свой собственный профиль (не чужой и не студент).
        teachers_index = getattr(manager, "_teachers_index", None)
        if not isinstance(teachers_index, dict) or group not in teachers_index:
            canonical = manager.resolve_canonical_teacher(group)
            if canonical:
                should_persist = user_type == "teacher" and (
                    not isinstance(saved_group, str) or saved_group.upper() == str(group).upper()
                )
                if should_persist:
                    try:
                        await user_data_manager.set_user_group(user_id=user_id, group=canonical)
                    except Exception:
                        pass
                ctx.dialog_data[DialogDataKeys.GROUP] = canonical
                group = canonical
        day_info = await manager.get_teacher_schedule(group, target_date=current_date) or {}
        render_as_teacher = True

    # Персональные правила (скрытие предметов, заметки, свои пары) для своей группы
    user_rules = await _get_user_rules_for_target(dialog_manager, user_id, str(group))
    if user_rules and isinstance(day_info, dict) and "error" not in day_info:
        day_name = str(day_info.get("day_name") or "")
        week_key_day = str(day_info.get("week_key") or ("odd" if "Неч" in str(day_info.get("week_name", "")) else "even"))
        day_info = dict(day_info)
        day_info["lessons"] = apply_rules_to_lessons(
            list(day_info.get("lessons") or []),
            user_rules,
            day_name=day_name,
            week_key=week_key_day,
        )

    # Метрики активности и популярности
    try:
        GROUP_POPULARITY.labels(group_name=group.upper()).inc()
        USER_ACTIVITY_DAILY.labels(
            action_type="view_day",
            user_group=group.upper(),
            hour_of_day=str(datetime.now(MOSCOW_TZ).hour),
        ).inc()
    except Exception:
        pass

    dynamic_header, progress_bar = generate_dynamic_header(day_info.get("lessons", []), current_date, lang=lang)

    # Номер недели уже посчитан менеджером по единому календарю
    week_number = day_info.get("week_number", 0) if isinstance(day_info, dict) else 0

    # I18n - use lang from DB instead of middleware
    def _(k: str, **kw: Any) -> str:
        return cast(str, i18n.get(k, lang=lang, **kw))

    has_lessons = bool(day_info.get("lessons"))
    is_error = bool(day_info and day_info.get("error"))
    is_session_period = bool(isinstance(day_info, dict) and day_info.get("is_session_period"))
    is_vacation_period = bool(isinstance(day_info, dict) and day_info.get("is_vacation_period"))
    # Выбираем форматтер: для преподавателя показываем группы вместо ФИО
    schedule_text = ""
    empty_caption = ""
    if has_lessons or is_error:
        schedule_text = (
            format_teacher_schedule_text(day_info, lang=lang)
            if render_as_teacher
            else format_schedule_text(day_info, week_number, lang=lang)
        )
        live_header = dynamic_header if has_lessons else ""
        live_progress = progress_bar if has_lessons else ""
    else:
        # Картинка уже говорит «пар нет» — в подписи оставляем только дату.
        live_header = ""
        live_progress = ""
        date_str = current_date.strftime("%d.%m.%Y")
        day_name = _("day_%s" % current_date.weekday())
        week_name = day_info.get("week_name", "") if isinstance(day_info, dict) else ""
        week_key = "week_odd" if week_name and "Неч" in str(week_name) else "week_even"
        week_suffix = f" <i>({_('week_odd') if week_key == 'week_odd' else _('week_even')})</i>" if week_name else ""
        week_info = f"\n{_('fmt_week', number=week_number)}" if week_number else ""
        safe_group_html = html.escape(str(group), quote=False)
        subject_line = f"🎓 <b>{safe_group_html}</b>" if is_group_target else f"🧑‍🏫 <b>{safe_group_html}</b>"
        if is_vacation_period:
            break_end = format_human_date(day_info.get("vacation_end_iso"), lang=lang) or "7 февраля"
            spring_start = format_human_date(day_info.get("spring_start_iso"), lang=lang) or "8 февраля"
            session_note = f"\n\n{_('vacation_no_lessons_today', break_end=break_end, spring_start=spring_start)}"
        elif is_session_period:
            session_note = f"\n\n{_('session_no_exams_today')}"
        else:
            session_note = ""
        empty_caption = f"🗓 <b>{date_str} · {day_name}</b>{week_suffix}{week_info}\n{subject_line}{session_note}"

    today = datetime.now(MOSCOW_TZ).date()
    if current_date == today:
        nav_date_label = _("nav_today")
    else:
        nav_date_label = current_date.strftime("%d.%m")

    show_my_group = bool(saved_group and str(saved_group).upper() != str(group).upper())

    return {
        "dynamic_header": live_header,
        "progress_bar": live_progress,
        "schedule_text": schedule_text,
        "empty_caption": empty_caption,
        "has_lessons": has_lessons,
        "show_schedule_text": has_lessons or is_error,
        "show_my_group": show_my_group,
        "nav_date_label": nav_date_label,
        "news_url": news_channel_url(),
        "gost_report_url": GOST_REPORT_BOT_MENU_URL,
        "show_gost_report": user_type == "student" and not render_as_teacher,
        "user_type": user_type,
        "user_type_emoji": "" if user_type == "student" else "🧑‍🏫",
        "user_type_text": "" if user_type == "student" else _("schedule_teacher_label"),
        "btn_week": _("btn_week"),
        "btn_change_group": _("btn_change_group"),
        "btn_settings": _("btn_settings"),
        "btn_more": _("btn_more"),
        "btn_my_group": _("btn_my_group"),
        "btn_make_my_group": _("btn_make_my_group"),
        "btn_search": _("btn_search"),
        "btn_news": _("btn_news"),
        "btn_gost_report": _("btn_gost_report"),
        "full_quality_gate_text": _("full_quality_gate_text"),
        "btn_check_subscription": _("btn_check_subscription"),
        "btn_help": _("btn_help"),
        "btn_feedback": _("btn_feedback"),
        "btn_text_week": _("btn_text_week"),
        "btn_export_ics": _("btn_export_ics"),
        "btn_customize": _("btn_customize"),
        "btn_exams": _("btn_exams"),
        "show_exams_btn": bool(is_group_target and is_shareable_group(str(group))),
        "show_session_exams": bool(
            is_session_period and not is_vacation_period and is_group_target and is_shareable_group(str(group))
        ),
        "btn_share_group": _("btn_share_group"),
        "btn_add_to_group_chat": _("btn_add_to_group_chat"),
        "btn_themes_short": _("btn_themes_short"),
        "btn_referral_hub": _("btn_referral_hub"),
        "btn_exam_checklist": _("btn_exam_checklist"),
        "btn_wrapped": _("btn_wrapped"),
        "startgroup_url": build_startgroup_url(str(group)),
        "show_share_group": bool(is_group_target and is_shareable_group(str(group))),
        "btn_back": _("btn_back"),
        "more_title": _("more_title"),
    }


async def on_full_week_image_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    # Защита от спама: проверяем, не нажимал ли пользователь кнопку недавно
    ctx = manager.current_context()
    user_id = callback.from_user.id

    # Проверяем время последнего нажатия для этого пользователя
    last_click_key = f"last_week_click:{user_id}"
    try:
        manager_obj: Any = manager.middleware_data.get("manager")
        last_click_time = await manager_obj.redis.get(last_click_key)
        if last_click_time:
            # Если прошло меньше 3 секунд, игнорируем нажатие
            await callback.answer("⏳ Подождите немного, изображение уже генерируется...", show_alert=True)
            return
        # Устанавливаем блокировку на 3 секунды
        await manager_obj.redis.set(last_click_key, "1", ex=3)
        from core.analytics import track_feature_click

        await track_feature_click(manager_obj.redis, "image_export")
    except Exception:
        pass
    track_event(manager.middleware_data, user_id, "domain", "week_image", "week_image_sent")

    # Сохраняем user_id, запускаем генерацию и фиксируем состояние на Schedule.view
    ctx.dialog_data["user_id"] = user_id

    # Показываем уведомление о начале генерации
    try:
        udm = manager.middleware_data.get("user_data_manager")
        lang = await udm.get_user_language(user_id) if udm else "ru"
        await callback.answer(i18n.get("toast_drawing", lang=lang))
    except Exception:
        try:
            await callback.answer("⏳ Рисую расписание...")
        except Exception:
            pass

    await get_week_image_data(manager)
    try:
        await manager.switch_to(Schedule.view)
    except Exception:
        pass
    try:
        await callback.answer()
    except Exception:
        pass


async def get_week_image_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = cast(TimetableManager, dialog_manager.middleware_data.get("manager"))
    bot = dialog_manager.middleware_data.get("bot")
    user_data_manager = dialog_manager.middleware_data.get("user_data_manager")
    user_id = dialog_manager.event.from_user.id if dialog_manager.event and dialog_manager.event.from_user else None

    # CRITICAL: Fetch user language from DB for proper localization
    lang = await user_data_manager.get_user_language(user_id) if user_data_manager and user_id else "ru"

    def _(k: str, **kw: Any) -> str:
        return cast(str, i18n.get(k, lang=lang, **kw))

    ctx = dialog_manager.current_context()
    ctx_data: dict[str, Any] = cast(dict[str, Any], ctx.dialog_data)
    start_data: Any = dialog_manager.start_data

    if DialogDataKeys.GROUP not in ctx_data:
        ctx_data[DialogDataKeys.GROUP] = start_data.get(DialogDataKeys.GROUP)

    if not ctx_data.get(DialogDataKeys.CURRENT_DATE_ISO):
        ctx_data[DialogDataKeys.CURRENT_DATE_ISO] = datetime.now(MOSCOW_TZ).date().isoformat()

    current_date = date.fromisoformat(ctx_data[DialogDataKeys.CURRENT_DATE_ISO])
    group: Any = ctx_data.get(DialogDataKeys.GROUP, "N/A")

    # Метрики активности и популярности
    try:
        GROUP_POPULARITY.labels(group_name=group.upper()).inc()
        USER_ACTIVITY_DAILY.labels(
            action_type="view_week",
            user_group=group.upper(),
            hour_of_day=str(datetime.now(MOSCOW_TZ).hour),
        ).inc()
    except Exception:
        pass

    week_info: Any = await manager.get_academic_week_type(current_date)
    if not week_info:
        return {
            "week_name": "Неизвестно",
            "group": group,
            "start_date": "??.??",
            "end_date": "??.??",
        }

    week_key, week_name_full = week_info
    # Localize week name using key (week_odd / week_even)
    week_name = _(f"week_{week_key}")

    # Даты недели
    days_since_monday = current_date.weekday()
    monday_date = current_date - timedelta(days=days_since_monday)
    sunday_date = monday_date + timedelta(days=6)
    start_date_str = monday_date.strftime("%d.%m")
    end_date_str = sunday_date.strftime("%d.%m")

    # Используем унифицированный сервис изображений
    from core.image_service import ImageService

    cache_manager = ImageCacheManager(manager.redis, cache_ttl_hours=24)
    image_service = ImageService(cache_manager, bot)

    # Получаем данные расписания
    if ctx.dialog_data.get("user_type") == "teacher":
        # Сбор недельного расписания преподавателя по индексам
        week_schedule: dict[str, list[dict[str, Any]]] = {
            "Понедельник": [],
            "Вторник": [],
            "Среда": [],
            "Четверг": [],
            "Пятница": [],
            "Суббота": [],
        }
        teacher_lessons = manager._teachers_index.get(group, [])
        for lesson in teacher_lessons:
            # Фильтруем по типу недели
            lesson_week_code = lesson.get("week_code", "0")
            is_every_week = lesson_week_code == "0"
            is_odd_match = week_key == "odd" and lesson_week_code == "1"
            is_even_match = week_key == "even" and lesson_week_code == "2"
            if is_every_week or is_odd_match or is_even_match:
                day = lesson.get("day")
                if day in week_schedule:
                    week_schedule[day].append(lesson)
    else:
        full_schedule = manager._schedules.get(group.upper(), {})
        week_schedule = full_schedule.get(week_key, {})

    # Формируем подпись
    subject_line_key = "schedule_teacher_title" if ctx.dialog_data.get("user_type") == "teacher" else "schedule_group_title"
    subject_line = _(subject_line_key, group=group)

    final_caption = _(
        "schedule_week_caption", subject_line=subject_line, week_name=week_name, start=start_date_str, end=end_date_str
    )

    # Получаем или генерируем изображение
    # CRITICAL: Используем user_id из события если в контексте нет — иначе тема не будет учтена
    user_id_for_image: Any = ctx_data.get("user_id")
    if not user_id_for_image and user_id:
        user_id_for_image = user_id
        ctx_data["user_id"] = user_id  # Сохраняем для последующих вызовов
    placeholder_msg_id: Any = ctx_data.get(f"placeholder_msg_id:{group}_{week_key}")

    # Определяем тему пользователя (если доступно)
    user_theme = None
    try:
        if user_id_for_image:
            udm = dialog_manager.middleware_data.get("user_data_manager")
            if udm:
                user_theme = await udm.get_user_theme(user_id_for_image)
    except Exception:
        user_theme = None

    user_rules = await _get_user_rules_for_target(dialog_manager, user_id, str(group))
    rules_hash = rules_fingerprint(user_rules)
    if user_rules:
        week_schedule = apply_rules_to_weeks({week_key: week_schedule}, user_rules).get(week_key, week_schedule)

    success, file_path = await image_service.get_or_generate_week_image(
        group=group,
        week_key=week_key,
        week_name=week_name,
        week_schedule=week_schedule,
        user_id=user_id_for_image,
        user_theme=user_theme,
        placeholder_msg_id=placeholder_msg_id,
        final_caption=final_caption,
        lang=lang,
        rules_hash=rules_hash,
    )

    if not success:
        logging.info(f"Week image for {group}_{week_key} was likely queued for background generation")

    # I18n for keys return
    return {
        "week_name": week_name,
        "group": group,
        "start_date": start_date_str,
        "end_date": end_date_str,
        "btn_original": _("btn_original"),
        "btn_back": _("btn_back"),
    }


async def on_send_original_file_callback(callback: CallbackQuery, dialog_manager: DialogManager) -> None:
    """Callback handler для кнопки 'Оригинал' без параметра button"""
    logging.info(
        f"🔔 on_send_original_file_callback TRIGGERED by user {callback.from_user.id if callback.from_user else 'unknown'}"
    )
    await on_send_original_file(callback, None, dialog_manager)


async def on_check_subscription_callback(callback: CallbackQuery, dialog_manager: DialogManager) -> None:
    """Повторная проверка подписки и попытка отправки оригинала."""
    await on_send_original_file(callback, None, dialog_manager)


async def on_check_subscription_button(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Кнопка внутри окна-гейта полного качества."""
    await on_send_original_file(callback, None, manager)


async def on_send_original_file(callback: CallbackQuery, button: Button | None, manager: DialogManager) -> None:
    """Отправляет оригинал изображения недели как файл (Document), без сжатия Telegram."""
    logging.info(f"📄 on_send_original_file STARTED for user {callback.from_user.id if callback.from_user else 'unknown'}")
    ctx = manager.current_context()
    ctx_data: dict[str, Any] = cast(dict[str, Any], ctx.dialog_data)
    manager_obj = cast(TimetableManager, manager.middleware_data.get("manager"))
    # Всегда сохраняем user_id для последующих отправок/плейсхолдера
    try:
        if callback.from_user:
            ctx_data["user_id"] = callback.from_user.id
    except Exception:
        pass
    # Поддержка нажатия за пределами диалога: достаём группу из БД пользователя при отсутствии в контексте
    if not ctx_data.get(DialogDataKeys.GROUP):
        try:
            user_data_manager = manager.middleware_data.get("user_data_manager")
            if user_data_manager and callback.from_user:
                saved_group = await user_data_manager.get_user_group(callback.from_user.id)
                if saved_group:
                    ctx_data[DialogDataKeys.GROUP] = saved_group
        except Exception:
            pass
    if not ctx_data.get(DialogDataKeys.CURRENT_DATE_ISO):
        ctx_data[DialogDataKeys.CURRENT_DATE_ISO] = datetime.now(MOSCOW_TZ).date().isoformat()
    group: Any = ctx_data.get(DialogDataKeys.GROUP, "N/A")
    try:
        current_date = date.fromisoformat(cast(str, ctx_data.get(DialogDataKeys.CURRENT_DATE_ISO)))
    except Exception:
        current_date = datetime.now(MOSCOW_TZ).date()
    week_info: Any = await manager_obj.get_academic_week_type(current_date)
    if not week_info:
        try:
            await callback.answer("Неделя не определена", show_alert=True)
        except Exception:
            pass
        return
    week_key, week_name_full = week_info
    # Определяем тему пользователя для корректного выбора файла
    user_theme_for_original = None
    udm = manager.middleware_data.get("user_data_manager")
    try:
        if udm and callback.from_user:
            user_theme_for_original = await udm.get_user_theme(callback.from_user.id)
    except Exception:
        user_theme_for_original = None
    # Get user language for correct cache key (must match image_service.py format)
    lang = "ru"
    try:
        if udm and callback.from_user:
            lang = await udm.get_user_language(callback.from_user.id) or "ru"
    except Exception:
        pass

    # Показываем уведомление о начале подготовки оригинала
    try:
        await callback.answer(i18n.get("toast_preparing_original", lang=lang))
    except Exception:
        pass

    # Нормализуем ключ кэша для защиты от path traversal и совпадения с ImageService
    from core.image_cache_manager import sanitize_group_key
    from core.themes import get_theme_meta

    safe_group = sanitize_group_key(group)
    norm_theme = get_theme_meta(user_theme_for_original).id if user_theme_for_original else "standard"
    if norm_theme != "standard":
        cache_key = f"{safe_group}_{week_key}_{norm_theme}_{lang}"
    else:
        cache_key = f"{safe_group}_{week_key}_{lang}"
    orig_rules = await _get_user_rules_for_target(manager, callback.from_user.id if callback.from_user else None, str(group))
    orig_rules_hash = rules_fingerprint(orig_rules)
    if orig_rules_hash:
        cache_key = f"{cache_key}_u{orig_rules_hash}"
    output_dir = MEDIA_PATH / "generated"
    output_path = (output_dir / f"{cache_key}.png").resolve()
    if not output_path.is_relative_to(output_dir.resolve()):
        logging.warning("Blocked unsafe original image path for group=%r", group)
        return
    logging.info(f"📂 on_send_original_file: cache_key={cache_key}, output_path={output_path}, exists={output_path.exists()}")

    # Проверка подписки через единый механизм БД/legacy-канала (fail-closed при сбое)
    try:
        from core.subscription_filter import is_user_subscribed

        bot = cast(Bot, manager.middleware_data.get("bot"))
        subscribed = await is_user_subscribed(
            user_id=callback.from_user.id,
            bot=bot,
            session_factory=manager.middleware_data.get("session_factory"),
            redis_client=manager.middleware_data.get("redis_client"),
            fallback_channel=SUBSCRIPTION_CHANNEL,
        )
        if not subscribed:
            # Переводим пользователя в реальное окно-гейт
            try:
                await manager.switch_to(Schedule.full_quality_gate)
            except Exception:
                pass
            # Корректно формируем ссылку на канал
            channel_link = SUBSCRIPTION_CHANNEL or ""
            if channel_link.startswith("@"):
                channel_link = f"https://t.me/{channel_link[1:]}"
            elif channel_link.startswith("-"):
                channel_link = news_channel_url()
            elif channel_link and not channel_link.startswith("http"):
                channel_link = f"https://t.me/{channel_link}"

            if channel_link:
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text=i18n.get("btn_subscribe", lang=lang), url=channel_link)],
                        [InlineKeyboardButton(text=i18n.get("btn_check_subscription", lang=lang), callback_data="check_sub")],
                    ]
                )
                cb_msg: Any = callback.message
                await cb_msg.answer(
                    i18n.get("full_quality_gate_text", lang=lang),
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            try:
                await callback.answer()
            except Exception:
                pass
            return
    except Exception as exc:
        logging.warning(f"Subscription check failed in on_send_original_file (fail-closed): {exc}")
        try:
            await callback.answer("⚠️ Не удалось проверить подписку. Попробуйте позже.", show_alert=True)
        except Exception:
            pass
        return

    # Если файла нет — генерируем синхронно и отправляем сразу (без поллинга)
    if not output_path.exists():
        try:
            timetable_manager = cast(TimetableManager, manager.middleware_data.get("manager"))

            # Получаем расписание, используя week_key напрямую
            user_type = ctx_data.get("user_type", "student")
            if user_type == "teacher":
                week_schedule: dict[str, list[dict[str, Any]]] = {}
                teacher_lessons = timetable_manager._teachers_index.get(group, [])
                days = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота"]
                for day in days:
                    week_schedule[day] = []
                for lesson in teacher_lessons:
                    lesson_week_code = lesson.get("week_code", "0")
                    is_every_week = lesson_week_code == "0"
                    is_odd_match = week_key == "odd" and lesson_week_code == "1"
                    is_even_match = week_key == "even" and lesson_week_code == "2"
                    if is_every_week or is_odd_match or is_even_match:
                        day = lesson.get("day")
                        if day in week_schedule:
                            week_schedule[day].append(lesson)
            else:
                full_schedule = timetable_manager._schedules.get(safe_group, {})
                week_schedule = full_schedule.get(week_key, {})

            # Создаём кэш-менеджер и image_service для генерации
            from core.image_service import ImageService

            cache_manager = ImageCacheManager(manager_obj.redis, cache_ttl_hours=24)
            bot = cast(Bot, manager.middleware_data.get("bot"))
            image_service = ImageService(cache_manager, bot)

            success, file_path = await image_service.get_or_generate_week_image(
                group=group,
                week_key=week_key,
                week_name=week_name_full,
                week_schedule=week_schedule,
                user_id=None,  # Не отправлять сжатое фото
                user_theme=user_theme_for_original,
                lang=lang,
            )
            logging.info(f"📦 Generation result: success={success}, file_path={file_path}")
        except Exception as e:
            logging.error(f"Error generating image in on_send_original_file: {e}")

    # Отправляем файл, если он готов
    if output_path.exists():
        try:
            bot = cast(Bot, manager.middleware_data.get("bot"))
            caption = f"📄 {week_name_full} ({safe_group})"
            doc_file = FSInputFile(output_path, filename=f"Schedule_{safe_group}_{week_key}.png")
            logging.info(f"📤 Sending document to user {callback.from_user.id}, file={output_path}")
            await bot.send_document(callback.from_user.id, document=doc_file, caption=caption)
            logging.info(f"✅ Document sent successfully to user {callback.from_user.id}")
            try:
                await callback.answer(i18n.get("toast_success", lang=lang))
            except Exception:
                pass
            return
        except Exception as e:
            logging.error(f"❌ Failed to send document directly: {e}")

    # Фолбэк: файл не создался или отправка не удалась — через очередь
    try:
        from bot.tasks import send_week_original_if_subscribed_task

        send_week_original_if_subscribed_task.send(callback.from_user.id, cache_key)
        await callback.answer("📤 Отправлю изображение в фоне…")
    except Exception:
        try:
            await callback.answer()
        except Exception:
            pass


async def on_date_shift(callback: CallbackQuery, button: Button, manager: DialogManager, days: int) -> None:
    ctx = manager.current_context()
    current_date = date.fromisoformat(cast(str, ctx.dialog_data.get(DialogDataKeys.CURRENT_DATE_ISO)))
    new_date = current_date + timedelta(days=days)
    ctx.dialog_data[DialogDataKeys.CURRENT_DATE_ISO] = new_date.isoformat()
    try:
        from core.analytics import track_feature_click

        manager_obj = manager.middleware_data.get("manager")
        if manager_obj and hasattr(manager_obj, "redis"):
            await track_feature_click(manager_obj.redis, "day_nav")
    except Exception:
        pass


async def on_today_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    manager.current_context().dialog_data[DialogDataKeys.CURRENT_DATE_ISO] = datetime.now(MOSCOW_TZ).date().isoformat()
    try:
        from core.analytics import track_feature_click

        manager_obj = manager.middleware_data.get("manager")
        if manager_obj and hasattr(manager_obj, "redis"):
            await track_feature_click(manager_obj.redis, "day_nav")
    except Exception:
        pass


async def on_text_week_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    ctx = manager.current_context()
    ctx_data: dict[str, Any] = cast(dict[str, Any], ctx.dialog_data)
    manager_obj = cast(TimetableManager, manager.middleware_data.get("manager"))
    user_data_manager = manager.middleware_data.get("user_data_manager")
    user_id = callback.from_user.id
    lang = await user_data_manager.get_user_language(user_id) if user_data_manager else "ru"
    group: Any = ctx_data.get(DialogDataKeys.GROUP, "N/A")
    current_date = date.fromisoformat(ctx_data[DialogDataKeys.CURRENT_DATE_ISO])
    week_start = current_date - timedelta(days=current_date.weekday())
    week_schedule = {}
    week_name = ""
    raw_schedules = getattr(manager_obj, "_schedules", None)
    if isinstance(raw_schedules, dict):
        is_group_target = str(group).upper() in raw_schedules
    else:
        role = ctx_data.get("user_type")
        is_group_target = role != "teacher"
    user_rules = await _get_user_rules_for_target(manager, user_id, str(group))
    for offset in range(6):
        target = week_start + timedelta(days=offset)
        if is_group_target:
            info = await manager_obj.get_schedule_for_day(group, target_date=target)
        else:
            info = await manager_obj.get_teacher_schedule(group, target_date=target)
        if info and not info.get("error"):
            week_name = info.get("week_name", week_name)
            day_name = info.get("day_name", "")
            lessons_day = info.get("lessons", [])
            if user_rules:
                w_key = str(info.get("week_key") or ("odd" if "Неч" in str(week_name) else "even"))
                lessons_day = apply_rules_to_lessons(list(lessons_day), user_rules, day_name=day_name, week_key=w_key)
            week_schedule[day_name] = lessons_day
    title = i18n.get(
        "schedule_group_title" if is_group_target else "schedule_teacher_title",
        lang=lang,
        group=html.escape(str(group)),
    )
    text = f"{title}\n\n{format_full_week_text(week_schedule, week_name or i18n.get('week_even', lang), lang=lang)}"
    cb_msg: Any = callback.message
    if len(text) <= 4096:
        await cb_msg.answer(text, parse_mode="HTML", disable_web_page_preview=True)
        return
    chunk = ""
    for line in text.split("\n"):
        candidate = f"{chunk}\n{line}" if chunk else line
        if len(candidate) > 4096 and chunk:
            await cb_msg.answer(chunk, parse_mode="HTML", disable_web_page_preview=True)
            chunk = line
        else:
            chunk = candidate
    await cb_msg.answer(chunk, parse_mode="HTML", disable_web_page_preview=True)


async def on_export_ics_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    ctx = manager.current_context()
    raw_group = ctx.dialog_data.get(DialogDataKeys.GROUP)
    is_group_target = bool(ctx.dialog_data.get("is_group_target", True))
    timetable_manager: Any = manager.middleware_data.get("manager")
    user_data_manager = manager.middleware_data.get("user_data_manager")
    user_id = callback.from_user.id if callback.from_user else None
    lang = await user_data_manager.get_user_language(user_id) if user_data_manager and user_id else "ru"

    if not raw_group or not timetable_manager:
        await callback.answer(i18n.get("ics_export_empty", lang=lang), show_alert=True)
        return

    group = str(raw_group)
    today = datetime.now(MOSCOW_TZ).date()
    semester_info = await timetable_manager.get_semester_info_for(today)
    weeks_data = collect_target_weeks(timetable_manager, group, is_group_target=is_group_target)
    user_rules = await _get_user_rules_for_target(manager, user_id, group)
    if user_rules:
        weeks_data = apply_rules_to_weeks(weeks_data, user_rules)
    ics_bytes = generate_schedule_ics(
        group,
        weeks_data,
        semester_info,
        reference_date=today,
        is_teacher=not is_group_target,
    )
    if not ics_bytes:
        await callback.answer(i18n.get("ics_export_empty", lang=lang), show_alert=True)
        return

    await callback.answer()
    doc = BufferedInputFile(ics_bytes, filename=build_ics_filename(group))
    caption = i18n.get("ics_export_caption", lang=lang, target=html.escape(group))
    msg: Any = callback.message
    await msg.answer_document(document=doc, caption=caption, parse_mode="HTML")
    track_event(
        manager.middleware_data,
        user_id,
        "domain",
        "export_ics",
        "ics_exported",
        {"target_type": "group" if is_group_target else "teacher"},
    )


async def on_help_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await manager.start(About.page_1, mode=StartMode.NORMAL)


async def on_feedback_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    ctx = manager.current_context()
    dialog_data = ctx.dialog_data if isinstance(getattr(ctx, "dialog_data", None), dict) else {}
    group = dialog_data.get(DialogDataKeys.GROUP)
    target_date = dialog_data.get(DialogDataKeys.CURRENT_DATE_ISO, "")
    if group:
        context = f"{group}, {target_date}".strip(", ")
        await manager.start(
            Feedback.enter_feedback,
            data={"feedback_context": context},
            mode=StartMode.NORMAL,
        )
        return
    await manager.start(Feedback.enter_feedback, mode=StartMode.NORMAL)


async def on_change_group_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await manager.start(MainMenu.choose_user_type, mode=StartMode.RESET_STACK)


async def on_make_my_group_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    user_data_manager = manager.middleware_data.get("user_data_manager")
    user_id = callback.from_user.id if callback.from_user else None
    ctx = manager.current_context()
    group = ctx.dialog_data.get(DialogDataKeys.GROUP)
    is_group_target = ctx.dialog_data.get("is_group_target", True)
    if user_data_manager and user_id and group and group != "N/A":
        await user_data_manager.set_user_group(user_id=user_id, group=group)
        await user_data_manager.set_user_type(user_id=user_id, user_type="student" if is_group_target else "teacher")
        lang = await user_data_manager.get_user_language(user_id)
        await callback.answer(i18n.get("group_saved_as_mine", lang=lang, group=group))
        return
    await callback.answer()


async def on_my_group_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    user_data_manager = manager.middleware_data.get("user_data_manager")
    user_id = callback.from_user.id if callback.from_user else None
    saved_group = await user_data_manager.get_user_group(user_id) if user_data_manager and user_id else None
    if saved_group:
        await manager.start(Schedule.view, data={DialogDataKeys.GROUP: saved_group}, mode=StartMode.RESET_STACK)
        return
    try:
        await callback.answer()
    except Exception:
        pass


async def on_more_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await manager.switch_to(Schedule.more)


async def on_settings_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await manager.start(SettingsMenu.main)


async def on_find_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await manager.start(FindMenu.choice)


async def on_open_themes_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await manager.start(SettingsMenu.choose_theme)


async def on_customize_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await manager.switch_to(Schedule.customize)


def _rules_manager_from(dialog_manager: DialogManager) -> UserScheduleRulesManager | None:
    udm = dialog_manager.middleware_data.get("user_data_manager")
    session_factory = getattr(udm, "async_session_maker", None) if udm else None
    if not session_factory:
        return None
    redis_client = getattr(dialog_manager.middleware_data.get("manager"), "redis", None)
    return UserScheduleRulesManager(session_factory, redis_client)


def _collect_group_subjects(manager_obj: Any, group: str, is_group_target: bool) -> list[str]:
    weeks_data = collect_target_weeks(manager_obj, group, is_group_target=is_group_target)
    seen: dict[str, str] = {}
    for week_dict in weeks_data.values():
        for lessons in week_dict.values():
            for lesson in lessons:
                subj = str(lesson.get("subject") or "").strip()
                if subj and subj.upper() not in seen:
                    seen[subj.upper()] = subj
    return sorted(seen.values(), key=str.upper)


async def get_customize_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    ctx = dialog_manager.current_context()
    group = str(ctx.dialog_data.get(DialogDataKeys.GROUP) or "")
    is_group_target = bool(ctx.dialog_data.get("is_group_target", True))
    user_id = dialog_manager.event.from_user.id if dialog_manager.event and dialog_manager.event.from_user else None
    rules_mgr = _rules_manager_from(dialog_manager)
    rules = await rules_mgr.get_rules(user_id, group) if (rules_mgr and user_id and group) else []

    hidden_set = {str(r.get("subject") or "").strip().upper() for r in rules if r.get("rule_type") == "hide_subject"}
    notes_cnt = sum(1 for r in rules if r.get("rule_type") == "note")
    custom_cnt = sum(1 for r in rules if r.get("rule_type") == "custom_lesson")

    manager_obj = dialog_manager.middleware_data.get("manager")
    all_subjects = _collect_group_subjects(manager_obj, group, is_group_target) if manager_obj and group else []
    subject_items = [
        {
            "idx": str(idx),
            "subject": subj,
            "short": subj[:26] + ("…" if len(subj) > 26 else ""),
            "is_hidden": subj.upper() in hidden_set,
        }
        for idx, subj in enumerate(all_subjects)
    ]
    ctx.dialog_data["customize_subjects"] = all_subjects

    summary_lines = [
        f"🚫 Скрыто предметов: <b>{len(hidden_set)}</b>",
        f"📝 Заметок к парам: <b>{notes_cnt}</b>",
        f"➕ Своих пар: <b>{custom_cnt}</b>",
    ]
    if rules:
        summary_lines.append("")
        for r in rules[:8]:
            rtype = r.get("rule_type")
            subj = html.escape(str(r.get("subject") or ""))
            if rtype == "hide_subject":
                summary_lines.append(f"• 🚫 {subj}")
            elif rtype == "note":
                note = html.escape(str((r.get("payload") or {}).get("note") or ""))
                summary_lines.append(f"• 📝 {subj}: <i>{note}</i>")
            elif rtype == "custom_lesson":
                summary_lines.append(f"• ➕ {r.get('day_name')} {r.get('start_time')} — {subj}")

    selected_note_subj = str(ctx.dialog_data.get("customize_note_subject") or "").strip()
    return {
        "customize_group": html.escape(group),
        "customize_summary": "\n".join(summary_lines),
        "subjects": subject_items,
        "has_rules": bool(rules),
        "subjects_hint": ", ".join(html.escape(s) for s in all_subjects[:8]),
        "note_subject_suffix": f": {html.escape(selected_note_subj)}" if selected_note_subj else "",
    }


async def on_toggle_hide_subject(callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str) -> None:
    ctx = manager.current_context()
    subjects: list[str] = list(ctx.dialog_data.get("customize_subjects") or [])  # type: ignore[arg-type]
    try:
        subj = subjects[int(item_id)]
    except (ValueError, IndexError):
        await callback.answer("Предмет не найден", show_alert=True)
        return
    group = str(ctx.dialog_data.get(DialogDataKeys.GROUP) or "")
    user_id = callback.from_user.id if callback.from_user else None
    rules_mgr = _rules_manager_from(manager)
    if not rules_mgr or not user_id or not group:
        await callback.answer("Недоступно", show_alert=True)
        return
    hidden = await rules_mgr.toggle_hide_subject(user_id, group, subj)
    track_event(
        manager.middleware_data,
        user_id,
        "domain",
        "lesson_rules",
        "lesson_rule_toggled",
        {"rule_type": "hide_subject", "hidden": hidden},
    )
    await callback.answer(f"🚫 Скрыт: {subj}" if hidden else f"✅ Возвращён: {subj}")


async def on_reset_custom_rules(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    ctx = manager.current_context()
    group = str(ctx.dialog_data.get(DialogDataKeys.GROUP) or "")
    user_id = callback.from_user.id if callback.from_user else None
    rules_mgr = _rules_manager_from(manager)
    if rules_mgr and user_id and group:
        deleted = await rules_mgr.clear_rules(user_id, group)
        track_event(
            manager.middleware_data,
            user_id,
            "domain",
            "lesson_rules",
            "lesson_rules_cleared",
            {"deleted": deleted},
        )
        await callback.answer(f"↺ Сброшено правил: {deleted}")
    else:
        await callback.answer()


async def on_select_note_subject(callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str) -> None:
    ctx = manager.current_context()
    subjects: list[str] = list(ctx.dialog_data.get("customize_subjects") or [])  # type: ignore[arg-type]
    try:
        subj = subjects[int(item_id)]
    except (ValueError, IndexError):
        await callback.answer("Предмет не найден", show_alert=True)
        return
    ctx.dialog_data["customize_note_subject"] = subj
    await manager.switch_to(Schedule.customize_note_input)


async def on_custom_note_input(message: Message, message_input: MessageInput, manager: DialogManager) -> None:
    raw = (message.text or "").strip()
    ctx = manager.current_context()
    selected_subj = str(ctx.dialog_data.get("customize_note_subject") or "").strip()
    if "|" in raw:
        subj_part, note_part = [p.strip() for p in raw.split("|", 1)]
    elif selected_subj and raw:
        subj_part, note_part = selected_subj, raw
    else:
        await message.reply("Формат: <code>Предмет | Текст заметки</code>", parse_mode="HTML")
        return
    if not subj_part or not note_part:
        await message.reply("Укажите и предмет, и текст заметки.", parse_mode="HTML")
        return
    group = str(ctx.dialog_data.get(DialogDataKeys.GROUP) or "")
    subjects: list[str] = list(ctx.dialog_data.get("customize_subjects") or [])  # type: ignore[arg-type]
    matched = next((s for s in subjects if subj_part.lower() in s.lower()), subj_part)
    rules_mgr = _rules_manager_from(manager)
    user_id = message.from_user.id if message.from_user else None
    if not rules_mgr or not user_id or not group:
        await message.reply("❌ Не удалось сохранить заметку.")
        return
    await rules_mgr.add_note(user_id, group, matched, note_part)
    ctx.dialog_data.pop("customize_note_subject", None)
    track_event(manager.middleware_data, user_id, "domain", "lesson_rules", "lesson_rule_created", {"rule_type": "note"})
    await message.reply(f"✅ Заметка для <b>{html.escape(matched)}</b> сохранена.", parse_mode="HTML")
    await manager.switch_to(Schedule.customize)


async def on_custom_lesson_input(message: Message, message_input: MessageInput, manager: DialogManager) -> None:
    raw = (message.text or "").strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3:
        await message.reply(
            "Формат: <code>День | ЧЧ:ММ-ЧЧ:ММ | Предмет | Ауд. | чёт/нечёт</code>",
            parse_mode="HTML",
        )
        return
    day_raw, time_raw, subject = parts[0], parts[1], parts[2]
    room = parts[3] if len(parts) >= 4 else ""
    week_raw = parts[4].lower() if len(parts) >= 5 else ""

    day_map_lower = {
        "понедельник": "Понедельник",
        "пн": "Понедельник",
        "вторник": "Вторник",
        "вт": "Вторник",
        "среда": "Среда",
        "ср": "Среда",
        "четверг": "Четверг",
        "чт": "Четверг",
        "пятница": "Пятница",
        "пт": "Пятница",
        "суббота": "Суббота",
        "сб": "Суббота",
    }
    day_name = day_map_lower.get(day_raw.lower())
    if not day_name:
        await message.reply("❌ Укажите день недели (Понедельник..Суббота или Пн..Сб).")
        return

    time_clean = time_raw.replace("–", "-").replace("—", "-")
    if "-" not in time_clean:
        await message.reply("❌ Укажите время в формате ЧЧ:ММ-ЧЧ:ММ.")
        return
    start_raw, end_raw = [p.strip() for p in time_clean.split("-", 1)]
    try:
        datetime.strptime(start_raw, "%H:%M")
        datetime.strptime(end_raw, "%H:%M")
    except ValueError:
        await message.reply("❌ Неверный формат времени. Пример: 18:30-20:00.")
        return

    week_key = None
    if week_raw.startswith("неч"):
        week_key = "odd"
    elif week_raw.startswith("чёт") or week_raw.startswith("чет"):
        week_key = "even"

    ctx = manager.current_context()
    group = str(ctx.dialog_data.get(DialogDataKeys.GROUP) or "")
    rules_mgr = _rules_manager_from(manager)
    user_id = message.from_user.id if message.from_user else None
    if not rules_mgr or not user_id or not group:
        await message.reply("❌ Не удалось добавить пару.")
        return
    await rules_mgr.add_custom_lesson(
        user_id,
        group,
        day_name=day_name,
        start_time=start_raw,
        end_time=end_raw,
        subject=subject,
        room=room,
        week_key=week_key,
    )
    track_event(
        manager.middleware_data,
        user_id,
        "domain",
        "lesson_rules",
        "lesson_rule_created",
        {"rule_type": "custom_lesson"},
    )
    await message.reply(
        f"✅ Пара <b>{html.escape(subject)}</b> добавлена ({day_name}, {start_raw}-{end_raw}).", parse_mode="HTML"
    )
    await manager.switch_to(Schedule.customize)


async def on_share_group_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Отправляет готовую карточку со ссылкой ?start=grp_... и кнопкой выбора чата группы."""
    ctx = manager.current_context()
    raw_group = ctx.dialog_data.get(DialogDataKeys.GROUP)
    group = str(raw_group or "").strip()
    if not is_shareable_group(group):
        await callback.answer()
        return

    user_data_manager = manager.middleware_data.get("user_data_manager")
    user_id = callback.from_user.id if callback.from_user else None
    lang = await user_data_manager.get_user_language(user_id) if user_data_manager and user_id else "ru"

    deep_link = build_group_deeplink(group)
    share_url = build_group_share_url(group, lang=lang)
    text = i18n.get("share_group_message", lang=lang, group=html.escape(group), link=html.escape(deep_link))
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=i18n.get("btn_share_pick_chat", lang=lang), url=share_url)]]
    )
    track_event(manager.middleware_data, user_id, "domain", "share_group", "share_group_clicked", {"group": group})
    await callback.answer()
    cb_msg: Any = callback.message
    await cb_msg.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)


async def on_exams_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Отправляет персонализированную карточку экзаменов в теме пользователя (или текстом в fallback)."""
    from bot.tasks import send_exam_card_task

    ctx = manager.current_context()
    group = str(ctx.dialog_data.get(DialogDataKeys.GROUP) or "").strip()
    user_data_manager = manager.middleware_data.get("user_data_manager")
    user_id = callback.from_user.id if callback.from_user else None
    lang = await user_data_manager.get_user_language(user_id) if user_data_manager and user_id else "ru"
    manager_obj: Any = manager.middleware_data.get("manager")

    exam_data: dict[str, Any] | None = None
    if manager_obj and hasattr(manager_obj, "get_exam_schedule"):
        exam_data = await manager_obj.get_exam_schedule()

    entry = (exam_data or {}).get("groups", {}).get(group.upper()) if isinstance(exam_data, dict) else None
    has_exams = bool(entry and entry.get("exams"))
    track_event(
        manager.middleware_data,
        user_id,
        "domain",
        "exams",
        "exams_viewed",
        {"group": group.upper(), "found": has_exams},
    )
    if not has_exams:
        await callback.answer()
        cb_msg: Any = callback.message
        await cb_msg.answer(
            i18n.get("exams_not_found_group", lang=lang, group=html.escape(group.upper() or "N/A")),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    share_btn = InlineKeyboardButton(
        text=i18n.get("btn_share_group", lang=lang),
        url=build_exam_share_url(group, lang=lang),
    )
    markup = InlineKeyboardMarkup(inline_keyboard=[[share_btn]])
    if user_id:
        user_theme = await user_data_manager.get_user_theme(user_id) if user_data_manager else "standard"
        await callback.answer(i18n.get("exams_generating_notice", lang=lang))
        send_exam_card_task.send(
            user_id,
            group.upper(),
            user_theme or "standard",
            lang,
            False,
            markup.model_dump_json(),
        )
        return

    await callback.answer()
    cb_msg = callback.message
    text = format_group_exam_schedule(group, entry, lang=lang, for_broadcast=False)
    await cb_msg.answer(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)


async def on_wrapped_click(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Ставит в очередь персональную карточку Voenmeh Wrapped 2026."""
    from bot.tasks import send_wrapped_card_task

    ctx = manager.current_context()
    group = str(ctx.dialog_data.get(DialogDataKeys.GROUP) or "").strip().upper()
    user_id = callback.from_user.id if callback.from_user else None
    if not user_id or not group or not is_shareable_group(group):
        await callback.answer("Недоступно для этой цели", show_alert=True)
        return

    udm = manager.middleware_data.get("user_data_manager")
    lang = "ru"
    theme = "standard"
    grp_cnt, grp_rank, passed_cnt = 0, 0, 0
    days_in_bot, theme_share_pct = 0, 0.0
    if udm:
        lang = (await udm.get_user_language(user_id)) or "ru"
        theme = (await udm.get_user_theme(user_id)) or "standard"
        gs = await udm.get_group_social_stats(group)
        if isinstance(gs, tuple) and len(gs) == 2:
            grp_cnt, grp_rank = int(gs[0]), int(gs[1])
        passed = await udm.get_passed_exams(user_id)
        if isinstance(passed, list):
            passed_cnt = len(passed)
        personal = await udm.get_user_wrapped_personal(user_id, theme)
        if isinstance(personal, tuple) and len(personal) == 2:
            days_in_bot, theme_share_pct = int(personal[0]), float(personal[1])

    track_event(manager.middleware_data, user_id, "domain", "wrapped", "wrapped_requested", {"group": group})
    send_wrapped_card_task.send(user_id, group, theme, lang, grp_cnt, grp_rank, passed_cnt, days_in_bot, theme_share_pct)
    await callback.answer(i18n.get("wrapped_generating_notice", lang=lang))


def _when_has_lessons(data: dict, widget: object, manager: object) -> bool:
    return bool(data.get("has_lessons"))


def _when_show_schedule_text(data: dict, widget: object, manager: object) -> bool:
    return bool(data.get("show_schedule_text"))


def _when_no_lessons(data: dict, widget: object, manager: object) -> bool:
    return not data.get("has_lessons") and not data.get("show_schedule_text")


def _when_show_my_group(data: dict, widget: object, manager: object) -> bool:
    return bool(data.get("show_my_group"))


def _when_show_gost_report(data: dict, widget: object, manager: object) -> bool:
    return bool(data.get("show_gost_report"))


def _when_show_share_group(data: dict, widget: object, manager: object) -> bool:
    return bool(data.get("show_share_group"))


def _when_show_exams_btn(data: dict, widget: object, manager: object) -> bool:
    return bool(data.get("show_exams_btn"))


def _when_show_session_exams(data: dict, widget: object, manager: object) -> bool:
    return bool(data.get("show_session_exams"))


async def on_news_clicked(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Fallback: send the news channel URL if a URL button is unavailable."""
    await callback.answer()
    cb_msg: Any = callback.message
    await cb_msg.answer(news_channel_url())


async def on_inline_back(callback: CallbackQuery, dialog_manager: DialogManager) -> None:
    # Удаляем медиасообщение с изображением и остаёмся в текущем окне диалога
    try:
        cb_msg: Any = callback.message
        await cb_msg.delete()
    except Exception:
        pass
    try:
        await callback.answer()
    except Exception:
        pass


async def get_referral_hub_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """Готовит экран «Активити» (бонусы за приглашения) и «Битву групп Военмеха»."""
    ctx = dialog_manager.current_context()
    group = str(ctx.dialog_data.get(DialogDataKeys.GROUP) or "").strip().upper()
    user_id = dialog_manager.event.from_user.id if dialog_manager.event and dialog_manager.event.from_user else 0
    udm: Any = dialog_manager.middleware_data.get("user_data_manager")
    lang = await udm.get_user_language(user_id) if (udm and user_id) else "ru"

    stats = {"count": 0, "unlocked_themes": False, "gost_bonus_unlocked": False}
    if udm and user_id and hasattr(udm, "get_referral_stats"):
        raw = await udm.get_referral_stats(user_id)
        if isinstance(raw, dict):
            stats = raw

    group_cnt, group_rank = 0, 0
    if group and udm and hasattr(udm, "get_group_social_stats"):
        raw_gs = await udm.get_group_social_stats(group)
        if isinstance(raw_gs, tuple) and len(raw_gs) == 2:
            group_cnt, group_rank = raw_gs

    top_groups: list[tuple[str, int]] = []
    if udm and hasattr(udm, "get_top_student_groups"):
        raw_top = await udm.get_top_student_groups(10)
        if isinstance(raw_top, list):
            top_groups = raw_top

    count = int(stats.get("count", 0))
    themes_ok = "✅" if stats.get("unlocked_themes") else "⬜"
    gost_ok = "✅" if stats.get("gost_bonus_unlocked") else "⬜"
    rank_lines = "\n".join(
        f"{idx}. <b>{html.escape(g)}</b> — {c} чел." + (" 👈 вы" if g.upper() == group else "")
        for idx, (g, c) in enumerate(top_groups, 1)
    )
    if not rank_lines:
        rank_lines = "<i>Рейтинг собирается...</i>"
    group_pos = f"\n👥 Ваша группа <b>{html.escape(group)}</b>: <b>{group_cnt}</b> чел. (#{group_rank})\n" if group_cnt else ""

    from core.themes import PUBLIC_THEMES_COUNT

    text = (
        "🎁 <b>Бонусы за друзей и Битва групп</b>\n\n"
        f"Приглашено друзей: <b>{count} / 3</b>\n"
        f"{themes_ok} <b>1 друг</b> — все {PUBLIC_THEMES_COUNT} тем оформления без подписки\n"
        f"{gost_ok} <b>3 друга</b> — +1 бесплатная лаба по ГОСТ в @auditorium_404_bot\n"
        f"{group_pos}\n"
        f"🏆 <b>Битва групп ВОЕНМЕХа (Топ-10):</b>\n{rank_lines}"
    )
    return {
        "referral_hub_text": text,
        "referral_share_url": build_referral_share_url(user_id, group=group or None, lang=lang or "ru"),
        "gost_bonus_unlocked": bool(stats.get("gost_bonus_unlocked")),
        "gost_bonus_url": f"https://t.me/auditorium_404_bot?start=ref_bonus_{user_id}",
        "show_share_group": bool(is_shareable_group(group)),
        "startgroup_url": build_startgroup_url(group),
        "btn_invite_friend": i18n.get("btn_invite_friend", lang=lang or "ru"),
        "btn_claim_gost_bonus": i18n.get("btn_claim_gost_bonus", lang=lang or "ru"),
        "btn_share_group": i18n.get("btn_share_group", lang=lang or "ru"),
        "btn_add_to_group_chat": i18n.get("btn_add_to_group_chat", lang=lang or "ru"),
        "btn_back": i18n.get("btn_back", lang=lang or "ru"),
    }


def _exam_item_key(ex: dict[str, Any]) -> str:
    return f"{ex.get('date_iso', '')}:{ex.get('subject', '')}"[:64]


async def get_exam_checklist_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """Готовит интерактивный чек-лист закрытия сессии с отметкой «✅ Сдал»."""
    ctx = dialog_manager.current_context()
    group = str(ctx.dialog_data.get(DialogDataKeys.GROUP) or "").strip().upper()
    user_id = dialog_manager.event.from_user.id if dialog_manager.event and dialog_manager.event.from_user else 0
    udm: Any = dialog_manager.middleware_data.get("user_data_manager")
    tm: Any = dialog_manager.middleware_data.get("manager")
    lang = await udm.get_user_language(user_id) if (udm and user_id) else "ru"

    exam_data = await tm.get_exam_schedule() if (tm and hasattr(tm, "get_exam_schedule")) else None
    entry = ((exam_data or {}).get("groups") or {}).get(group) if isinstance(exam_data, dict) else None
    exams = list((entry or {}).get("exams") or [])

    passed_keys = set(await udm.get_passed_exams(user_id) if (udm and user_id and hasattr(udm, "get_passed_exams")) else [])
    items = []
    for idx, ex in enumerate(exams):
        key = _exam_item_key(ex)
        is_done = key in passed_keys
        subj = str(ex.get("subject") or "Экзамен")
        short = f"{ex.get('date_label') or ex.get('date_iso', '')} · {subj}"
        items.append({"idx": str(idx), "key": key, "label": short[:32], "is_done": is_done})
    ctx.dialog_data["exam_checklist_keys"] = [it["key"] for it in items]

    total = len(items)
    done_cnt = sum(1 for it in items if it["is_done"])
    all_done = total > 0 and done_cnt == total
    if not items:
        header = f"ℹ️ Для группы <b>{html.escape(group)}</b> экзамены пока не найдены."
    elif all_done:
        header = (
            f"🎉 <b>Сессия закрыта! ({done_cnt}/{total})</b>\n\n"
            f"Поздравляем, группа <b>{html.escape(group)}</b>! Поделись победой в чате 👇"
        )
    else:
        header = (
            f"🎓 <b>Экзамены и трекер сессии ({html.escape(group)})</b>\n\n"
            f"Сдано: <b>{done_cnt} / {total}</b>\n"
            f"<i>Нажимайте на экзамен после сдачи:</i>"
        )

    return {
        "exam_checklist_text": header,
        "exam_items": items,
        "has_exams_checklist": bool(items),
        "all_exams_passed": all_done,
        "share_session_closed_url": build_exam_share_url(group, lang=lang or "ru"),
        "btn_exams_card": i18n.get("btn_exams_card", lang=lang or "ru"),
        "btn_share_session_closed": i18n.get("btn_share_session_closed", lang=lang or "ru"),
        "btn_back": i18n.get("btn_back", lang=lang or "ru"),
    }


async def on_toggle_exam_passed(callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str) -> None:
    ctx = manager.current_context()
    keys: list[str] = list(ctx.dialog_data.get("exam_checklist_keys") or [])  # type: ignore[arg-type]
    try:
        exam_key = keys[int(item_id)]
    except (ValueError, IndexError):
        await callback.answer("Экзамен не найден", show_alert=True)
        return
    udm: Any = manager.middleware_data.get("user_data_manager")
    user_id = callback.from_user.id if callback.from_user else 0
    if not udm or not user_id or not hasattr(udm, "toggle_passed_exam"):
        await callback.answer("Недоступно", show_alert=True)
        return
    updated = await udm.toggle_passed_exam(user_id, exam_key)
    track_event(manager.middleware_data, user_id, "domain", "exams", "exam_passed_toggled", {"done": exam_key in updated})
    await callback.answer("✅ Отмечено как сданное!" if exam_key in updated else "⬜ Отметка снята")


async def auto_delete_old_messages(manager: DialogManager, user_id: int, keep_last: int = 3) -> None:
    """
    Deprecated shim. Cleanup now handled by CleanupBot and middleware.
    """
    return


async def track_message(manager: DialogManager, user_id: int, message_id: int) -> None:
    """
    Deprecated shim. Tracking now handled automatically.
    """
    return


schedul_dialog_windows = [
    Window(
        StaticMedia(
            path=NO_LESSONS_IMAGE_PATH,
            type=ContentType.PHOTO,
            when=_when_no_lessons,
        ),
        Format("{dynamic_header}", when=_when_has_lessons),
        Format("{progress_bar}", when=_when_has_lessons),
        Format("{empty_caption}", when=_when_no_lessons),
        Format("{schedule_text}", when=_when_show_schedule_text),
        Row(
            Button(
                Const("⏪"),
                id=WidgetIds.PREV_WEEK,
                on_click=lambda c, b, m: on_date_shift(c, b, m, -7),
            ),
            Button(
                Const("◀️"),
                id=WidgetIds.PREV_DAY,
                on_click=lambda c, b, m: on_date_shift(c, b, m, -1),
            ),
            Button(Format("{nav_date_label}"), id=WidgetIds.TODAY, on_click=on_today_click),
            Button(
                Const("▶️"),
                id=WidgetIds.NEXT_DAY,
                on_click=lambda c, b, m: on_date_shift(c, b, m, 1),
            ),
            Button(
                Const("⏩"),
                id=WidgetIds.NEXT_WEEK,
                on_click=lambda c, b, m: on_date_shift(c, b, m, 7),
            ),
        ),
        Row(
            Button(
                Format("{btn_week}"),
                id="week_as_image",
                on_click=on_full_week_image_click,
            ),
            Button(
                Format("{btn_search}"),
                id=WidgetIds.FIND_BTN,
                on_click=on_find_click,
            ),
            Button(
                Format("{btn_more}"),
                id=WidgetIds.MORE,
                on_click=on_more_click,
            ),
        ),
        Row(
            Button(
                Format("{btn_exams}"),
                id="session_exams_btn",
                on_click=on_exams_click,
            ),
            when=_when_show_session_exams,
        ),
        Row(
            Url(
                Format("{btn_gost_report}"),
                Format("{gost_report_url}"),
                id="gost_report_url",
            ),
            when=_when_show_gost_report,
        ),
        Row(
            Button(
                Format("{btn_my_group}"),
                id=WidgetIds.MY_GROUP,
                on_click=on_my_group_click,
            ),
            Button(
                Format("{btn_make_my_group}"),
                id="make_my_group",
                on_click=on_make_my_group_click,
            ),
            when=_when_show_my_group,
        ),
        LinkPreview(is_disabled=True),
        state=Schedule.view,
        getter=get_schedule_data,
        parse_mode="HTML",
    ),
    Window(
        Format("{more_title}"),
        Row(
            Button(Format("{btn_themes_short}"), id="more_themes_btn", on_click=on_open_themes_click),
            Button(Format("{btn_settings}"), id=WidgetIds.SETTINGS, on_click=on_settings_click),
        ),
        Row(
            SwitchTo(
                Format("{btn_exams}"),
                id="more_exam_checklist",
                state=Schedule.exam_checklist,
                when=_when_show_exams_btn,
            ),
            Button(
                Format("{btn_wrapped}"),
                id="open_wrapped",
                on_click=on_wrapped_click,
                when=_when_show_share_group,
            ),
        ),
        Row(
            SwitchTo(Format("{btn_referral_hub}"), id="more_referral_hub", state=Schedule.referral_hub),
            Button(Format("{btn_customize}"), id="customize_schedule", on_click=on_customize_click),
        ),
        Row(
            Button(Format("{btn_text_week}"), id="week_as_text", on_click=on_text_week_click),
            Button(Format("{btn_export_ics}"), id="export_ics", on_click=on_export_ics_click),
        ),
        Row(
            Button(Format("{btn_change_group}"), id=WidgetIds.CHANGE_GROUP, on_click=on_change_group_click),
            Button(Format("{btn_feedback}"), id="feedback_btn", on_click=on_feedback_click),
        ),
        SwitchTo(Format("{btn_back}"), id="more_back", state=Schedule.view),
        LinkPreview(is_disabled=True),
        state=Schedule.more,
        getter=get_schedule_data,
        parse_mode="HTML",
    ),
    Window(
        Format("{full_quality_gate_text}"),
        Row(
            Button(
                Format("{btn_check_subscription}"),
                id="quality_gate_check",
                on_click=on_check_subscription_button,
            ),
            SwitchTo(Format("{btn_back}"), id="quality_gate_back", state=Schedule.view),
        ),
        state=Schedule.full_quality_gate,
        getter=get_schedule_data,
        parse_mode="HTML",
    ),
    Window(
        Const(
            "🖼 Генерация или показ расписания недели выполняется в отдельном сообщении. " "Нажмите ◀️ Назад внизу изображения."
        ),
        Row(
            Button(
                Format("{btn_original}"),
                id="send_original_file_week",
                on_click=on_send_original_file,
            ),
            Button(
                Format("{btn_back}"),
                id="noop_back_to_day",
                on_click=lambda c, b, m: m.switch_to(Schedule.view),
            ),
        ),
        state=Schedule.week_image_view,
        getter=get_week_image_data,
    ),
    Window(
        Format(
            "✏️ <b>Настройка расписания ({customize_group})</b>\n\n"
            "{customize_summary}\n\n"
            "<i>Все правки применяются к экрану дня, картинке недели, календарю .ics и уведомлениям.</i>"
        ),
        Column(
            SwitchTo(Const("🚫 Скрыть / вернуть предмет"), id="to_cust_hide", state=Schedule.customize_hide),
            SwitchTo(Const("📝 Добавить заметку к паре"), id="to_cust_note", state=Schedule.customize_note_subject),
            SwitchTo(Const("➕ Добавить свою пару"), id="to_cust_add", state=Schedule.customize_add_input),
            Button(Const("↺ Сбросить все правки"), id="reset_custom_rules", on_click=on_reset_custom_rules, when="has_rules"),
        ),
        SwitchTo(Const("◀️ Назад"), id="cust_back_more", state=Schedule.more),
        state=Schedule.customize,
        getter=get_customize_data,
        parse_mode="HTML",
    ),
    Window(
        Format(
            "🚫 <b>Скрыть или вернуть предмет ({customize_group})</b>\n\nНажмите на предмет, чтобы скрыть его или вернуть:"
        ),
        Column(
            Select(
                Jinja("{% if item.is_hidden %}🚫 {{ item.short }}{% else %}✅ {{ item.short }}{% endif %}"),
                id="toggle_hide_subj",
                item_id_getter=lambda item: item["idx"],
                items="subjects",
                on_click=on_toggle_hide_subject,
            )
        ),
        SwitchTo(Const("◀️ Назад"), id="cust_hide_back", state=Schedule.customize),
        state=Schedule.customize_hide,
        getter=get_customize_data,
        parse_mode="HTML",
    ),
    Window(
        Format("📝 <b>Заметка к паре ({customize_group})</b>\n\nВыберите предмет:"),
        Column(
            Select(
                Format("📌 {item[short]}"),
                id="pick_note_subj",
                item_id_getter=lambda item: item["idx"],
                items="subjects",
                on_click=on_select_note_subject,
            )
        ),
        SwitchTo(Const("◀️ Назад"), id="cust_note_subj_back", state=Schedule.customize),
        state=Schedule.customize_note_subject,
        getter=get_customize_data,
        parse_mode="HTML",
    ),
    Window(
        Format(
            "📝 <b>Заметка к паре{note_subject_suffix}</b>\n\n"
            "Просто отправьте текст заметки (или <code>Предмет | Текст</code>).\n"
            "Например: <code>2 подгруппа, лаба №3</code>\n\n"
            "<i>Предметы группы: {subjects_hint}</i>"
        ),
        MessageInput(on_custom_note_input, content_types=[ContentType.TEXT]),
        SwitchTo(Const("◀️ Отмена"), id="cust_note_back", state=Schedule.customize),
        state=Schedule.customize_note_input,
        getter=get_customize_data,
        parse_mode="HTML",
    ),
    Window(
        Const(
            "➕ <b>Добавить свою пару</b>\n\n"
            "Отправьте сообщение в формате:\n"
            "<code>День | ЧЧ:ММ-ЧЧ:ММ | Предмет | Ауд. | чёт/нечёт</code>\n\n"
            "Пример: <code>Пятница | 18:30-20:00 | Английский клуб | 219* | нечёт</code>\n"
            "<i>Аудитория и чётность недели необязательны.</i>"
        ),
        MessageInput(on_custom_lesson_input, content_types=[ContentType.TEXT]),
        SwitchTo(Const("◀️ Отмена"), id="cust_add_back", state=Schedule.customize),
        state=Schedule.customize_add_input,
        parse_mode="HTML",
    ),
    Window(
        Format("{referral_hub_text}"),
        Row(
            Url(Format("{btn_invite_friend}"), Format("{referral_share_url}"), id="ref_invite_url"),
            Url(
                Format("{btn_claim_gost_bonus}"),
                Format("{gost_bonus_url}"),
                id="ref_claim_gost_url",
                when="gost_bonus_unlocked",
            ),
        ),
        Button(
            Format("{btn_share_group}"),
            id="share_group_btn",
            on_click=on_share_group_click,
            when="show_share_group",
        ),
        Url(
            Format("{btn_add_to_group_chat}"),
            Format("{startgroup_url}"),
            id="add_to_group_chat_url",
            when="show_share_group",
        ),
        SwitchTo(Format("{btn_back}"), id="ref_hub_back", state=Schedule.more),
        LinkPreview(is_disabled=True),
        state=Schedule.referral_hub,
        getter=get_referral_hub_data,
        parse_mode="HTML",
    ),
    Window(
        Format("{exam_checklist_text}"),
        Button(
            Format("{btn_exams_card}"),
            id="show_exams_btn",
            on_click=on_exams_click,
            when="has_exams_checklist",
        ),
        Column(
            Select(
                Jinja("{% if item.is_done %}✅ {{ item.label }}{% else %}⬜ {{ item.label }}{% endif %}"),
                id="toggle_exam_passed",
                item_id_getter=lambda item: item["idx"],
                items="exam_items",
                on_click=on_toggle_exam_passed,
            ),
            when="has_exams_checklist",
        ),
        Url(
            Format("{btn_share_session_closed}"),
            Format("{share_session_closed_url}"),
            id="share_session_closed_url",
            when="all_exams_passed",
        ),
        SwitchTo(Format("{btn_back}"), id="exam_checklist_back", state=Schedule.more),
        LinkPreview(is_disabled=True),
        state=Schedule.exam_checklist,
        getter=get_exam_checklist_data,
        parse_mode="HTML",
    ),
    # Окно гейта подписки временно отключено
]

schedule_dialog = Dialog(*schedul_dialog_windows)
