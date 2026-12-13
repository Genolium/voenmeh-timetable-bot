from __future__ import annotations

from datetime import datetime

from sqlalchemy import TIMESTAMP, BigInteger, Boolean, Date, Index, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.sql import func


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str] = mapped_column(String, nullable=True)
    group: Mapped[str] = mapped_column(String, nullable=True)  # Для студентов - группа, для преподов - ФИО
    user_type: Mapped[str] = mapped_column(String, nullable=False, default="student")  # 'student' или 'teacher'
    language: Mapped[str] = mapped_column(String(5), nullable=False, default="ru", server_default="ru")  # ru/en/zh

    registration_date: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    last_active_date: Mapped[datetime] = mapped_column(TIMESTAMP, onupdate=func.now(), server_default=func.now())

    evening_notify: Mapped[bool] = mapped_column(Boolean, server_default="t", default=True)
    morning_summary: Mapped[bool] = mapped_column(Boolean, server_default="t", default=True)
    lesson_reminders: Mapped[bool] = mapped_column(Boolean, server_default="t", default=True)
    schedule_diff_notify: Mapped[bool] = mapped_column(Boolean, server_default="t", default=True)

    reminder_time_minutes: Mapped[int] = mapped_column(Integer, default=20, server_default="20", nullable=False)
    morning_time: Mapped[str] = mapped_column(String(5), default="08:00", server_default="08:00", nullable=False)
    evening_time: Mapped[str] = mapped_column(String(5), default="20:00", server_default="20:00", nullable=False)

    # Пользовательская тема оформления (standard, light, dark, classic, coffee)
    theme: Mapped[str] = mapped_column(String, default="standard", server_default="standard", nullable=False)

    # Статус блокировки бота пользователем (отток / Churn)
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="f", nullable=False)
    blocked_date: Mapped[datetime | None] = mapped_column(TIMESTAMP, nullable=True)

    # Источник привлечения (UTM / deep-link payload из /start <source>, first-touch)
    acq_source: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # Рост и реферальная программа («Активити» / «Парник» / чек-лист сессии)
    referred_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    unlocked_all_themes: Mapped[bool] = mapped_column(Boolean, default=False, server_default="f", nullable=False)
    drip_stage: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    passed_exams_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Индексы для оптимизации частых запросов
    __table_args__ = (
        Index("idx_user_group", "group"),  # Для поиска по группам
        Index("idx_user_type", "user_type"),  # Для поиска по типу пользователя
        Index("idx_user_last_active", "last_active_date"),  # Для статистики активности
        Index("idx_user_registration", "registration_date"),  # Для статистики регистраций
        Index("idx_user_blocked", "is_blocked"),  # Для фильтрации заблокированных
        Index(
            "idx_user_notifications",
            "evening_notify",
            "morning_summary",
            "lesson_reminders",
        ),  # Для рассылок
        Index(
            "idx_user_notifications_active",
            "is_blocked",
            "evening_notify",
            "morning_summary",
            "lesson_reminders",
        ),  # Для рассылок активным пользователям
        Index("idx_user_theme", "theme"),  # Для поиска по теме
        Index("idx_user_acq_source", "acq_source"),  # Для аналитики источников привлечения
        Index("idx_user_referred_by", "referred_by"),  # Для подсчёта рефералов
    )


class SemesterSettings(Base):
    __tablename__ = "semester_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fall_semester_start: Mapped[datetime] = mapped_column(Date, nullable=False)  # Дата начала осеннего семестра
    spring_semester_start: Mapped[datetime] = mapped_column(Date, nullable=False)  # Дата начала весеннего семестра
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    updated_by: Mapped[int] = mapped_column(BigInteger, nullable=False)  # Telegram ID администратора


class Feedback(Base):
    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)  # ID пользователя, отправившего фидбек
    username: Mapped[str] = mapped_column(String(255), nullable=True)  # Username пользователя
    user_full_name: Mapped[str] = mapped_column(String(255), nullable=True)  # Полное имя пользователя
    message_text: Mapped[str | None] = mapped_column(Text, nullable=True)  # Текст сообщения
    message_type: Mapped[str] = mapped_column(String(50), nullable=False, default="text")  # text, photo, video, document, etc.
    file_id: Mapped[str | None] = mapped_column(String(512), nullable=True)  # Telegram file_id для медиафайлов
    is_answered: Mapped[bool] = mapped_column(Boolean, default=False, server_default="f", nullable=False)  # Отвечен ли фидбек
    admin_response: Mapped[str | None] = mapped_column(Text, nullable=True)  # Ответ администратора
    admin_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # ID администратора, ответившего
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    answered_at: Mapped[datetime | None] = mapped_column(TIMESTAMP, nullable=True)

    __table_args__ = (
        Index("idx_feedback_user_id", "user_id"),
        Index("idx_feedback_is_answered", "is_answered"),
        Index("idx_feedback_created_at", "created_at"),
    )


class ScheduleChangeLog(Base):
    """Журнал аудита изменений расписания (Audit Trail)."""

    __tablename__ = "schedule_change_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    target_name: Mapped[str] = mapped_column(String(100), nullable=False)  # Группа или ФИО преподавателя
    target_type: Mapped[str] = mapped_column(String(20), default="group", nullable=False)  # 'group' или 'teacher'
    schedule_date: Mapped[datetime] = mapped_column(Date, nullable=False)  # Дата изменённого дня
    change_type: Mapped[str] = mapped_column(
        String(50), nullable=False
    )  # added, removed, time_changed, room_changed, teacher_changed
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    lesson_time: Mapped[str | None] = mapped_column(String(50), nullable=True)
    old_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())

    __table_args__ = (
        Index("idx_schedule_change_target", "target_name", "target_type"),
        Index("idx_schedule_change_date", "schedule_date"),
        Index("idx_schedule_change_created", "created_at"),
    )


class FailedMessage(Base):
    """Таблица Dead-Letter Queue (DLQ) для аудита неотправленных сообщений."""

    __tablename__ = "failed_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_type: Mapped[str] = mapped_column(String(50), default="text", nullable=False)  # text, photo, reminder, etc.
    payload: Mapped[str] = mapped_column(Text, nullable=False)  # Текст сообщения или JSON
    error_message: Mapped[str] = mapped_column(Text, nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="failed", nullable=False)  # failed, resolved, discarded
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, onupdate=func.now(), server_default=func.now())

    __table_args__ = (
        Index("idx_failed_msg_user", "user_id"),
        Index("idx_failed_msg_status", "status"),
        Index("idx_failed_msg_created", "created_at"),
        Index("idx_failed_msg_status_created", "status", "created_at"),
    )


class SubscriptionFilterSetting(Base):
    """Глобальные настройки фильтра обязательной подписки на каналы."""

    __tablename__ = "subscription_filter_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="f", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, onupdate=func.now(), server_default=func.now())


class RequiredChannel(Base):
    """Канал для обязательной подписки пользователей."""

    __tablename__ = "required_channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel_id: Mapped[str] = mapped_column(
        String(100), unique=True, nullable=False
    )  # Например, '-100123456789' или '@channel'
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    invite_link: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())

    __table_args__ = (Index("idx_required_channels_channel_id", "channel_id"),)


class UserLessonRule(Base):
    """Персональные правила редактирования расписания пользователем (скрытие, заметки, свои пары)."""

    __tablename__ = "user_lesson_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    rule_type: Mapped[str] = mapped_column(String(20), nullable=False)  # hide_subject, note, custom_lesson
    target_group: Mapped[str] = mapped_column(String(100), nullable=False)
    week_key: Mapped[str | None] = mapped_column(String(10), nullable=True)  # odd, even, None
    day_name: Mapped[str | None] = mapped_column(String(32), nullable=True)
    start_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())

    __table_args__ = (
        Index("idx_user_lesson_rules_user", "user_id", "target_group"),
        Index("idx_user_lesson_rules_type", "user_id", "rule_type"),
    )


class GroupChat(Base):
    """Настройки групповых чатов Telegram (только автоматические и админские рассылки)."""

    __tablename__ = "group_chats"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    target_group: Mapped[str | None] = mapped_column(String(100), nullable=True)
    language: Mapped[str] = mapped_column(String(5), nullable=False, default="ru", server_default="ru")

    morning_summary: Mapped[bool] = mapped_column(Boolean, default=True, server_default="t", nullable=False)
    evening_notify: Mapped[bool] = mapped_column(Boolean, default=True, server_default="t", nullable=False)
    lesson_reminders: Mapped[bool] = mapped_column(Boolean, default=False, server_default="f", nullable=False)
    schedule_diff_notify: Mapped[bool] = mapped_column(Boolean, default=True, server_default="t", nullable=False)

    morning_time: Mapped[str] = mapped_column(String(5), default="08:00", server_default="08:00", nullable=False)
    evening_time: Mapped[str] = mapped_column(String(5), default="20:00", server_default="20:00", nullable=False)
    reminder_time_minutes: Mapped[int] = mapped_column(Integer, default=20, server_default="20", nullable=False)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="t", nullable=False)
    added_by_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, onupdate=func.now(), server_default=func.now())

    __table_args__ = (
        Index("idx_group_chats_active", "is_active", "target_group"),
        Index("idx_group_chats_notify", "is_active", "morning_summary", "evening_notify", "lesson_reminders"),
    )


class UserEvent(Base):
    """Событийная аналитика действий пользователей (продуктовые метрики, воронки, фичи)."""

    __tablename__ = "user_events"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)  # command, button, text, inline, domain, error
    feature: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    meta_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("idx_user_events_created_at", "created_at"),
        Index("idx_user_events_user_created", "user_id", "created_at"),
        Index("idx_user_events_feature_created", "feature", "created_at"),
        Index("idx_user_events_type_action_created", "event_type", "action", "created_at"),
    )
