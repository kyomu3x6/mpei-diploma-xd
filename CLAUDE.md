# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Taskana — a Russian-language Telegram bot (aiogram 3) for team task management. The bot stores tasks in Postgres, handles deadlines/digests/onboarding via in-process background schedulers, and delegates conversational reasoning to an external **OpenClaw** AI agent (Anthropic Claude under the hood) that calls back into the bot through an internal REST API.

Default language is Russian (Moscow timezone, UTC+3). User-facing strings live in `locale/` YAML files.

## Common commands

```bash
# Local run (polling mode — requires .env with BOT_TOKEN + DB)
python bot_main.py

# Full local stack (postgres + grafana + bot)
docker compose up --build

# Production stack (postgres + redis + bot + openclaw + optional grafana)
docker compose -f docker-compose.production.yml up -d --build
# Grafana only when explicitly requested:
docker compose -f docker-compose.production.yml --profile monitoring up -d

# Tests (unittest-based, run from project root so imports resolve)
python -m unittest discover -s tests -v
python -m unittest tests.test_assignee_resolver -v          # single module
python -m unittest tests.test_assignee_resolver.AssigneeResolverTests.test_lookup_mapping_jira_to_local_used_before_agent  # single test

# Reset DB (destructive helpers in repo root)
python clear_db.py            # async, full
python clear_db_simple.py     # minimal

# Local deadline-reminder batch test
python scripts/run_deadline_batch_reminders.py --now 2026-02-02T09:00:00+03:00 --morning --weekly
```

There is **no** pyproject/setup.cfg/pytest.ini — tests are plain `unittest`, not pytest. `requirements.txt` is the only dependency manifest. `langgraph==0.2.45` and `langchain-core==0.3.83` are pinned; do not upgrade casually (the prompt-routing graphs depend on these exact versions).

## Architecture — the parts that span multiple files

### Entry point and startup lifecycle (`bot_main.py`)

`main()` picks **webhook mode** if `WEBHOOK_URL` is set, otherwise **polling mode**. Both modes:

1. Build `Bot` and `Dispatcher` via `bot.create_bot()` / `bot.create_dispatcher()` (Redis-backed FSM if `USE_REDIS=true`, else in-memory).
2. Wire routers via `bot.handlers.setup_routers()` and middlewares via `bot.middlewares.setup_middlewares()`.
3. On startup: run `database.engine.create_db_tables()`, register Telegram bot commands, kick off a one-shot `migrate_group_invite_links` background task, then start ~13 long-running scheduler services (see next section). On shutdown, each is awaited via its `.stop()`.
4. Polling mode optionally spins up an aiohttp server on `BOT_API_PORT` (default 8080) when `BOT_API_ENABLED=true` to expose the internal API to OpenClaw. Webhook mode shares the same aiohttp app as the webhook handler.

When adding a new scheduler service, follow the existing pattern: hold a module-level `Optional[X]` global in `bot_main.py`, start it in `on_startup`, stop it in `on_shutdown`.

### Background services (`bot/services/`)

A dozen-plus periodic services run in-process inside the bot. Each owns its own tick loop and reads its own `config.<section>` block from `config.py`:

- `DailyMetricsSnapshotService`, `GroupDigestRunner`, `WeeklyReporter`, `DailyEngagementService` — metrics + reporting.
- `OnboardingReminderService`, `OnboardingV2Scheduler`, `OnboardingGroupConditionalScheduler`, `RegistrationReminder` — onboarding nudges (V1 personal flow + V2 group flow).
- `DeadlineReminder` — multi-stage reminders (morning, weekly big tasks, -1d, -1h, +24h, +48h overdue), each gated by a `reminded_*_at` column on `Task`.
- `PendingTasksExpirer` — auto-expires stale `pending` tasks.
- `ScheduledBroadcastRunner` — admin broadcasts.
- `MeetingPoller` — pulls meeting transcripts from mymeet.ai and extracts action items.
- `AtlassianSyncScheduler` — outbound + inbound Jira sync loops (see Atlassian section).

The `LlmConsumer` queue worker referenced in older code is **disabled** — comments in `bot_main.py` are the source of truth on what's actually wired up.

### Conversational flow: OpenClaw is the brain

For any free-form user message in DMs or groups, `bot/handlers/messages.py` ultimately delegates to `bot/services/openclaw/client.py`, which POSTs to an OpenAI-compatible `/v1/chat/completions` endpoint on the OpenClaw Gateway (`OPENCLAW_GATEWAY_URL`, default `http://openclaw:18789` in production).

- Each Telegram user gets a stable `session_user = f"telegram:{user_id}"` so OpenClaw maintains conversation history server-side.
- Group messages share the **owner's** session with extra system context (group name, sender, response_mode). If OpenClaw decides not to reply, it returns the literal token `[SKIP]` and the bot stays silent.
- Role context (`admin` vs `user`) is injected into every system message based on `ADMIN_IDS`.

OpenClaw runs in its own container (`openclaw/Dockerfile`, Node 22, npm package `openclaw@2026.3.1`), executes skills defined in `openclaw/skills/*/SKILL.md`, and calls **back into the bot** via the internal REST API to read/write tasks, manage groups, and resolve per-user integration credentials. The agent's prompt and behavior rules live in `openclaw/workspace/AGENTS.md` — that file is canonical for what the agent will and won't do, and it must stay in sync with whatever endpoints `bot/api/` exposes.

### Internal API for OpenClaw (`bot/api/`)

Three aiohttp blueprints, all auth'd by `Authorization: Bearer ${BOT_API_SECRET}`:

- `bot/api/db_api.py` — `/api/v1/...` task CRUD, user lookups, group queries.
- `bot/api/jira_api.py` — `/api/v1/jira/...` per-user Jira credentials + issue operations (delegates to `bot/services/atlassian_mcp_client.py`).
- `bot/api/integrations_api.py` — `/api/v1/integrations/...` universal per-user credential storage for Notion, Google Calendar, and any future service (encrypted blob in `user_integration_credentials` table).

When OpenClaw says "before any Jira operation, GET `/api/v1/jira/credentials/{tg_user_id}`" — that's a contract with this code. If you change endpoint shape, also update `openclaw/workspace/AGENTS.md`.

### Database (`database/`)

Single-engine async SQLAlchemy 2.0 (`asyncpg`), no Alembic — schema is created via `create_db_tables()` on every startup using `Base.metadata.create_all`. Migrations are done by hand-rolling SQL in `database/sql/` or by adding columns to the model and letting `create_all` add them on next boot (it does **not** drop or alter existing columns).

Tables of note (all in `database/models.py`, ~30 models):
- `Task` (single denormalized table — `user` = author tg id, `assignees` JSONB, status state machine `active|done|done_waiting|cancelled|expired|pending`).
- `User_reg` / `User_new` — registered vs not-yet-registered users (merged at API layer).
- `Group`, `User_group` — Telegram groups linked to the bot.
- `UserJiraCredential`, `UserIntegrationCredential` — encrypted per-user secrets (key = `JIRA_CREDS_ENCRYPTION_KEY` or fallback to `BOT_TOKEN`).
- `JiraSyncOutbox`, `JiraSyncConflict`, `JiraStatusMapping`, `JiraAssigneeMapping` — Atlassian sync state.
- `ProductEvent`, `FunnelEvent`, `*DailyMetrics` — analytics surfaces consumed by Grafana.
- `MeetingJob`, `MeetingActionItem` — mymeet.ai integration.

Always use `async with get_session() as session:` from `database.engine` rather than opening sessions ad-hoc.

### Atlassian / Jira integration

Two paths in parallel — keep them straight:

1. **MCP path** (`bot/services/atlassian_mcp_client.py`) — talks to a separate `mcp-atlassian` MCP server (vendored in `atlassian_mcp/mcp-atlassian/`) over HTTP-JSONRPC. Used by the sync scheduler and by `/api/v1/jira/*` endpoints. Per-user credentials are loaded from `user_jira_credentials` (encrypted) with optional env-var fallback controlled by `ATLASSIAN_CREDS_ENV_FALLBACK_ENABLED` / `ATLASSIAN_CREDS_DB_ONLY_MODE`.
2. **AtlassianSyncScheduler** runs an outbound loop (every `ATLASSIAN_OUTBOUND_TICK_SECONDS`) that drains `JiraSyncOutbox`, and an inbound loop (every `ATLASSIAN_INBOUND_TICK_SECONDS`) that pulls Jira changes. Both gated by `ATLASSIAN_SYNC_ENABLED`; default deploys run with `ATLASSIAN_DRY_RUN=true`.

### Config (`config.py`)

One big `Config` dataclass, all sections constructed from env vars with sane defaults. Important nuances:

- `JIRA_CREDS_ENCRYPTION_KEY` falls back to `BOT_TOKEN` if unset — fine for single-deploy setups, but means rotating the bot token invalidates stored Jira credentials.
- `OPENCLAW_TIMEOUT_S` defaults to **600s** — long because the agent may chain many tool calls.
- `MYMEET_ENABLED` auto-derives from whether `MYMEET_API_KEY` is set.
- `config` is created at import time (`config = Config.from_env()`), so tests that need to override env vars must do so **before** importing anything from `config` / `bot.*`.

## Conventions worth knowing

- All datetimes are timezone-aware; Moscow time (`Europe/Moscow`) is the canonical user-facing timezone. Use `datetime.now().astimezone()` when stamping rows.
- Russian is the default UI language; new user-facing strings go in `locale/ru/*.yaml` (and `locale/en/*.yaml` if translated).
- The bot uses `parse_mode=HTML` globally (`bot/__init__.py`). When emitting messages with user-provided text, escape it.
- The handler include order in `bot/handlers/__init__.py` matters: `executor_flow` (FSM for executor comments) **must** be registered before `messages` so its FSM filter wins over the catch-all message handler. Don't reorder casually.
- Don't reintroduce `LlmConsumer` / `REQUEST_QUEUE` — the architecture moved to direct OpenClaw calls; the old queue code is intentionally left commented as a tombstone.
- `bot/handlers/callbacks.py.old` and `bot/services/llm_router.py.old` are dead code kept for reference. Don't import from them.

## When working with the OpenClaw side

The agent's behavior — what skills exist, how it treats DMs vs groups, the admin verification protocol, the universal integration flow — is defined entirely by `openclaw/workspace/AGENTS.md` plus the per-skill `SKILL.md` files under `openclaw/skills/`. If you change an internal API endpoint that the agent calls (anything under `/api/v1/`), update both `AGENTS.md` and the relevant `SKILL.md`. Skill changes are picked up by hot-reload inside the running container; AGENTS.md changes require an OpenClaw restart.
