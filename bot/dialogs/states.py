from aiogram.fsm.state import State, StatesGroup


class MainMenu(StatesGroup):
    select_language = State()  # Выбор языка при первом запуске
    choose_user_type = State()  # Выбор роли: студент или преподаватель
    enter_group = State()  # Ввод группы для студентов
    enter_teacher = State()  # Ввод ФИО преподавателя
    confirm_invited_group = State()  # 1-клик подтверждение группы из deep-link ?start=grp_...
    offer_tutorial = State()


class Schedule(StatesGroup):
    view = State()
    more = State()
    full_week_view = State()
    week_image_view = State()
    full_quality_gate = State()
    customize = State()
    customize_hide = State()
    customize_note_subject = State()
    customize_note_input = State()
    customize_add_input = State()
    referral_hub = State()
    exam_checklist = State()


class SettingsMenu(StatesGroup):
    main = State()
    reminders_time = State()
    morning_time = State()
    evening_time = State()
    choose_theme = State()
    theme_subscription_gate = State()
    select_lang = State()


class FindMenu(StatesGroup):
    choice = State()
    enter_group = State()
    enter_teacher = State()
    enter_classroom = State()
    select_item = State()
    view_result = State()
    history = State()


class About(StatesGroup):
    page_1 = State()
    page_2 = State()
    page_3 = State()
    page_4 = State()
    page_5 = State()


class Feedback(StatesGroup):
    enter_feedback = State()


class Admin(StatesGroup):
    menu = State()
    sections = State()
    stats = State()
    analytics = State()
    growth_dashboard = State()
    broadcast = State()
    broadcast_menu = State()
    exam_broadcast_menu = State()
    exam_broadcast_confirm = State()
    small_groups_broadcast_menu = State()
    small_groups_broadcast_confirm = State()
    wrapped_broadcast_menu = State()
    wrapped_broadcast_confirm = State()
    diagnostics_menu = State()
    cache_menu = State()
    enter_user_id = State()
    user_manage = State()
    change_group_confirm = State()
    segment_menu = State()
    template_input = State()
    preview = State()
    confirm_send = State()
    semester_settings = State()
    edit_fall_semester = State()
    edit_spring_semester = State()
    # New: send message to user
    send_message_text = State()
    backup_menu = State()
    backup_create_confirm = State()
    backup_upload_wait = State()
    backup_upload_confirm = State()

    # Админская коррекция расписания
    schedule_override = State()

    # Фильтр обязательной подписки на каналы
    sub_filter_menu = State()
    sub_filter_add_channel = State()
