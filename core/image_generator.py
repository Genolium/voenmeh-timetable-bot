import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape

from core.i18n import i18n
from core.transliteration import transliterate

"""Утилиты генерации изображений расписания через Playwright.

Реализован надёжный пул persistent-браузеров на уровне event loop:
- Для каждого event loop создаётся 1 постоянный Chromium (при первом вызове).
- На каждую задачу создаётся новый Page и закрывается по завершении.
- Встроены health-check, авто‑рецикл по счётчику задач/времени и фолбэк на
  безопасный перезапуск при краше. Это даёт экономию на старте браузера и
  избегает утечек при длительной работе воркера.
"""

# Экспортируемая ссылка на async_playwright (для тестов она мокается)
_async_playwright: Any
try:
    from playwright.async_api import async_playwright as _async_playwright
except Exception:
    _async_playwright = None
async_playwright: Any = _async_playwright


def print_progress_bar(
    current: int,
    total: int,
    prefix: str = "Прогресс",
    suffix: str = "",
    length: int = 30,
) -> None:
    """
    Выводит прогресс-бар в консоль для генерации изображений.

    Args:
        current: Текущий прогресс
        total: Общее количество
        prefix: Префикс сообщения
        suffix: Суффикс сообщения
        length: Длина прогресс-бара
    """
    if total <= 0:
        return
    filled_length = int(length * current // total)
    bar = "█" * filled_length + "-" * (length - filled_length)
    percent = f"{100 * current // total}%"
    print(f"\r{prefix} |{bar}| {percent} {suffix}", end="", flush=True)
    if current == total:
        print()  # Новая строка в конце


_bg_images_cache: dict[str, str] = {}


def _background_path(key: str) -> Path | None:
    """Возвращает первый существующий фон: сначала JPEG, затем PNG.

    JPEG используется для фотографий и градиентов, PNG — для line-art,
    который в JPEG получается больше (см. scripts/optimize_backgrounds.py).
    """
    assets = Path(__file__).resolve().parent.parent / "assets"
    for name in (f"{key}_background.jpg", f"{key}_background.png", f"{key}.jpg", f"{key}.png"):
        candidate = assets / name
        if candidate.exists():
            return candidate
    return None


_template_cache: Any = None
_template_mtime: float | None = None


def _load_schedule_template() -> Any:
    """Загружает и кэширует HTML-шаблон расписания по mtime."""
    global _template_cache, _template_mtime
    project_root = Path(__file__).resolve().parent.parent
    templates_dir = project_root / "templates"
    template_path = templates_dir / "schedule_template.html"
    try:
        current_mtime: float | None = template_path.stat().st_mtime
    except Exception:
        current_mtime = None

    if _template_cache is None or (
        _template_mtime is not None and current_mtime is not None and current_mtime != _template_mtime
    ):
        env = Environment(
            loader=FileSystemLoader(str(templates_dir)),
            autoescape=select_autoescape(),
        )
        _template_cache = env.get_template("schedule_template.html")
        _template_mtime = current_mtime
    return _template_cache


def _get_bg_image_data(theme: Optional[str], slug: str) -> str:
    """Возвращает base64 data URI фонового изображения для темы и типа недели."""
    from base64 import b64encode

    from core.themes import get_theme_meta

    meta = get_theme_meta(theme)
    base_key = meta.bg_image_key or meta.id
    if base_key == "standard":
        target_key = "orange" if slug == "odd" else "purple"
    else:
        week_bg_key = f"{base_key}_{slug}"
        target_key = week_bg_key if _background_path(week_bg_key) is not None else base_key

    if target_key in _bg_images_cache:
        return _bg_images_cache[target_key]

    path = _background_path(target_key)
    if path is None:
        _bg_images_cache[target_key] = ""
        return ""

    try:
        mime = "image/jpeg" if path.suffix == ".jpg" else "image/png"
        encoded = f"data:{mime};base64,{b64encode(path.read_bytes()).decode()}"
    except Exception:
        return ""
    _bg_images_cache[target_key] = encoded
    return encoded


def _resolve_fonts(lang: str) -> tuple[str, str]:
    if lang == "zh":
        return (
            "'Noto Sans CJK SC', 'Source Han Sans SC', 'Microsoft YaHei', sans-serif",
            "'Noto Sans CJK SC', 'Source Han Sans SC', 'Microsoft YaHei', sans-serif",
        )
    return "'Segoe UI', sans-serif", "'Saira', sans-serif"


# Параметры пула (настраиваются через ENV)
_POOL_MAX_PAGES = int(os.getenv("IMAGE_BROWSER_MAX_PAGES", "60"))  # Перезапуск после N страниц
_POOL_MAX_AGE_SEC = int(os.getenv("IMAGE_BROWSER_MAX_AGE_SEC", "900"))  # …или после T секунд
_POOL_HEADLESS_ARGS = [
    "--headless=new",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-web-security",
    "--disable-features=VizDisplayCompositor",
    "--no-zygote",
    "--disable-extensions",
    "--disable-background-networking",
]

# Глобальный семафор для ограничения страниц на ОДИН процесс/браузер
# (чтобы не убить память если слишком много тасков)
_MAX_CONCURRENT_PAGES = int(os.getenv("IMAGE_BROWSER_CONCURRENT_PAGES", "4"))
_init_thread_lock = threading.Lock()


def resolve_week_slug(week_type: str | None, week_key: str | None = None) -> str:
    """Return "odd" or "even" for image rendering.

    Explicit ``week_key`` wins; otherwise fall back to the historical Russian
    text heuristic for backward compatibility.
    """
    if week_key in {"odd", "even"}:
        return week_key
    return "odd" if "Неч" in (week_type or "") else "even"


def _time_to_minutes(t: str) -> int:
    """Конвертирует время в минуты для сортировки."""
    try:
        parts = t.strip().split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except Exception:
        return 24 * 60 + 59


def _prepare_days(schedule_data: dict, lang: str = "ru") -> List[dict]:
    # Ключи в schedule_data приходят на русском от парсера
    order_ru = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]

    # Маппинг для получения локализованного названия
    day_key_map = {
        "Понедельник": "day_0",
        "Вторник": "day_1",
        "Среда": "day_2",
        "Четверг": "day_3",
        "Пятница": "day_4",
        "Суббота": "day_5",
        "Воскресенье": "day_6",
    }

    upper = {k.upper(): v for k, v in schedule_data.items()}
    prepared: List[dict] = []

    for ru_name in order_ru:
        lessons = upper.get(ru_name.upper())
        if lessons is None and ru_name == "Воскресенье":
            continue  # Обычно воскресенье не показываем, если нет пар

        localized_name = i18n.get(day_key_map[ru_name], lang)

        # Определяем первую пару по минимальному времени (в минутах)
        first = ""
        if lessons:
            try:
                lessons = sorted(
                    lessons,
                    key=lambda lesson: _time_to_minutes(lesson.get("start_time_raw", "23:59")),
                )
                first = lessons[0].get("start_time_raw", "")
            except Exception:
                first = ""
        else:
            lessons = []  # Гарантируем список

        items = []
        for lesson in lessons:
            subject = lesson.get("subject", "")
            lesson_type = lesson.get("type", "")
            # Build title with optional type
            if lesson_type:
                title_raw = f"{subject} ({lesson_type})"
            else:
                title_raw = subject
            # Transliterate title for non-Russian languages
            title = transliterate(title_raw, lang)

            room_raw = (lesson.get("room", "") or "").strip("; ")
            room_lower = room_raw.lower()
            if not room_raw or ("кабинет" in room_lower and "не указан" in room_lower):
                # Room not specified - leave empty (don't show anything)
                room_fmt = ""
            else:
                room_fmt = transliterate(room_raw, lang) or ""
            teacher_raw = (lesson.get("teachers", "") or "").strip()
            teacher_fmt = transliterate(teacher_raw, lang) if teacher_raw else ""
            items.append({"title": title, "room": room_fmt, "teacher": teacher_fmt, "time": lesson.get("time", "")})

        prepared.append({"name": localized_name, "title": localized_name, "firstStart": first, "lessons": items})
    return prepared


async def _render_html_to_png(
    html: str,
    label: str,
    output_path: str,
    viewport_size: Optional[Dict[str, int]] = None,
) -> bool:
    """Рендерит готовый HTML в PNG через persistent Playwright-пул текущего event loop."""
    try:
        if async_playwright is None:
            logging.error("Playwright не инициализирован")
            return False
        # --- ШАГ 2: Получаем/держим persistent-браузер для текущего event loop ---
        print_progress_bar(2, 5, f"Генерация {label}", "Запуск браузера")

        # Состояние пула привязано к текущему event loop
        loop = asyncio.get_running_loop()

        @dataclass
        class _PoolState:
            lock: asyncio.Lock
            ctx: Any
            browser: Any
            created_at: float
            pages_made: int
            last_check_at: float = 0.0
            active_pages: int = 0

        if not hasattr(loop, "__img_pool_state__"):
            setattr(loop, "__img_pool_state__", None)

        async def _ensure_browser() -> _PoolState:
            page_sem = getattr(loop, "__img_page_semaphore__", None)
            if page_sem is None:
                page_sem = asyncio.Semaphore(_MAX_CONCURRENT_PAGES)
                setattr(loop, "__img_page_semaphore__", page_sem)

            init_lock = getattr(loop, "__img_init_async_lock__", None)
            if init_lock is None:
                with _init_thread_lock:
                    init_lock = getattr(loop, "__img_init_async_lock__", None)
                    if init_lock is None:
                        init_lock = asyncio.Lock()
                        setattr(loop, "__img_init_async_lock__", init_lock)

            state: Optional[_PoolState] = getattr(loop, "__img_pool_state__")

            # 1. Инициализация если пусто (под спец. локом текущего лупа)
            if state is None:
                async with init_lock:
                    # Double check
                    state = getattr(loop, "__img_pool_state__")
                    if state is None:
                        ctx = await async_playwright().start()
                        try:
                            browser = await asyncio.wait_for(ctx.chromium.launch(args=_POOL_HEADLESS_ARGS), timeout=15.0)
                            state = _PoolState(
                                lock=asyncio.Lock(),
                                ctx=ctx,
                                browser=browser,
                                created_at=time.time(),
                                pages_made=0,
                            )
                            setattr(loop, "__img_pool_state__", state)
                        except Exception:
                            await ctx.stop()
                            raise
                return state

            # Если проверка была недавно, скипаем и отдаем браузер как есть
            now = time.time()
            if now - state.last_check_at < 30:  # Проверяем здоровье раз в 30 секунд
                return state

            # Используем лок для обслуживания
            async with state.lock:
                # Еще раз проверяем тайминг под локом (double check)
                now = time.time()
                if now - state.last_check_at < 30:
                    return state

                state.last_check_at = now

                # 1. Health-check: браузер жив? (с малым таймаутом)
                is_healthy = True
                try:
                    # Тестовое создание контекста
                    test_ctx = await asyncio.wait_for(state.browser.new_context(), timeout=5.0)
                    await test_ctx.close()
                except Exception:
                    is_healthy = False
                    logging.warning("Browser health-check failed, scheduling restart")

                # 2. Ротация по возрасту/количеству страниц (только без активных рендеров) или если битый
                needs_restart = not is_healthy or (
                    state.active_pages == 0
                    and ((now - state.created_at) > _POOL_MAX_AGE_SEC or state.pages_made >= _POOL_MAX_PAGES)
                )

                if needs_restart:
                    logging.info(f"Rotating browser pool (reason: healthy={is_healthy}, pages={state.pages_made})")
                    try:
                        await asyncio.wait_for(state.browser.close(), timeout=5.0)
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(state.ctx.stop(), timeout=5.0)
                    except Exception:
                        pass
                    # Пересоздаем
                    new_ctx = await async_playwright().start()
                    try:
                        new_browser = await asyncio.wait_for(new_ctx.chromium.launch(args=_POOL_HEADLESS_ARGS), timeout=15.0)
                        state.ctx = new_ctx
                        state.browser = new_browser
                        state.created_at = time.time()
                        state.last_check_at = time.time()
                        state.pages_made = 0
                        logging.info(f"Browser pool rotated successfully (loop: {id(loop)})")
                    except BaseException:
                        state.last_check_at = 0.0
                        try:
                            await new_ctx.stop()
                        except Exception:
                            pass
                        raise
                return state

        state = await _ensure_browser()
        page_sem = getattr(loop, "__img_page_semaphore__", None)
        if page_sem is None:
            page_sem = asyncio.Semaphore(_MAX_CONCURRENT_PAGES)
            setattr(loop, "__img_page_semaphore__", page_sem)

        # Используем семафор для ограничения количества открытых вкладок
        async with page_sem:
            state.active_pages += 1
            used_browser = state.browser
            # Открываем страницу БЕЗ блокировки всего браузера (state.lock)
            # Добавляем таймаут на создание страницы
            try:
                page = await asyncio.wait_for(used_browser.new_page(), timeout=15.0)
            except Exception as e:
                state.active_pages = max(0, state.active_pages - 1)
                logging.error(f"Failed to create new page: {e}")
                # Если не удалось создать страницу, помечаем браузер как требующий проверки немедленно
                state.last_check_at = 0
                raise
            # Уменьшаем таймауты до 60с (это и так много)
            page.set_default_timeout(60000)
            page.set_default_navigation_timeout(60000)

            attempt = 0
            last_error: Exception | None = None
            max_attempts = 5

            try:
                while attempt < max_attempts:
                    attempt += 1
                    try:
                        # --- УСТАНАВЛИВАЕМ VIEWPORT (ширина не меняется) ---
                        from core.render_config import VIEWPORT_HEIGHT, VIEWPORT_WIDTH

                        default_width = VIEWPORT_WIDTH
                        default_height = VIEWPORT_HEIGHT
                        initial_width = (
                            (viewport_size or {}).get("width", default_width)
                            if isinstance(viewport_size, dict)
                            else default_width
                        )
                        initial_height = (
                            (viewport_size or {}).get("height", default_height)
                            if isinstance(viewport_size, dict)
                            else default_height
                        )

                        await page.set_viewport_size({"width": initial_width, "height": initial_height})

                        print_progress_bar(3, 5, f"Генерация {label}", "Загрузка контента")

                        await page.set_content(html, timeout=30000)
                        await page.wait_for_load_state("domcontentloaded", timeout=15000)

                        # --- ИЗМЕРЯЕМ РЕАЛЬНУЮ ВЫСОТУ КОНТЕНТА ---
                        content_height = await page.evaluate(
                            """
                            () => {
                                const selectors = ['.content-wrapper', '.days-grid', 'body'];
                                for (const selector of selectors) {
                                    const container = document.querySelector(selector);
                                    if (container) {
                                        const rect = container.getBoundingClientRect();
                                        return rect.height;
                                    }
                                }
                                const bodyHeight = Math.max(
                                    document.body.scrollHeight,
                                    document.body.offsetHeight,
                                    document.documentElement.clientHeight,
                                    document.documentElement.scrollHeight,
                                    document.documentElement.offsetHeight
                                );
                                return bodyHeight;
                            }
                            """
                        )

                        if content_height == 0:
                            raise ValueError("Не удалось измерить высоту контента - все селекторы вернули 0")

                        final_height = int(content_height + 100)
                        await page.set_viewport_size({"width": initial_width, "height": final_height})
                        try:
                            await page.wait_for_selector(".content-wrapper", state="attached", timeout=3000)
                        except Exception:
                            pass
                        await asyncio.sleep(0.05)

                        # Небольшая проверка загрузки элементов
                        elements_loaded = await page.evaluate(
                            """
                            () => {
                                const wrapper = document.querySelector('.content-wrapper');
                                const grid = document.querySelector('.days-grid');
                                const lessons = document.querySelectorAll('.lesson-row');
                                return {
                                    wrapper: wrapper ? wrapper.offsetHeight : 0,
                                    grid: grid ? grid.offsetHeight : 0,
                                    lessons: lessons.length
                                };
                            }
                            """
                        )
                        logging.info(f"Elements loaded: {elements_loaded}")

                        print_progress_bar(4, 5, f"Генерация {label}", "Скриншот")
                        await page.screenshot(
                            path=output_path,
                            full_page=False,
                            type="png",
                            timeout=60000,
                        )

                        print_progress_bar(5, 5, f"Генерация {label}", "Готово")
                        async with state.lock:
                            state.pages_made += 1
                        return True

                    except Exception as inner_e:
                        last_error = inner_e
                        logging.warning(f"Попытка {attempt}/{max_attempts} провалилась: {inner_e}")
                        await asyncio.sleep(1)
                        try:
                            await page.close()
                        except Exception:
                            pass
                        # Если целевой краш — перезапустим пул под локом (только если браузер ещё не заменён другим таском)
                        if attempt < max_attempts:
                            try:
                                async with state.lock:
                                    if state.browser is used_browser:
                                        try:
                                            await asyncio.wait_for(state.browser.close(), timeout=5.0)
                                        except Exception:
                                            pass
                                        try:
                                            await asyncio.wait_for(state.ctx.stop(), timeout=5.0)
                                        except Exception:
                                            pass
                                        state.last_check_at = 0.0
                            finally:
                                state = await _ensure_browser()
                                used_browser = state.browser
                                page = await asyncio.wait_for(used_browser.new_page(), timeout=15.0)
                                page.set_default_timeout(60000)
                                page.set_default_navigation_timeout(60000)

                # Сюда попадаем только после неудачи генерации.
                logging.error(f"Генерация для {label} не удалась: {last_error}")
                return False
            finally:
                state.active_pages = max(0, state.active_pages - 1)
                try:
                    await page.close()
                except Exception:
                    pass

    except Exception as e:
        logging.error(f"Ошибка при генерации изображения: {e}")
        return False


async def generate_schedule_image(
    schedule_data: dict,
    week_type: str,
    group: str,
    output_path: str,
    viewport_size: Optional[Dict[str, int]] = None,
    user_theme: Optional[str] = None,
    lang: str = "ru",
    week_key: Optional[str] = None,
) -> bool:
    """Создает широкоформатное изображение расписания недели через headless Chromium."""
    try:
        print_progress_bar(1, 5, f"Генерация {group}", "Подготовка шаблона")
        template = _load_schedule_template()
        week_slug = resolve_week_slug(week_type, week_key)
        current_lang = lang if lang else "ru"
        font_family_body, font_family_header = _resolve_fonts(current_lang)

        from core.themes import get_theme_meta

        safe_theme = get_theme_meta(user_theme).id
        project_root = Path(__file__).resolve().parent.parent
        html = template.render(
            week_type=week_type,
            week_slug=week_slug,
            group=group,
            schedule_days=_prepare_days(schedule_data, lang=current_lang),
            bg_image=_get_bg_image_data(user_theme, week_slug),
            assets_base=(project_root / "assets").as_uri(),
            user_theme=safe_theme,
            lang=current_lang,
            i18n_week_type=i18n.get("week_odd" if week_slug == "odd" else "week_even", current_lang),
            i18n_schedule_title=i18n.get("image_schedule_header", current_lang),
            i18n_credits=i18n.get("image_credits", current_lang),
            i18n_first_lesson=i18n.get("image_first_lesson", current_lang),
            i18n_no_lessons=i18n.get("image_no_lessons", current_lang),
            font_family_body=font_family_body,
            font_family_header=font_family_header,
        )
    except Exception as e:
        logging.error(f"Ошибка при генерации изображения: {e}")
        return False

    return await _render_html_to_png(html, group, output_path, viewport_size=viewport_size)


async def generate_exam_schedule_image(
    group: str,
    group_entry: Dict[str, Any],
    output_path: str,
    *,
    viewport_size: Optional[Dict[str, int]] = None,
    user_theme: Optional[str] = None,
    lang: str = "ru",
) -> bool:
    """Создает персонализированное изображение расписания экзаменов в теме пользователя."""
    try:
        from core.exam_schedule import build_exam_image_context
        from core.themes import get_theme_meta

        template = _load_schedule_template()
        current_lang = lang if lang else "ru"
        safe_theme = get_theme_meta(user_theme).id
        week_slug = "even" if safe_theme == "orbit" else "odd"
        font_family_body, _ = _resolve_fonts(current_lang)
        font_family_header = font_family_body if current_lang == "zh" else "'Segoe UI', sans-serif"
        exam_ctx = build_exam_image_context(group, group_entry, lang=current_lang)
        project_root = Path(__file__).resolve().parent.parent

        html = template.render(
            is_exam_mode=True,
            week_slug=week_slug,
            group=exam_ctx["group"],
            exams=exam_ctx["exams"],
            exam_show_summary=exam_ctx["show_summary"],
            exam_compact_grid=exam_ctx["compact_grid"],
            exam_summary_count_label=exam_ctx["summary_count_label"],
            exam_session_period_label=exam_ctx["session_period_label"],
            exam_header_title=exam_ctx["header_title"],
            exam_session_subtitle=exam_ctx["session_subtitle"],
            exam_eyebrow=exam_ctx["eyebrow"],
            exam_good_luck=exam_ctx["good_luck"],
            bg_image=_get_bg_image_data(safe_theme, week_slug),
            assets_base=(project_root / "assets").as_uri(),
            user_theme=safe_theme,
            lang=current_lang,
            i18n_credits=i18n.get("image_credits", current_lang),
            font_family_body=font_family_body,
            font_family_header=font_family_header,
        )
    except Exception as e:
        logging.error(f"Ошибка при генерации изображения экзаменов: {e}")
        return False

    return await _render_html_to_png(html, f"EXAMS {group}", output_path, viewport_size=viewport_size)


async def generate_wrapped_image(
    stats: Dict[str, Any],
    output_path: str,
    *,
    user_theme: Optional[str] = None,
    lang: str = "ru",
) -> bool:
    """Рендерит вертикальную карточку Voenmeh Wrapped в теме пользователя через Playwright."""
    try:
        from core.themes import get_theme_meta

        project_root = Path(__file__).resolve().parent.parent
        env = Environment(loader=FileSystemLoader(str(project_root / "templates")), autoescape=select_autoescape())
        template = env.get_template("wrapped_template.html")
        current_lang = lang or "ru"
        safe_theme = get_theme_meta(user_theme).id
        week_slug = "even" if safe_theme == "orbit" else "odd"
        font_family_body, font_family_header = _resolve_fonts(current_lang)
        bg_data = "" if get_theme_meta(safe_theme).is_procedural else _get_bg_image_data(safe_theme, week_slug)

        html = template.render(
            stats=stats,
            user_theme=safe_theme,
            lang=current_lang,
            bg_image=bg_data,
            assets_base=(project_root / "assets").as_uri(),
            font_family_body=font_family_body,
            font_family_header=font_family_header,
        )
    except Exception as e:
        logging.error(f"Ошибка при генерации карточки Wrapped: {e}")
        return False

    return await _render_html_to_png(
        html,
        f"WRAPPED {stats.get('group', '')}",
        output_path,
        viewport_size={"width": 1080, "height": 1350},
    )


async def shutdown_image_generator():
    """Закрывает persistent-браузер текущего event loop (если есть)."""
    try:
        loop = asyncio.get_running_loop()
        state = getattr(loop, "__img_pool_state__", None)
        if state is not None:
            try:
                try:
                    await state.browser.close()
                except Exception:
                    pass
                try:
                    await state.ctx.stop()
                except Exception:
                    pass
            finally:
                setattr(loop, "__img_pool_state__", None)
    except Exception:
        pass
