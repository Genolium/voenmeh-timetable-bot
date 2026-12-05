from datetime import timedelta
from pathlib import Path

import pytz  # type: ignore[import-untyped]
from pydantic_settings import BaseSettings

# Определяем базовую директорию проекта
BASE_DIR = Path(__file__).resolve().parent.parent

# --- Константы приложения ---
API_URL = "https://voenmeh.ru/wp-content/themes/Avada-Child-Theme-Voenmeh/_voenmeh_grafics/TimetableGroup50.xml"
VOENMEH_SU_API_URL = "https://voenmeh.su"
FALLBACK_API_URL = VOENMEH_SU_API_URL
MAP_URL = "https://voenmeh.ru/openmap/"
CACHE_LIFETIME = timedelta(hours=12)  # Время жизни кэша в Redis
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
)
DAY_MAP = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", None]
MOSCOW_TZ = pytz.timezone("Europe/Moscow")

# --- Настройки базы данных и Redis ---
# Имена ключей в Redis
REDIS_SCHEDULE_CACHE_KEY = "timetable:schedule_cache"
REDIS_SCHEDULE_HASH_KEY = "timetable:schedule_hash"
REDIS_LAST_UPDATE_KEY = "timetable:last_successful_update"


# --- Пути к медиа- и скриншот-файлам ---
class Settings(BaseSettings):
    BOT_TOKEN: str
    REDIS_URL: str
    DATABASE_URL: str
    # RabbitMQ configuration for Dramatiq [[memory:6606082]]
    DRAMATIQ_BROKER_URL: str | None = None
    RABBITMQ_USER: str | None = None
    RABBITMQ_PASSWORD: str | None = None
    MEDIA_PATH: str = "bot/media"
    SCREENSHOTS_PATH: str = "bot/screenshots"
    # Optional environment variables
    OPENWEATHERMAP_API_KEY: str | None = None
    ADMIN_ID: str | None = None
    FEEDBACK_CHAT_ID: str | None = None
    SUBSCRIPTION_CHANNEL: str | None = None
    CHECK_INTERVAL_MINUTES: int = 30
    # Worker optimization settings for 4 cores / 8GB RAM
    DRAMATIQ_PROCESSES: int = 2
    DRAMATIQ_THREADS: int = 4
    IMAGE_GENERATION_SEMAPHORE: int = 4
    IMAGE_SERVICE_SEMAPHORE: int = 2
    IMAGE_CACHE_MAX_MB: int = 750  # Increased for 8GB RAM
    OTEL_SERVICE_NAME: str = "voenmeh-timetable-bot"
    OTEL_ENVIRONMENT: str | None = None
    OTEL_EXPORTER_OTLP_ENDPOINT: str | None = None
    OTEL_EXPORTER_OTLP_HEADERS: str | None = None
    OTEL_ENABLED: bool = True
    CUSTOM_EMOJIS_ENABLED: bool = True
    model_config = {"env_file": ".env", "extra": "ignore"}


# Обязательные поля (BOT_TOKEN, REDIS_URL, DATABASE_URL) приходят из окружения/.env,
# поэтому mypy не может проверить их наличие при вызове.
settings = Settings()  # type: ignore[call-arg]

# Интервал проверки изменений в расписании на сайте (в минутах)
CHECK_INTERVAL_MINUTES = settings.CHECK_INTERVAL_MINUTES

MEDIA_PATH = Path(settings.MEDIA_PATH)
SCREENSHOTS_PATH = Path(settings.SCREENSHOTS_PATH)

# Основные медиа
WELCOME_IMAGE_PATH = MEDIA_PATH / "welcome.png"
NO_LESSONS_IMAGE_PATH = MEDIA_PATH / "no_lessons.png"
THEMES_SHOWCASE_IMAGE_PATH = MEDIA_PATH / "themes_showcase.jpg"


def get_theme_showcase_path(category_id: str | None) -> Path:
    """Возвращает путь к витрине конкретной категории тем с fallback на общую витрину."""
    from core.themes import normalize_theme_category

    normalized = normalize_theme_category(category_id)
    candidate = MEDIA_PATH / f"themes_showcase_{normalized}.jpg"
    return candidate if candidate.exists() else THEMES_SHOWCASE_IMAGE_PATH


# Медиа для диалога поиска
SEARCH_IMAGE_PATH = MEDIA_PATH / "search_main.png"
TEACHER_IMAGE_PATH = MEDIA_PATH / "search_teacher.png"
CLASSROOM_IMAGE_PATH = MEDIA_PATH / "search_classroom.png"

# Скриншоты для туториала (About)
ABOUT_WELCOME_IMG = SCREENSHOTS_PATH / "about_welcome.png"
ABOUT_MAIN_SCREEN_IMG = SCREENSHOTS_PATH / "about_main_screen.png"
ABOUT_SEARCH_IMG = SCREENSHOTS_PATH / "about_search.png"
ABOUT_NOTIFICATIONS_IMG = SCREENSHOTS_PATH / "about_notifications.png"
ABOUT_INLINE_IMG = SCREENSHOTS_PATH / "about_inline.png"

# --- Настройки API ---
OPENWEATHERMAP_API_KEY = settings.OPENWEATHERMAP_API_KEY
OPENWEATHERMAP_CITY_ID = "498817"
OPENWEATHERMAP_UNITS = "metric"

# --- Настройки администратора и обратной связи ---
admin_ids_str = settings.ADMIN_ID
ADMIN_IDS = []
if admin_ids_str:
    try:
        ADMIN_IDS = [int(admin_id.strip()) for admin_id in admin_ids_str.split(",") if admin_id.strip()]
    except ValueError:
        print("ОШИБКА: Неверный формат ADMIN_IDS. ID должны быть числами, разделенными запятой.")

FEEDBACK_CHAT_ID = settings.FEEDBACK_CHAT_ID

# --- Подписка для полного качества изображения ---
# Может быть ID канала (например, -1001234567890) или @username
SUBSCRIPTION_CHANNEL = settings.SUBSCRIPTION_CHANNEL
DEFAULT_NEWS_CHANNEL = "voenmeh404"
GOST_REPORT_BOT_MENU_URL = "https://t.me/auditorium_404_bot?start=tt_menu"
GOST_REPORT_BOT_LAB_URL = "https://t.me/auditorium_404_bot?start=tt_lab"


def news_channel_url() -> str:
    """Public URL of the campus news channel for Telegram URL buttons."""
    channel = SUBSCRIPTION_CHANNEL or DEFAULT_NEWS_CHANNEL
    if channel.startswith("http://") or channel.startswith("https://"):
        return channel
    if channel.startswith("@"):
        return f"https://t.me/{channel[1:]}"
    if channel.startswith("-"):
        return f"https://t.me/{DEFAULT_NEWS_CHANNEL}"
    return f"https://t.me/{channel}"


# --- Redis клиент ---
def get_redis_client():
    """Возвращает Redis клиент для использования в других модулях."""
    from redis.asyncio import Redis

    return Redis.from_url(settings.REDIS_URL)
