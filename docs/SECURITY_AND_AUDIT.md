# Отчёт по аудиту кода, безопасности и оптимизации

Аудит выполнен в два раунда с полным пофайловым разбором всех **75 Python-модулей** (`main.py`, `migrations/env.py`, `core/`, `bot/`, `scripts/`) и шаблона `templates/schedule_template.html` репозитория `Genolium/voenmeh-timetable-bot` (актуально на `1da76bd` → ветка `fix/deep-security-reliability-audit`).

---

## 1. Сводка автоматизированного анализа

| Инструмент | Базовое состояние | После Раунда 2 | Комментарий |
|---|---|---|---|
| `pip-audit -r requirements.lock` | 0 уязвимостей | **0 уязвимостей** | Зависимости чисты |
| `bandit -r bot core main.py scripts -ll` | 3 High (`B324`) | **0 High, 0 Medium** | Во всех `hashlib.md5` добавлен `usedforsecurity=False` |
| `flake8 bot core main.py scripts` (полный набор) | 33 предупреждения (`17 F401`, `12 E731`, `4 E501`) | **0 предупреждений** | Полная чистота кода без исключений |
| `black --check` / `isort --check-only` | pass | **pass** | Единый стиль кода |
| `scripts/check_mypy_ratchet.py` | 263 / 265 | **0 / 0** | Полная статическая типизация (`mypy_baseline = 0`) |
| `pytest --cov=bot --cov=core --cov-branch` | 100% | **100% (включая 22 новых регрессионных теста)** | Все новые ветки безопасности и надёжности покрыты |

---

## 2. Раунд 2: Глубокий пофайловый аудит (75 модулей) — ИСПРАВЛЕНО

### 2.1. Критические и высокие уязвимости безопасности

1. **[Critical — RCE / Sanitizer Bypass] `core/db/backups.py` (`_sanitize_dump_file`, `_strip_sql_comments_and_strings`, `_run_subprocess`, `maybe_decompress_gzip`)**
   - **Проблема:** Предыдущая проверка `psql` мета-команд проверяла только начало строки (`stripped.startswith("\\")`), что позволяло обойти фильтр инлайновой командой (`SELECT 1; \! id`, `\g`, `\gexec`, `\gset`, `\gdesc`, `\setenv`, `\pset`) или ложным `COPY ... FROM stdin;` внутри блочного SQL-комментария `/* ... */`; весь дамп читался в память целиком (`read_text()`); в сообщения об ошибках subprocess могли попадать URL с паролем; `maybe_decompress_gzip` не выставлял `chmod 0o600`.
   - **Исправление:** Добавлен посимвольный парсер `_strip_sql_comments_and_strings()`, вырезающий `--` и многострочные `/* ... */` комментарии и строковые литералы `'...'` перед проверкой `_DANGEROUS_PSQL_META_RE`; `_sanitize_dump_file` и `_needs_schema_reset` переведены на потоковую построчную обработку и вынесены в `asyncio.to_thread`; добавлено редактирование кредов (`_CREDENTIAL_URL_RE`) в stderr/stdout; гарантирован `chmod 0o600` и очистка временных файлов; `process.kill()` защищён `suppress(ProcessLookupError)` включая обработку `BaseException` (`CancelledError`).

2. **[Critical — ConfigParser Interpolation & Secret Leak] `migrations/env.py`**
   - **Проблема:** Пароли БД с символом `%` в `DATABASE_URL` вызывали краш `ConfigParser` и утечку пароля в traceback; при сборке URL из `POSTGRES_*` не экранировались спецсимволы.
   - **Исправление:** Экранирование `%` → `%%` перед `config.set_main_option("sqlalchemy.url", ...)` и построение fallback-URL через `sqlalchemy.engine.URL.create(...)`.

3. **[Critical — Path Traversal Bypass] `core/image_cache_manager.py`**
   - **Проблема:** `is_cached`, `get_cached_image`, `get_cache_info`, `invalidate_cache` и `diagnose_cache` формировали путь напрямую (`self.cache_dir / f"{cache_key}.png"`) в обход `get_file_path()` и обращались к Redis до валидации ключа; `sanitize_cache_key` пропускал `:` и ведущие `.`.
   - **Исправление:** Все 5 методов теперь валидируют ключ через `self.get_file_path(cache_key)` **до** любых обращений к Redis и файловой системе; `sanitize_cache_key` отклоняет `:` и ведущие точки; `invalidate_cache` также удаляет `_compressed.png`.

4. **[Critical — Auth Fail-Open & User ID Spoofing] `bot/handlers/feedback_reply_handler.py`, `bot/dialogs/admin_menu.py`, `main.py`**
   - **Проблема:** При пустом `ADMIN_IDS` проверки в `feedback_reply_handler.py`, `on_cancel_generation` и `main.py` срабатывали в fail-open; `handle_feedback_reply` искал `ID:\s*(\d+)` по всей строке, позволяя пользователю с поддельным `full_name` (`"Иван ID: 12345"`) перенаправить ответ администратора другому пользователю; `admin_dialog` не имел прямого `outer_middleware` guard.
   - **Исправление:** Все проверки `ADMIN_IDS` переведены в fail-closed (`if not ADMIN_IDS or user.id not in ADMIN_IDS:`); извлечение `user_id` привязано к началу строки `(?m)^\s*ID:\s*(?:<code>)?(\d+)(?:</code>)?\s*$` с проверкой `is_from_other_user`; `AdminDialogGuardMiddleware` подключён как `outer_middleware` непосредственно на `admin_dialog.message` и `admin_dialog.callback_query`.

5. **[High — Gatekeeper Bypass & Invalid Telegram URLs] `bot/middlewares/subscription_filter_middleware.py`, `bot/dialogs/settings_menu.py`, `bot/dialogs/schedule_view.py`**
   - **Проблема:** Неподписанные пользователи обходили обязательную подписку через `inline_query`; при числовых ID каналов (`-100...`) генерировались невалидные кнопки `https://t.me/-100...` или `tg://resolve?domain=-100...`; в `settings_menu.py:on_theme_button_click` условие `SUBSCRIPTION_CHANNEL and ...` обходило БД-каналы `RequiredChannel`.
   - **Исправление:** `_get_user_id_and_chat_id` извлекает `inline_query.from_user.id` и отвечает подсказкой `switch_pm_text`; валидация URL кнопок и fallback на `news_channel_url()`; удалён short-circuit `SUBSCRIPTION_CHANNEL and` в `on_theme_button_click`.

6. **[High — HTML Injection / Broken Formatting / Double-Escaping] `bot/dialogs/admin_menu.py`, `bot/dialogs/schedule_view.py`, `bot/text_formatters.py`, `core/admin_reports.py`, `core/alert_sender.py`, `bot/scheduler.py`**
   - **Исправление:** Экранирование `html.escape` во всех HTML-сообщениях (`get_user_manage_data`, `get_stats_data`, `on_add_channel_input`, `on_clear_cache`, `empty_caption`, `admin_reports.py`, `text_formatters.py`, текстах исключений); усечение сырых полей в `core/alert_sender.py` **до** HTML-экранирования и оборачивания в `<b>`; удаление двойного экранирования в `on_override_input`; `html.unescape` URL inline-кнопки в `_split_inline_url_button` (сохраняет `&` в query-параметрах).

7. **[Medium — Secret Scrubbing] `bot/middlewares/network_retry_middleware.py`, `core/weather_api.py`**
   - **Исправление:** Маскирование токена бота `_BOT_TOKEN_RE` в логах сетевых ретраев; маскирование сырого `self.api_key` в `WeatherAPI._scrub_appid`.

---

### 2.2. Гонки, утечки ресурсов, часовые пояса, кодировки и логические баги

1. **[Critical — Python 3.13 Enum Bug] `bot/handlers/group_chat_router.py`**
   - В Python 3.11+ `str(ChatMemberStatus.ADMINISTRATOR)` возвращает `'ChatMemberStatus.ADMINISTRATOR'`, из-за чего ломались все проверки прав администратора и регистрация групповых чатов (`group_chats_total == 0` в продакшене). Исправлено через `_status_value(member)` + добавлена поддержка анонимных админов (`sender_chat.id == chat.id`), ограничение `raw_arg[:64]` и обработка `TelegramBadRequest` в `edit_text`.

2. **[Critical — Browser Pool Rotation Race] `core/image_generator.py`**
   - При плановой ротации браузера по возрасту/счётчику страниц закрывался Chromium, пока параллельные задачи ещё рендерили страницы, а при краше задача могла закрыть уже свежий браузер, созданный другим корутином. Добавлен счётчик `active_pages` (плановая ротация только при `active_pages == 0`), проверка идентичности `state.browser is used_browser` перед рестартом, раздельные таймауты `browser.close()` / `ctx.stop()` и `except BaseException:` при старте нового браузера.

3. **[Critical — Dramatiq Middleware & Worker Loop Leaks] `bot/tasks.py`, `bot/utils/worker_loop.py`**
   - `_configure_broker_middleware` теперь заменяет дефолтные `Retries`/`TimeLimit` вместо дублирования; `RobustRetries._resolve_max_retries` учитывает `actor.options["max_retries"]` (ранее 3-retry акторы никогда не попадали в DLQ); `worker_loop.run_async` теперь отменяет `future` / закрывает `coro` при `BaseException` (включая `TimeLimitExceeded`).

4. **[Critical — Inline HTML Crash & Result ID Limit] `bot/handlers/inline_handlers.py`**
   - Пустой inline-запрос содержал `<группа>`/`<group>` при глобальном `parse_mode="HTML"` и падал с `TelegramBadRequest`; длинные кириллические ФИО превышали 64 байта UTF-8 для `InlineQueryResult.id`. Установлен `parse_mode=None` для plain-text ответов, добавлена `_safe_result_id()` (SHA-256[:32]), обрезка `query_text[:64]`, O(1) поиск точной группы и валидация deep-link URL.

5. **[High — Import-Time Env Bug] `core/business_alerts.py`**
   - `BusinessMetricsMonitor()` создавался при импорте `main.py` **до** `load_dotenv()`, из-за чего `PROMETHEUS_URL` и вебхуки всегда были `None`. Добавлено ленивое чтение переменных окружения в `_check_business_metrics` / `_effective_settings`, проверка `resp.status != 200` и установка `alert_cooldown` только после успешной доставки.

6. **[High — Profile Overwrite Bug] `bot/dialogs/schedule_view.py`**
   - Просмотр расписания преподавателя студентом вызывал `set_user_group(user_id, canonical)` и перезаписывал учебную группу студента в БД. Теперь автоканонизация сохраняется в БД только если `user_type == "teacher"` и пользователь просматривает собственный профиль.

7. **[High — Timezones & Calendar & ICS] `core/analytics.py`, `core/semester_calendar.py`, `core/ics_exporter.py`, `core/image_cache_manager.py`, `core/feedback_manager.py`, `bot/middlewares/activity_logging_middleware.py`**
   - `core/analytics.py`: переход на потокобезопасный OO-API `Figure` + `FigureCanvasAgg` и локализация дат через `MOSCOW_TZ.localize(d)` (устраняет сдвиг дат на +3 ч в интервале 21:00–23:59 MSK).
   - `core/semester_calendar.py`: явная проверка `target < semester_start` (`week_number = 0`) — 31 августа больше не считается активной Неделей 1.
   - `core/ics_exporter.py`: детерминированный `UID` на весь семестр (без дублирования событий при повторном импорте), валидация `(eh, em) <= (sh, sm)` и O(L) `_fold_ics_line`.
   - `core/image_cache_manager.py`: `tz=MOSCOW_TZ` в `datetime.fromtimestamp` и один вызов `stat()`.
   - `core/feedback_manager.py` и `bot/middlewares/activity_logging_middleware.py`: отказ от locale-зависимого `strftime("%A")` в пользу детерминированного кортежа английских дней недели.

8. **[High — Concurrency, Isolation & Network Retries] `bot/scheduler.py`, `bot/middlewares/network_retry_middleware.py`, `bot/middlewares/rate_limit_middleware.py`, `bot/utils/image_compression.py`, `core/parser.py`, `core/manager.py`, `core/schedule_diff.py`, `core/telemetry.py`, `core/i18n.py`, `core/image_service.py`, `core/weather_api.py`**
   - `bot/scheduler.py`: изоляция ошибок по каждому получателю в `evening_broadcast` / `morning_summary_broadcast`; освобождение `timetable_manager_update_lock` до медленных diff-уведомлений; дедупликация `ScheduleChangeLog` по `(group_name, check_date)` между языками; корректный расчёт перемен при параллельных подгруппах.
   - `bot/middlewares/network_retry_middleware.py`: различие `ConnectionTimeoutError` (retryable) и read timeout / `ServerDisconnectedError` (non-retryable для `send*`/`copy*`/`edit*`).
   - `bot/middlewares/rate_limit_middleware.py`: корректное окно для дробного лимита `inline_query: 0.5` (1 запрос / 2 с), троттлинг alert-уведомлений для `callback_query` (защита от 429-амплификации), `time.monotonic()`.
   - `bot/utils/image_compression.py`: запись во временный файл с атомарным `os.replace`, масштабирование от исходного изображения и явное закрытие промежуточных `PIL.Image`.
   - `core/parser.py`: проброс `force=True` в `_fetch_and_parse_legacy_xml` (исправляет cold-cache 304), защита от `None`/пробелов в полях XML/JSON, копирование разделяемых словарей пар, `uuid` во временных файлах, `asyncio.to_thread` для чтения/записи fallback, `time.monotonic()` для метрики `PARSER_DURATION`.
   - `core/manager.py`: валидация кэша нормализованных преподавателей по идентичности и длине индекса; защита `_decompress_data` от `EOFError`/`OSError`.
   - `core/schedule_diff.py`: детерминированная сортировка пар перед индексацией (устраняет ложные diff-штормы при перестановке подгрупп) и защита от `None`-полей.
   - `core/telemetry.py`: нормализация `base_endpoint`, очистка при частичном сбое инициализации, удаление `log_handler` из `root_logger` **до** `logger_provider.shutdown()`.
   - `core/i18n.py`: абсолютный путь `_DEFAULT_LOCALES_DIR` и проверка `isinstance(loaded, dict)`.
   - `core/image_service.py`: явная проверка `if self.bot is None: return False` вместо `assert`.
   - `core/weather_api.py`: ограничение `min_diff <= 12 ч`, защита `fromtimestamp`, возврат копии кэшированного словаря.

9. **[Medium — Operational Scripts] `scripts/graceful_shutdown.py`, `scripts/system_monitor.py`, `scripts/generate_themes_showcase.py`, `scripts/check_mypy_ratchet.py`, `scripts/optimize_backgrounds.py`**
   - `graceful_shutdown.py`: сигнал-хэндлер только выставляет флаг (без `subprocess`/логирования/exit внутри обработчика сигнала); удалены опасные хостовые `docker container/image prune -f`.
   - `system_monitor.py`: вынос блокирующего `psutil.cpu_percent(interval=1)` в `asyncio.to_thread`, проверки `None` в `proc.info`, таймауты Redis.
   - `generate_themes_showcase.py`: `html.escape` подписей и `await shutdown_image_generator()` в `finally`.
   - `check_mypy_ratchet.py`: `cwd=ROOT_DIR`, `timeout=300`, заякоренный regex ошибок.
   - `optimize_backgrounds.py`: контекстный менеджер `Image.open` и атомарная замена через `os.replace`.

---

### 2.3. Оптимизации производительности

- **`core/user_data.py`**: добавлено кэширование `@cached(ttl=3600)` для `get_users_for_lesson_reminders_with_type` (ранее опрашивал PostgreSQL каждую минуту!), фильтрация `is_blocked=False` и `group IS NOT NULL` в `get_students_with_groups_and_language`, ранняя проверка `limit <= 0` в `get_history`, безопасное декодирование `bytes`/`str` из Redis.
- **`core/feedback_manager.py`**: `get_feedback_stats()` объединён из 3 отдельных SQL-запросов в 1 консистентный запрос с `COUNT(*) FILTER (...)` (устраняет также гонку отрицательного `answered`).
- **`bot/dialogs/admin_menu.py`**:
  - В массовых и сегментированных рассылках пропущен N+1 запрос `get_full_user_info(uid)` для каждого пользователя, если текст/подпись не содержат плейсхолдеров `{user_id}`, `{username}`, `{group}`, `{last_active}` (ускорение рассылок на порядок).
  - Снэпшот + `pop()` данных рассылки перед запуском фоновой задачи (защита от двойного клика и мутации `dialog_data`), учёт фоновых `asyncio.Task` в `_background_tasks`.
  - Вынос CPU-ёмкой генерации графиков `generate_dynamics_chart` в `asyncio.to_thread`.
- **`core/image_cache_manager.py`**: однопроходный `get_cache_stats()` и `get_cache_info()` с одним `stat()`.
- **`core/parser.py`**: компактная JSON-сериализация `separators=(",", ":")` и вынос I/O fallback-файла в `asyncio.to_thread`.
- **`bot/middlewares/activity_logging_middleware.py`**: исправлена очистка `active_sessions` по временному интервалу (раз в 60 с вместо `len % 100 == 0`).

---

## 3. Архитектурный бэклог (на будущее)

1. **PostgreSQL timezone-aware столбцы (`core/db/models.py`, `core/time_utils.py`)**: миграция `TIMESTAMP` → `TIMESTAMP(timezone=True)` (UTC) и переход с `pytz` на стандартный `zoneinfo.ZoneInfo("Europe/Moscow")`.
2. **Снижение нагрузки на БД на каждый апдейт (`bot/middlewares/user_data_middleware.py`, `core/user_data.py`)**: троттлинг обновлений `last_active_date` через Redis `SET NX EX 300`, `INSERT ... ON CONFLICT DO UPDATE` и консолидация `gather_stats()` в 1 SQL-запрос.
3. **Атомарный Redis Rate Limiter (`bot/middlewares/rate_limit_middleware.py`)**: перенос sliding-window в Lua-скрипт на Redis `ZSET`.
4. **Изоляция Chromium (`core/image_generator.py`)**: замена `--disable-web-security` + `file://` на `page.route()` с виртуальным origin для локальных шрифтов/фонов.
5. **Безопасность shell-скриптов деплоя (`scripts/deploy.sh`, `scripts/publish_image.sh`)**: безопасный парсинг `.env` без `source` и `docker logout` в `trap EXIT`.
