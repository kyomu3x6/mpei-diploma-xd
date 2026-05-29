# Diploma cleanup — state & TODO

Ветка: `feature/diploma-cleanup` (от `feature/openclaw-integration`).
Цель: привести проект к минимальному состоянию из задания на ВКР (`А-07-22 Паньшин Д.Э.`).
Стек по заданию: Python 3.11, aiogram 3.x, **OpenAI GPT-5-mini**, **OpenAI Whisper**, **LangGraph**, PostgreSQL, SQLAlchemy.

**⚠️ Отклонение от задания (согласовано):** chat / vision / STT — все на **xAI Grok** (`grok-4-fast` для chat+vision, `/v1/stt` для голоса). Один ключ `XAI_API_KEY` закрывает всё. От OpenAI/Whisper полностью отвязались.

## Состояние по 6 функциям задания

| # | Функция | Покрытие | Где живёт |
|---|---|---|---|
| 1 | Извлечение задач из текста / голоса / **медиа** (фото, PDF, DOCX, TXT) | ✅ | `bot/services/llm/router/` (LangGraph граф), `bot/handlers/voice.py` (Whisper), `bot/services/llm/media_extractor.py` (vision + pypdf/docx) |
| 2 | Хранение в Postgres + жизненный цикл статусов | ✅ | `database/models.py:Task` — статусы `active / pending / done / done_waiting / cancelled / expired` |
| 3 | Команды бота: `/start`, `/help`, `/examples`, `/tasks`, `/mytasks`, `/registry` | ✅ | `bot/handlers/commands.py` + `bot/utils/commands.py` |
| 4 | Inline-кнопки: фильтры (current / overdue / done / urgent) + пагинация | ✅ | `bot/keyboards/inline.py` |
| 5 | Напоминания о дедлайнах + ежедневные / еженедельные отчёты | ✅ | `DeadlineReminder`, `DailyReporter` (включён), `WeeklyReporter` |
| 6 | НФТ: rate limiting + сетевая устойчивость + 1k user / 10M task | 🟡 | `ThrottlingMiddleware`, `NetworkRecoveryMiddleware`, `safe_call` retry — НФТ покрыто. Нагрузочный тест — см. TODO #2 |

## Активные сервисы (in-process)

| Сервис | Файл | Назначение |
|---|---|---|
| `DailyMetricsSnapshotService` | `bot/services/jobs/timed/daily_metrics_snapshot.py` | снимок метрик в БД для Grafana |
| `GroupDigestRunner` | `bot/services/jobs/timed/group_digest_scheduler.py` | дайджест по группе |
| `WeeklyReporter` | `bot/services/jobs/timed/weekly_reporter.py` | еженедельный отчёт |
| `DailyReporter` | `bot/services/jobs/timed/daily_reporter.py` | ежедневный отчёт (ВКЛ через `REPORT_ENABLED=true` по умолчанию) |
| `DeadlineReminder` | `bot/services/jobs/timed/deadline_reminder.py` | напоминания: -1d, -1h, утро, неделя, +24h, +48h |
| `PendingTasksExpirer` | `bot/services/jobs/timed/pending_tasks_expirer.py` | автопросрочка `pending` |
| `ScheduledBroadcastRunner` | `bot/services/jobs/timed/scheduled_broadcast.py` | админ-рассылки |
| `DailyEngagementService` | `bot/services/jobs/timed/daily_engagement.py` | геймификация / лидерборд |
| `migrate_group_invite_links` | `bot/services/maintenance/group_invite_migrator.py` | one-shot при старте, миграция invite-ссылок |

## Дельта чистки (хронология)

| Шаг | Коммит | Что |
|---|---|---|
| 1 | `caed0d9` | OpenClaw integration layer (контейнер, skills, REST API `bot/api/`) |
| 2 | `dcd1311` | Jira / Atlassian (MCP клиент, sync schedulers, 6 таблиц, /jira_* команды, `atlassian_mcp/`) |
| 3 | `24358e6` | MyMeet (онлайн-встречи, `bot/services/meetings/`, 2 таблицы) |
| 4 | `0c532f3` | Включён DailyReporter + `REPORT_ENABLED` env-default `true` |
| 5 | `274ad92` | Opik LLM trace logging + `opik_dataset/` |
| 6 | `738dca4` | Voice extras (метрика `voice_received`) |
| 7 | `850bef3` | Онбординг: V1 reminder, V2 group, RegistrationReminder, initiator_description; `OnboardingReminder` table; `Group.onboarding_stage/initiator_description/onboarding_*_at` columns |
| 8 | `14d3342` | **Добавлено**: vision для фото без подписи + pypdf/docx для документов; локали `scenario_6` |
| 9 | `2d8d693` | residual cleanup: `intro_agent.py`, `reactions.py`, `llm_router/` дубль, `*.old`, `*.bak`, root junk docs, redundant `clear_db_*`, локали `onboarding_v2.*`, prompts `onboarding_intro` |
| 10 | `xxxxxxx` | Grafana: оставлено 3 дашборда (simple, tasks, llm-timing), снесены 8 marketing/sandbox + 5 meta-docs; `bot-metrics-tasks` обрезан 20→11 панелей |
| 11 | `d3efaeb` | Аналитика: снесены `funnel.py`, `hooks.py`, `contracts.py`, 8 `_metric_*_v1` функций, 4 таблицы (FunnelEvent, ProductEvent, UserDailyMetrics, ChatDailyMetrics); вычищены ~50 call sites воронки в handlers/messages/commands/actions/inline_choice |
| 12 | `4e90c09` | xAI Grok: chat+vision переключены на `api.x.ai/v1` (env `XAI_API_KEY`, model `grok-4-fast`); Whisper временно остался на OpenAI; добавлены `.env.example`, 3 нагрузочных скрипта (`scripts/loadtest_*.py`); docker-compose обновлён под новые env |
| 13 | `3843856` | xAI STT: голос тоже на `api.x.ai/v1/stt` (multipart, без `model`-параметра, через прямой aiohttp). Снёс OpenAI/Whisper зависимости из `.env.example` и `docker-compose.yml`. Один ключ закрывает всё. |
| 14 | `7eaa3b2` | Боевая проверка: бот стартует локально, все 8 сервисов поднялись, БД создалась. Реальные probe-запросы к xAI: chat вернул "Grok" за 4с, STT принял WAV-тишину за <1с. |
| 15 | `0fb98f1` | **НФТ закрыт**: прогнаны нагрузочные тесты 10М × 1000 коннектов на MacBook Air M4. Результаты, графики, EXPLAIN ANALYZE, raw логи и заполненный отчёт — в `reports/loadtest/`. Поправлено 8 багов в `loadtest_*.py` скриптах (DISTINCT+ORDER BY, type casts, asyncio TCP_NODELAY race на macOS, semaphore на connect для обхода docker-proxy backlog). Ветка запушена в origin. |
| 16 | `a064413` | **Grafana минимум**: 3 дашборда (41 панель суммарно) → 1 `Taskana — Overview` (8 ключевых панелей). Снято templating-фильтрами (`${model}`, `${request_type}`, `${utm_label}`, `${chat_id}`), datasource прибит к `grafana-postgresql-datasource` (новое имя плагина). Добавлен `scripts/seed_dashboard_demo.py` для генерации демо-данных под скриншоты в приложение диплома. |
| 17 | `f11894b` | **Admin-кнопки метрик проверены**: все 5 `admin_stub_1..5` отрабатывают через ORM-диспетчер `bot/services/analytics/metrics.py:run_metric_query` (тот же путь что Telegram-кнопка). Smoke-тест `scripts/check_admin_stubs.py`. |
| 18 | (этот) | **Финальная уборка**: снесён `health_checker/` (144K, Telethon-мониторинг — отдельный продукт), `Dockerfile.grafana` (не используется в compose), чистые импорты в `database/models.py` (`hashlib/json/event/inspect/ForeignKey/pg_insert`), мёртвый код `llm_meeting_build_tasks` + `_build_meeting_tasks_builder_messages` + `MeetingTasksBuildResult` в `validator.py` (остались после удаления MyMeet), блоки `meetings:` и `jira:` в `locale/{ru,en}/prompts.yaml` (~170 строк), `Group.onboarding_stage` SELECT из `nodes/other.py` (поле было дропнуто из модели). |

## Что осталось В коде намеренно (🟢 keep)

- **Grafana**: дашборды + `analytics/`, `Funnel`, `ProductEvent`, daily snapshots
- **Daily engagement**, **group digest**, **scheduled broadcasts**
- **Executor flow** FSM (комментарии исполнителя)
- **Workload defender** ноды LangGraph (умная нода — фишка для защиты)
- **Maintenance middleware** + `/maintenance` admin
- **Throttling**, **NetworkRecovery**, **safe_call** (НФТ)
- **Locale** (RU + EN), хотя бот по умолчанию RU

## Что снесли (для справки, чтобы не пытаться восстановить)

- OpenClaw — параллельный «мозг» через Anthropic, `bot/services/openclaw/` + `openclaw/` + `bot/api/`
- Jira / Atlassian: всё, включая `atlassian_mcp/`, `bot/services/{jira_*,atlassian_mcp_client,assignee_*,status_*}.py`, sync scheduler, 6 таблиц, /jira_* команды
- MyMeet: `bot/services/meetings/` (8 файлов), `MeetingPoller`, 2 таблицы
- Opik трейсинг + датасеты
- Все 4 системы онбординга (V1 reminder, V2 group, RegistrationReminder, initiator_description FSM)
- `bot/handlers/reactions.py` — был только для V2 onboarding intro
- `bot/middlewares/progress.py` — только для `OnboardingReminder.progressed_at`
- `bot/services/llm_router/` — legacy дубль активного `bot/services/llm/router/`
- `*.old` файлы: `callbacks.py.old`, `llm_router.py.old`
- `*.bak` локали
- Root docs: `BOT_README.md` (generic aiogram template), `DEADLINE_REMINDERS_UPDATE.md` (ad-hoc note), `template.md`, `old_prompts.txt`
- Redundant `clear_db_simple.py`, `clear_db_sync.py` (оставили `clear_db.py`)
- `personal/intro_agent.py` (был для warm-DM, нигде не вызывался)

## TODO

### Высокий приоритет

- [x] **Нагрузочные тесты прогнаны** — коммит `0fb98f1`. Результаты + графики + EXPLAIN ANALYZE + raw логи в `reports/loadtest/`. См. `reports/loadtest/README.md` для готовых таблиц под главу НФТ.

### Средний приоритет

- [~] **`personal/intro_agent.py` — повторное подключение?** Решено: НЕ восстанавливаем. `/start` достаточен.
- [x] **Чистка unused импортов в `database/models.py`** — коммит `(этот)`. Снесены `hashlib/json/event/inspect/ForeignKey/pg_insert`.
- [x] **Admin-кнопки метрик проверены** — коммит `f11894b`. Все 5 `admin_stub_1..5` отрабатывают через ORM-диспетчер.

### Низкий приоритет

- [x] **`health_checker/` — снесён** (коммит этот). Отдельный Telethon-мониторинг был out of scope.
- [x] **`Dockerfile.grafana` — снесён** (коммит этот). Не использовался в `docker-compose.yml`.
- [x] **Локали — `nodes/other.py`** — коммит `(этот)`. Снесён мёртвый `SELECT Group.onboarding_stage` (поле дропнуто из модели). KeyError-риск проверен: prompts.yaml не использует ключи `onboarding_stage`/`initiator_description`.
- [x] **prompts.yaml — мёртвые блоки `meetings:` и `jira:` снесены** (коммит этот). Блок `style:` оставлен — используется живым кодом `validator.py:1482`.
- [ ] **`__pycache__` чистка / `.gitignore` доводка** — добавили `.pycache/`, `.pycache_*/`, `.tmp_pyflakes/`. На будущее.

## Доступные команды бота (актуально)

- `/start` — приветствие + кнопки
- `/help` — справка (DM + группа)
- `/examples` — 6 сценариев (включая медиа)
- `/tasks` — мои задачи (фильтры + пагинация)
- `/mytasks` — поставленные задачи
- `/registry` — регистрация в группе
- `/admin`, `/stats_admin`, `/broadcast`, `/dmbroadcast`, `/users`, `/user_info`, `/ban`, `/unban` — админ (AdminFilter)
- `/maintenance` — режим обслуживания

## Recoverable state (если что-то надо вернуть)

- `stash@{0}` — последний WIP OpenClaw до начала чистки (можно `git stash apply stash@{0}` на любой ветке)
- ветка `feature/openclaw-integration` — старый HEAD до чистки

## Локальный запуск + нагрузочные тесты

### Что нужно положить в .env

Минимум:
- `BOT_TOKEN=<от @BotFather>`
- `ADMIN_IDS=<твой tg user id>`
- `XAI_API_KEY=xai-...` (chat + vision)
- `OPENAI_API_KEY=sk-...` (для голоса; если не нужен — оставь пустым)
- `DB_HOST=localhost`, `DB_USER=postgres`, `DB_PASS=postgres`, `DB_NAME=taskana`

Полный список — см. `.env.example` в корне.

### Запуск

```bash
# Поднять только postgres (для локального запуска без контейнеризации бота)
docker compose up -d db

# Запустить бота локально (polling mode)
./venv/bin/python bot_main.py

# Или весь стек в docker
docker compose up --build
```

### Нагрузочные тесты

3 независимых скрипта в `scripts/`:

| Скрипт | Что делает | Время |
|---|---|---|
| `loadtest_seed.py` | bulk insert N задач через asyncpg COPY (~200k rows/sec) | 5-10 мин для 10М |
| `loadtest_queries.py` | измеряет p50/p95/p99 на 5 ключевых SQL (имитация `/tasks`, `/mytasks`, фильтры) | ~1 мин на 1000 итер |
| `loadtest_concurrent.py` | N параллельных воркеров с отдельным asyncpg-коннектом каждый | ~30 сек для 1000×10 |

Пример прогона для НФТ-главы диплома:
```bash
python scripts/loadtest_seed.py --total 10000000 --chats 1000 --users 10000
python scripts/loadtest_queries.py --iters 1000
python scripts/loadtest_concurrent.py --users 1000 --iters 10
```

Все скрипты читают подключение из `config.py` (тот же `.env`, что и бот). Запускай против **тестовой БД** — `seed` только вставляет, не дропает, но мусорит.

## Smoke-проверки прошли

- `./venv/bin/python -m compileall -q bot bot_main.py config.py database scripts` → 0
- `./venv/bin/python -c "import bot_main"` → OK
- xAI Grok wiring: `model=grok-4-fast base=https://api.x.ai/v1`
- **Реальный probe**: `chat([{user: "что ты за модель?"}])` → `'Grok'` за 4с
- **Реальный probe STT**: WAV-тишина 1с → `None` (lang не определился, как и положено), endpoint принял
- **Реальный старт бота**: всё подключилось, 8 сервисов стартанули, БД создалась. Единственная ошибка `TelegramConflictError` — где-то у юзера крутится другой инстанс с тем же `BOT_TOKEN`, нужно отключить или взять другой токен.

---

_Файл живой. Обновляй каждый раз, когда делаем изменения, чтобы контекст можно было восстановить с нуля._
