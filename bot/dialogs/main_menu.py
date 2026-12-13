import html
import random
from typing import Any, cast

from aiogram.types import CallbackQuery, Message
from aiogram_dialog import Dialog, DialogManager, StartMode, Window
from aiogram_dialog.widgets.input import MessageInput
from aiogram_dialog.widgets.kbd import Button, Column, Row, Select
from aiogram_dialog.widgets.media import StaticMedia
from aiogram_dialog.widgets.text import Format
from thefuzz import process

from core.config import WELCOME_IMAGE_PATH
from core.event_tracker import track_event
from core.i18n import i18n
from core.manager import TimetableManager
from core.text_utils import normalize_group_name
from core.user_data import UserDataManager

from .constants import DialogDataKeys, WidgetIds
from .states import About, MainMenu, Schedule


async def get_main_menu_data(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """
    Выбирает случайную группу для примера в приветственном сообщении.
    """
    manager = cast(TimetableManager, dialog_manager.middleware_data.get("manager"))
    # Получаем список групп, исключая служебные ключи
    groups = [g for g in manager._schedules.keys() if not g.startswith("__")]

    # Выбираем случайную группу или используем запасной вариант
    random_group = random.choice(groups) if groups else "О735Б"

    assert dialog_manager.event.from_user is not None
    user_id = dialog_manager.event.from_user.id
    user_data_manager = cast(UserDataManager, dialog_manager.middleware_data.get("user_data_manager"))
    user_lang = await user_data_manager.get_user_language(user_id)

    # Реинициализируем функцию перевода с актуальным языком из БД
    def _(k: str, **kw: Any) -> str:
        return cast(str, i18n.get(k, lang=user_lang, **kw))

    start_data = dialog_manager.start_data if isinstance(dialog_manager.start_data, dict) else {}
    invited_group = str(start_data.get("invited_group") or dialog_manager.dialog_data.get("invited_group") or "")
    target_for_social = invited_group or str(dialog_manager.dialog_data.get(DialogDataKeys.GROUP) or "")
    social_proof_line = ""
    if target_for_social and hasattr(user_data_manager, "get_group_social_stats"):
        try:
            stats = await user_data_manager.get_group_social_stats(target_for_social)
            if isinstance(stats, tuple) and len(stats) == 2:
                cnt, rank = stats
                if cnt >= 2:
                    key = "social_proof_group_rank" if 0 < rank <= 20 else "social_proof_group"
                    social_proof_line = _(key, group=html.escape(target_for_social), count=cnt, rank=rank)
        except Exception:
            social_proof_line = ""

    return {
        "random_group": random_group,
        "welcome_title": _("welcome_title"),
        "role_student": _("role_student"),
        "role_teacher": _("role_teacher"),
        "reg_student_title": _("reg_student_title", random_group=random_group),
        "reg_teacher_title": _("reg_teacher_title"),
        "back_to_role": _("back_to_role"),
        "reg_complete": _("reg_complete", group=html.escape(str(dialog_manager.dialog_data.get(DialogDataKeys.GROUP, "???")))),
        "show_tutorial": _("show_tutorial"),
        "start_using": _("start_using"),
        "lang_select_title": _("lang_select_title"),
        "btn_change_lang": _("btn_change_lang"),
        "ru_checked": "✅" if user_lang == "ru" else "",
        "en_checked": "✅" if user_lang == "en" else "",
        "zh_checked": "✅" if user_lang == "zh" else "",
        "group_suggestions": dialog_manager.dialog_data.get("group_suggestions", []),
        "teacher_suggestions": dialog_manager.dialog_data.get("teacher_suggestions", []),
        "teacher_suggestion_items": [
            (str(idx), name) for idx, name in enumerate(dialog_manager.dialog_data.get("teacher_suggestions", []))
        ],
        "onboarding_reminders_hint": _("onboarding_reminders_hint"),
        "smart_search_hint": _("smart_search_hint"),
        "social_proof_line": social_proof_line,
        "has_social_proof": bool(social_proof_line),
        "pick_suggestion": _("pick_suggestion"),
        "invited_group": invited_group,
        "invited_group_title": _("invited_group_title", group=html.escape(invited_group)),
        "btn_confirm_invited_group": _("btn_confirm_invited_group", group=invited_group),
        "btn_choose_other_group": _("btn_choose_other_group"),
    }


async def on_lang_selected(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Обрабатывает выбор языка при первом запуске."""
    assert button.widget_id is not None
    lang_code = button.widget_id.replace("lang_", "")
    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    await user_data_manager.set_user_language(callback.from_user.id, lang_code)

    # После выбора языка переходим к выбору роли
    await manager.switch_to(MainMenu.choose_user_type)


async def on_user_type_selected(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Обрабатывает выбор типа пользователя (студент/преподаватель)."""
    assert callback.data is not None
    user_type = callback.data.replace("user_type_", "")  # Извлекаем тип из callback_data (student/teacher)
    manager.dialog_data["user_type"] = user_type
    track_event(manager.middleware_data, callback.from_user.id, "domain", "onboarding", "role_selected", {"role": user_type})

    if user_type == "student":
        await manager.switch_to(MainMenu.enter_group)
    elif user_type == "teacher":
        await manager.switch_to(MainMenu.enter_teacher)


async def on_group_entered(message: Message, message_input: MessageInput, manager: DialogManager) -> None:
    # Нормализуем ввод с помощью text_utils
    raw = message.text or ""
    group_name = normalize_group_name(raw)

    # Получаем локализацию
    _ = manager.middleware_data.get("_")

    if not group_name:
        await message.answer(_("incorrect_group"))
        return
    timetable_manager = cast(TimetableManager, manager.middleware_data.get("manager"))
    all_groups = [g for g in timetable_manager._schedules.keys() if not g.startswith("__")]

    # Проверяем прямое совпадение
    if group_name not in all_groups:
        # Если прямого совпадения нет, ищем похожие
        suggestions = process.extract(group_name, all_groups, limit=3)
        good_suggestions = [s[0] for s in suggestions if s[1] > 75]

        if good_suggestions:
            manager.dialog_data["group_suggestions"] = good_suggestions
            await manager.switch_to(MainMenu.enter_group)
        else:
            # Если нет даже похожих
            await message.answer(_("group_not_found", group=html.escape(group_name)))
        return  # В любом случае, если не было точного совпадения, выходим

    # Этот код выполнится только если было точное совпадение
    assert message.from_user is not None
    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    await user_data_manager.register_user(user_id=message.from_user.id, username=message.from_user.username)
    await user_data_manager.set_user_group(user_id=message.from_user.id, group=group_name)
    await user_data_manager.set_user_type(user_id=message.from_user.id, user_type="student")
    track_event(
        manager.middleware_data,
        message.from_user.id,
        "domain",
        "onboarding",
        "group_selected",
        {"role": "student", "via": "input"},
    )

    manager.dialog_data[DialogDataKeys.GROUP] = group_name
    manager.dialog_data.pop("group_suggestions", None)
    await manager.switch_to(MainMenu.offer_tutorial)


async def on_teacher_entered(message: Message, message_input: MessageInput, manager: DialogManager) -> None:
    """Обрабатывает ввод ФИО преподавателя."""
    _ = manager.middleware_data.get("_", lambda k, **kw: k)

    teacher_name = (message.text or "").strip()
    # TODO: Add teacher name normalization if needed

    if not teacher_name or len(teacher_name) < 3:
        await message.answer(_("incorrect_teacher"))
        return

    timetable_manager = cast(TimetableManager, manager.middleware_data.get("manager"))

    # Резолвим каноническое имя через TimetableManager
    canonical = timetable_manager.resolve_canonical_teacher(teacher_name)
    if not canonical:
        # Предложим несколько ближайших вариантов
        suggestions = timetable_manager.find_teachers_fuzzy(teacher_name, limit=5, score_cutoff=55)
        if suggestions:
            manager.dialog_data["teacher_suggestions"] = suggestions[:3]
            await manager.switch_to(MainMenu.enter_teacher)
            return
        else:
            await message.answer(_("teacher_not_found", name=html.escape(teacher_name)))
            return

    teacher_name = canonical

    # Регистрируем преподавателя
    assert message.from_user is not None
    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    await user_data_manager.register_user(user_id=message.from_user.id, username=message.from_user.username)
    await user_data_manager.set_user_group(user_id=message.from_user.id, group=teacher_name)
    await user_data_manager.set_user_type(user_id=message.from_user.id, user_type="teacher")
    track_event(
        manager.middleware_data,
        message.from_user.id,
        "domain",
        "onboarding",
        "group_selected",
        {"role": "teacher", "via": "input"},
    )

    manager.dialog_data[DialogDataKeys.GROUP] = teacher_name
    manager.dialog_data.pop("teacher_suggestions", None)
    await manager.switch_to(MainMenu.offer_tutorial)


async def on_group_suggestion_selected(callback: CallbackQuery, widget: object, manager: DialogManager, item_id: str) -> None:
    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    await user_data_manager.register_user(user_id=callback.from_user.id, username=callback.from_user.username)
    await user_data_manager.set_user_group(user_id=callback.from_user.id, group=item_id)
    await user_data_manager.set_user_type(user_id=callback.from_user.id, user_type="student")
    track_event(
        manager.middleware_data,
        callback.from_user.id,
        "domain",
        "onboarding",
        "group_selected",
        {"role": "student", "via": "suggestion"},
    )
    manager.dialog_data[DialogDataKeys.GROUP] = item_id
    manager.dialog_data.pop("group_suggestions", None)
    await manager.switch_to(MainMenu.offer_tutorial)


async def on_teacher_suggestion_selected(
    callback: CallbackQuery, widget: object, manager: DialogManager, item_id: str
) -> None:
    suggestions = manager.dialog_data.get("teacher_suggestions", [])
    resolved = suggestions[int(item_id)] if item_id.isdigit() and int(item_id) < len(suggestions) else item_id
    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    await user_data_manager.register_user(user_id=callback.from_user.id, username=callback.from_user.username)
    await user_data_manager.set_user_group(user_id=callback.from_user.id, group=resolved)
    await user_data_manager.set_user_type(user_id=callback.from_user.id, user_type="teacher")
    track_event(
        manager.middleware_data,
        callback.from_user.id,
        "domain",
        "onboarding",
        "group_selected",
        {"role": "teacher", "via": "suggestion"},
    )
    manager.dialog_data[DialogDataKeys.GROUP] = resolved
    manager.dialog_data.pop("teacher_suggestions", None)
    await manager.switch_to(MainMenu.offer_tutorial)


async def on_skip_tutorial_clicked(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    group_name = manager.dialog_data.get(DialogDataKeys.GROUP)
    await manager.start(
        Schedule.view,
        data={DialogDataKeys.GROUP: group_name},
        mode=StartMode.RESET_STACK,
    )


async def on_show_tutorial_clicked(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await manager.start(About.page_1, mode=StartMode.RESET_STACK)


async def on_confirm_invited_group(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Подтверждает группу из deep-link ?start=grp_... в 1 клик и открывает расписание."""
    start_data = manager.start_data if isinstance(manager.start_data, dict) else {}
    invited_group = str(start_data.get("invited_group") or manager.dialog_data.get("invited_group") or "").strip()
    if not invited_group:
        await manager.switch_to(MainMenu.choose_user_type)
        return

    user_data_manager = cast(UserDataManager, manager.middleware_data.get("user_data_manager"))
    await user_data_manager.register_user(
        user_id=callback.from_user.id,
        username=callback.from_user.username,
        acq_source=f"grp:{invited_group}",
    )
    await user_data_manager.set_user_group(user_id=callback.from_user.id, group=invited_group)
    await user_data_manager.set_user_type(user_id=callback.from_user.id, user_type="student")
    track_event(
        manager.middleware_data,
        callback.from_user.id,
        "domain",
        "onboarding",
        "group_selected",
        {"role": "student", "via": "deep_link", "group": invited_group},
    )
    await manager.start(
        Schedule.view,
        data={DialogDataKeys.GROUP: invited_group},
        mode=StartMode.RESET_STACK,
    )


async def on_choose_other_group(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Отказ от предложенной группы из deep-link — переход к обычному выбору роли."""
    await manager.switch_to(MainMenu.choose_user_type)


dialog = Dialog(
    # Окно выбора языка (теперь первое в onboarding)
    Window(
        StaticMedia(path=WELCOME_IMAGE_PATH),
        Format("{lang_select_title}"),
        Column(
            Button(
                Format("🇷🇺 Русский {ru_checked}"),
                id="lang_ru",
                on_click=on_lang_selected,
            ),
            Button(
                Format("🇬🇧 English {en_checked}"),
                id="lang_en",
                on_click=on_lang_selected,
            ),
            Button(
                Format("🇨🇳 中文 {zh_checked}"),
                id="lang_zh",
                on_click=on_lang_selected,
            ),
        ),
        state=MainMenu.select_language,
        getter=get_main_menu_data,
        parse_mode="HTML",
    ),
    # Окно выбора типа пользователя - улучшенный UI
    Window(
        StaticMedia(path=WELCOME_IMAGE_PATH),
        Format("{welcome_title}"),
        Column(
            Button(
                Format("{role_student}"),
                id="user_type_student",
                on_click=on_user_type_selected,
            ),
            Button(
                Format("{role_teacher}"),
                id="user_type_teacher",
                on_click=on_user_type_selected,
            ),
        ),
        Button(
            Format("{btn_change_lang}"),
            id="back_to_lang",
            on_click=lambda c, b, m: m.switch_to(MainMenu.select_language),
        ),
        state=MainMenu.choose_user_type,
        getter=get_main_menu_data,
        parse_mode="HTML",
    ),
    # Окно ввода группы для студентов - улучшенный UI
    Window(
        StaticMedia(path=WELCOME_IMAGE_PATH),
        Format("{reg_student_title}"),
        Format("{pick_suggestion}", when=lambda data, w, m: bool(data.get("group_suggestions"))),
        Select(
            Format("{item}"),
            id="group_suggest",
            item_id_getter=lambda item: item,
            items="group_suggestions",
            on_click=on_group_suggestion_selected,
            when=lambda data, w, m: bool(data.get("group_suggestions")),
        ),
        MessageInput(on_group_entered),
        Button(
            Format("{back_to_role}"),
            id="back_to_role",
            on_click=lambda c, b, m: m.switch_to(MainMenu.choose_user_type),
        ),
        state=MainMenu.enter_group,
        getter=get_main_menu_data,
        parse_mode="HTML",
    ),
    # Окно ввода ФИО для преподавателей - улучшенный UI
    Window(
        StaticMedia(path=WELCOME_IMAGE_PATH),
        Format("{reg_teacher_title}"),
        Format("{pick_suggestion}", when=lambda data, w, m: bool(data.get("teacher_suggestions"))),
        Select(
            Format("{item[1]}"),
            id="teacher_suggest",
            item_id_getter=lambda item: item[0],
            items="teacher_suggestion_items",
            on_click=on_teacher_suggestion_selected,
            when=lambda data, w, m: bool(data.get("teacher_suggestions")),
        ),
        MessageInput(on_teacher_entered),
        Button(
            Format("{back_to_role}"),
            id="back_to_role_teacher",
            on_click=lambda c, b, m: m.switch_to(MainMenu.choose_user_type),
        ),
        state=MainMenu.enter_teacher,
        getter=get_main_menu_data,
        parse_mode="HTML",
    ),
    Window(
        StaticMedia(path=WELCOME_IMAGE_PATH),
        Format("{invited_group_title}"),
        Format("{social_proof_line}", when="has_social_proof"),
        Format("{onboarding_reminders_hint}"),
        Column(
            Button(
                Format("{btn_confirm_invited_group}"),
                id="confirm_invited_group",
                on_click=on_confirm_invited_group,
            ),
            Button(
                Format("{btn_choose_other_group}"),
                id="choose_other_group",
                on_click=on_choose_other_group,
            ),
        ),
        state=MainMenu.confirm_invited_group,
        getter=get_main_menu_data,
        parse_mode="HTML",
    ),
    Window(
        Format("{reg_complete}"),
        Format("{social_proof_line}", when="has_social_proof"),
        Format("{smart_search_hint}"),
        Format("{onboarding_reminders_hint}"),
        Row(
            Button(
                Format("{show_tutorial}"),
                id=WidgetIds.SHOW_TUTORIAL,
                on_click=on_show_tutorial_clicked,
            ),
            Button(
                Format("{start_using}"),
                id=WidgetIds.SKIP_TUTORIAL,
                on_click=on_skip_tutorial_clicked,
            ),
        ),
        state=MainMenu.offer_tutorial,
        getter=get_main_menu_data,
        parse_mode="HTML",
    ),
)
