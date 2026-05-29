"""Database engine module."""

from contextlib import asynccontextmanager
from typing import AsyncGenerator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    create_async_engine,
    async_sessionmaker,
)

from config import config
from bot.utils.logger import logger


# Create async engine
engine = create_async_engine(
    config.db.postgres_url,
    echo=config.debug,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
)

# Create session factory
async_session_maker = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def create_db_tables() -> None:
    """Create all database tables."""
    from database.base import Base
    from database.models import (
        Task,
        Campaign,
        User_reg,
        Group,
        TaskMetricEvent,
        ProductMetricsDaily,
        User_group,
        User_new,
        GroupMessageChunk,
        Message,
        ScheduledBroadcast,
        LLMTimingLog,
    )
    
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # мини миграция
        await conn.execute(
            text(
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS expiration TIMESTAMPTZ"
            )
        )
        await conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS chat_id BIGINT"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_tasks_chat_id ON tasks(chat_id)"))
        # add nullable priority without default; use varchar(32)
        await conn.execute(
            text(
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS priority VARCHAR(32)"
            )
        )
        await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_tasks_priority ON tasks(priority)"))
        # reminded_minus1d_at: отметка отправки напоминания за 1 день
        await conn.execute(
            text(
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS reminded_minus1d_at TIMESTAMPTZ"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_tasks_reminded_m1d ON tasks(reminded_minus1d_at)"
            )
        )
        # reminded_minus1h_at: отметка отправки напоминания за 1 час
        await conn.execute(
            text(
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS reminded_minus1h_at TIMESTAMPTZ"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_tasks_reminded_m1h ON tasks(reminded_minus1h_at)"
            )
        )
        # reminded_morning_at: отметка утреннего напоминания о задачах на сегодня
        await conn.execute(
            text(
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS reminded_morning_at TIMESTAMPTZ"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_tasks_reminded_morning ON tasks(reminded_morning_at)"
            )
        )
        # reminded_weekly_at: отметка еженедельного напоминания о больших задачах
        await conn.execute(
            text(
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS reminded_weekly_at TIMESTAMPTZ"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_tasks_reminded_weekly ON tasks(reminded_weekly_at)"
            )
        )
        # reminded_overdue_24h_at: отметка напоминания через 24ч после просрочки
        await conn.execute(
            text(
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS reminded_overdue_24h_at TIMESTAMPTZ"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_tasks_reminded_overdue_24h ON tasks(reminded_overdue_24h_at)"
            )
        )
        # reminded_overdue_48h_at: отметка напоминания автору через 48ч после просрочки
        await conn.execute(
            text(
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS reminded_overdue_48h_at TIMESTAMPTZ"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_tasks_reminded_overdue_48h ON tasks(reminded_overdue_48h_at)"
            )
        )
        # ensure tasks."user" is BIGINT and indexed
        await conn.execute(text("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 
                    FROM information_schema.columns 
                    WHERE table_name='tasks' AND column_name='user' AND data_type <> 'bigint'
                ) THEN
                    ALTER TABLE tasks ALTER COLUMN "user" TYPE BIGINT USING "user"::bigint;
                END IF;
            END$$;
        """))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(\"user\")"))

        # created_at for tasks: add column, set default for new rows, and index for expirer
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ"
        ))
        # Backfill deliberately NOT done here (user runs: UPDATE tasks SET created_at = NOW() WHERE created_at IS NULL;)
        await conn.execute(text(
            "ALTER TABLE tasks ALTER COLUMN created_at SET DEFAULT NOW()"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks(status, created_at)"
        ))

        # trigger_and_answer: список пар (trigger_message_id, answer_message_id)
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS trigger_and_answer JSONB"
        ))

        # # ---------------- users table ----------------
        # # users.tg_user_id (...)
        # await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS tg_user_id BIGINT"))
        # await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_users_tg_user_id ON users(tg_user_id)"))
        # # users.username (...)
        # await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS username VARCHAR(64)"))
        # await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)"))
        # # users.chat_id (...)
        # await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS chat_id BIGINT"))
        # await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_users_chat_id ON users(chat_id)"))
        # # users.role (...)
        # await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS role VARCHAR(32)"))

        # ---------------- chats table ----------------
        # chats.tg_chat_id (...)
        # await conn.execute(text("ALTER TABLE chats ADD COLUMN IF NOT EXISTS tg_chat_id BIGINT"))
        # await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_chats_tg_chat_id ON chats(tg_chat_id)"))
        # # chats.first_user (...)
        # await conn.execute(text("ALTER TABLE chats ADD COLUMN IF NOT EXISTS first_user BIGINT"))
        # await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_chats_first_user ON chats(first_user)"))
        # # chats.time_start (...)
        # await conn.execute(text("ALTER TABLE chats ADD COLUMN IF NOT EXISTS time_start TIMESTAMPTZ"))
        # # chats.time_first_usage (...)
        # await conn.execute(text("ALTER TABLE chats ADD COLUMN IF NOT EXISTS time_first_usage TIMESTAMPTZ"))
        # # chats.is_active (...)
        # await conn.execute(text("ALTER TABLE chats ADD COLUMN IF NOT EXISTS is_active BOOLEAN"))
        # # chats.source_label (...)
        # await conn.execute(text("ALTER TABLE chats ADD COLUMN IF NOT EXISTS source_label VARCHAR(16)"))

        # ---------------- metrics tables (additional indexes safety) ----------------
        # task_metric_events
        # button_done: отметка, что done_waiting выставлен через кнопки
        await conn.execute(text(
            "ALTER TABLE task_metric_events ADD COLUMN IF NOT EXISTS button_done BOOLEAN"
        ))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_tme_chat_created ON task_metric_events(chat_id, created_at);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_tme_user_created ON task_metric_events(user_id, created_at);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_tme_event_created ON task_metric_events(event_type, created_at);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_tme_task_id ON task_metric_events(task_id);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_tme_task_event_created ON task_metric_events(task_id, event_type, created_at);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_tme_chat_user_created ON task_metric_events(chat_id, user_id, created_at);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_tme_button_done_created ON task_metric_events(button_done, created_at);
        """))
        # Уникальность: в конкретной группе может быть только один "scheduled" дедлайн-нудж
        # (за частотный лимит отвечает runtime-логика, а это — анти-гонка при планировании).
        await conn.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_tme_deadline_link_nudge_scheduled_chat
            ON task_metric_events(chat_id)
            WHERE event_type = 'deadline_link_nudge' AND status = 'scheduled';
        """))
        # Уникальность: нудж "2 сдачи кнопками" — 1 раз ever на (chat_id, user_id)
        await conn.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_tme_button_done_twice_sent
            ON task_metric_events(chat_id, user_id)
            WHERE event_type = 'button_done_twice_nudge_sent';
        """))
        # Уникальность: нудж "добавьте меня в ЛС" — 1 раз ever на группу (chat_id)
        await conn.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_tme_group_add_me_dm_nudge_sent_chat
            ON task_metric_events(chat_id)
            WHERE event_type = 'group_add_me_dm_nudge_sent';
        """))

        # ---------------- users_group / users_new (safety indexes) ----------------
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_users_group_tg_user_id ON users_group(tg_user_id);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_users_group_chat_id ON users_group(chat_id);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_users_group_username ON users_group(username);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_users_new_tg_user_id ON users_new(tg_user_id);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_users_new_username ON users_new(username);
        """))
        
        # ---------------- group_message_chunks (safety index) ----------------
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_gmc_chat_created ON group_message_chunks(tg_chat_id, created_at);
        """))

        # ---------------- users_group: reminder fields & indexes ----------------
        await conn.execute(text(
            "ALTER TABLE users_group ADD COLUMN IF NOT EXISTS reg_reminder_sent_at TIMESTAMPTZ"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_users_group_reg_sent ON users_group(reg_reminder_sent_at)"
        ))
        await conn.execute(text(
            "ALTER TABLE users_group ADD COLUMN IF NOT EXISTS reg_reminder_attempts INTEGER NOT NULL DEFAULT 0"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_users_group_created_at ON users_group(created_at)"
        ))

        # ---------------- users_reg: composite index for (chat_id, tg_user_id) ----------------
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_users_reg_chat_user ON users_reg(chat_id, tg_user_id)"
        ))
        await conn.execute(text(
            "ALTER TABLE users_reg ADD COLUMN IF NOT EXISTS time_last_dm_activity TIMESTAMPTZ"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_users_reg_time_last_dm_activity ON users_reg(time_last_dm_activity)"
        ))

        await conn.execute(text(
            "ALTER TABLE users_reg ADD COLUMN IF NOT EXISTS nickname VARCHAR(64)"
        ))
        await conn.execute(text(
            "ALTER TABLE users_reg ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ"
        ))
        await conn.execute(text(
            "ALTER TABLE users_reg ALTER COLUMN created_at SET DEFAULT NOW()"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_users_reg_created_at ON users_reg(created_at)"
        ))

        await conn.execute(text(
            "ALTER TABLE users_new ADD COLUMN IF NOT EXISTS nickname VARCHAR(64)"
        ))
        await conn.execute(text(
            "ALTER TABLE users_new ADD COLUMN IF NOT EXISTS time_last_dm_activity TIMESTAMPTZ"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_users_new_time_last_dm_activity ON users_new(time_last_dm_activity)"
        ))

        await conn.execute(text(
            "ALTER TABLE users_group ADD COLUMN IF NOT EXISTS nickname VARCHAR(64)"
        ))

        # ---------------- messages: safety indexes и дополнительные поля ----------------
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_messages_chat_date ON messages(chat_id, date);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_messages_user_date ON messages(user_id, date);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(date);
        """))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_messages_username ON messages(username);
        """))
        await conn.execute(text(
            "ALTER TABLE messages ADD COLUMN IF NOT EXISTS action VARCHAR(32)"
        ))
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_messages_action ON messages(action);
        """))
        # router_reasoning: подробное объяснение решения роутера LLM
        await conn.execute(text(
            "ALTER TABLE messages ADD COLUMN IF NOT EXISTS router_reasoning TEXT"
        ))

        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS executor_comment TEXT"
        ))
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS requested_deadline TIMESTAMP WITH TIME ZONE"
        ))
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS flow_initiator_user_id BIGINT"
        ))
        # Умная сдача в чате: привязка сообщений в группе и в ЛС автору для синхронизации
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS author_notification_group_chat_id BIGINT"
        ))
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS author_notification_group_message_id INTEGER"
        ))
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS author_notification_dm_message_id INTEGER"
        ))
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS completion_offer_chat_id BIGINT"
        ))
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS completion_offer_message_id INTEGER"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_tasks_waiting_statuses ON tasks (status) WHERE status IN ('done_waiting', 'deadline_waiting', 'cancel_waiting', 'completion_waiting')"
        ))
        
        # ---------------- scheduled_broadcasts table ----------------
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS scheduled_broadcasts (
                id SERIAL PRIMARY KEY,
                broadcast_type VARCHAR(16) NOT NULL,
                scheduled_at TIMESTAMPTZ NOT NULL,
                status VARCHAR(16) NOT NULL DEFAULT 'pending',
                created_by_user_id BIGINT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                from_chat_id BIGINT NOT NULL,
                message_id INTEGER,
                media_group JSONB,
                sent_at TIMESTAMPTZ,
                result_success INTEGER NOT NULL DEFAULT 0,
                result_fail INTEGER NOT NULL DEFAULT 0,
                result_total INTEGER NOT NULL DEFAULT 0,
                error_message TEXT
            )
        """))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_sb_scheduled_at ON scheduled_broadcasts(scheduled_at)"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_sb_status ON scheduled_broadcasts(status)"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_sb_status_scheduled ON scheduled_broadcasts(status, scheduled_at)"
        ))

        # ---------------- campaigns: views_count ----------------
        await conn.execute(text(
            "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS views_count INTEGER"
        ))

        # ---------------- tasks: assignees (множественные адресаты) ----------------
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS assignees JSONB"
        ))
        # GIN индекс: колонка в моделях — JSON (pg json), в миграции — JSONB; (col::jsonb) работает в обоих случаях
        # Если колонка уже существует как JSON — перевести в JSONB (иначе GIN индекс не создастся)
        await conn.execute(text("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_name='tasks'
                      AND column_name='assignees'
                      AND data_type='json'
                ) THEN
                    ALTER TABLE tasks
                    ALTER COLUMN assignees TYPE JSONB
                    USING assignees::jsonb;
                END IF;
            END$$;
        """))
        # GIN индекс для быстрых запросов по JSONB
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_tasks_assignees ON tasks USING GIN ((assignees::jsonb))"
        ))

        # Миграция существующих данных: to_/to_user_id → assignees
        # Только для записей где assignees IS NULL и (to_ IS NOT NULL OR to_user_id IS NOT NULL)
        await conn.execute(text("""
            UPDATE tasks 
            SET assignees = 
                CASE 
                    WHEN to_user_id IS NOT NULL THEN 
                        jsonb_build_array(jsonb_build_object(
                            'username', NULL, 
                            'user_id', to_user_id, 
                            'nickname', "to"
                        ))
                    WHEN "to" IS NOT NULL AND "to" != 'undefined_user' THEN 
                        jsonb_build_array(jsonb_build_object(
                            'username', "to", 
                            'user_id', NULL, 
                            'nickname', NULL
                        ))
                    ELSE NULL
                END
            WHERE assignees IS NULL 
              AND ("to" IS NOT NULL OR to_user_id IS NOT NULL)
              AND "to" != 'undefined_user'
        """))

        # ---------------- tasks: completed_assignees (список сдавших задачу) ----------------
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS completed_assignees JSONB"
        ))
        # GIN индекс: колонка может быть json или jsonb; (col::jsonb) универсально
        # Если колонка уже существует как JSON — перевести в JSONB (иначе GIN индекс не создастся)
        await conn.execute(text("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_name='tasks'
                      AND column_name='completed_assignees'
                      AND data_type='json'
                ) THEN
                    ALTER TABLE tasks
                    ALTER COLUMN completed_assignees TYPE JSONB
                    USING completed_assignees::jsonb;
                END IF;
            END$$;
        """))
        # GIN индекс для быстрых запросов по JSONB
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_tasks_completed_assignees ON tasks USING GIN ((completed_assignees::jsonb))"
        ))

        # ---------------- llm_timing_logs table ----------------
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS llm_timing_logs (
                id SERIAL PRIMARY KEY,
                session_id VARCHAR(36) NOT NULL,
                task_id INTEGER,
                chat_id BIGINT,
                user_id BIGINT,
                request_type VARCHAR(64) NOT NULL,
                duration_ms INTEGER NOT NULL,
                success BOOLEAN NOT NULL DEFAULT TRUE,
                payload JSONB,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_llt_session ON llm_timing_logs(session_id)"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_llt_task_created ON llm_timing_logs(task_id, created_at)"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_llt_type_created ON llm_timing_logs(request_type, created_at)"
        ))
        
        # ---------------- llm_timing_logs: дополнительные метрики времени и токенов ----------------
        await conn.execute(text(
            "ALTER TABLE llm_timing_logs ADD COLUMN IF NOT EXISTS openai_processing_ms INTEGER"
        ))
        await conn.execute(text(
            "ALTER TABLE llm_timing_logs ADD COLUMN IF NOT EXISTS network_overhead_ms INTEGER"
        ))
        await conn.execute(text(
            "ALTER TABLE llm_timing_logs ADD COLUMN IF NOT EXISTS prompt_tokens INTEGER"
        ))
        await conn.execute(text(
            "ALTER TABLE llm_timing_logs ADD COLUMN IF NOT EXISTS completion_tokens INTEGER"
        ))
        await conn.execute(text(
            "ALTER TABLE llm_timing_logs ADD COLUMN IF NOT EXISTS model VARCHAR(64)"
        ))
        await conn.execute(text(
            "ALTER TABLE llm_timing_logs ADD COLUMN IF NOT EXISTS x_request_id VARCHAR(128)"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_llt_model ON llm_timing_logs(model)"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_llt_x_request_id ON llm_timing_logs(x_request_id)"
        ))

        # ---------------- messages: onboarding_stage ----------------
        await conn.execute(text(
            "ALTER TABLE messages ADD COLUMN IF NOT EXISTS onboarding_stage VARCHAR(32)"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_messages_onboarding_stage ON messages(onboarding_stage)"
        ))
        
        # ---------------- tasks: updated_at ----------------
        await conn.execute(text(
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_tasks_updated_at ON tasks(updated_at)"
        ))
        # Бэкфилл: обновляем существующие записи
        await conn.execute(text(
            "UPDATE tasks "
            "SET updated_at = created_at "
            "WHERE updated_at IS NULL AND status = 'done' AND created_at IS NOT NULL"
        ))
        
        # ---------------- groups: daily engagement fields ----------------
        await conn.execute(text(
            "ALTER TABLE groups ADD COLUMN IF NOT EXISTS daily_events_date DATE"
        ))
        await conn.execute(text(
            "ALTER TABLE groups ADD COLUMN IF NOT EXISTS daily_overdue_alert_at TIMESTAMPTZ"
        ))
        await conn.execute(text(
            "ALTER TABLE groups ADD COLUMN IF NOT EXISTS daily_overdue_alert_done BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        await conn.execute(text(
            "ALTER TABLE groups ADD COLUMN IF NOT EXISTS daily_overdue_task_id INTEGER"
        ))
        await conn.execute(text(
            "ALTER TABLE groups ADD COLUMN IF NOT EXISTS daily_leaderboard_at TIMESTAMPTZ"
        ))
        await conn.execute(text(
            "ALTER TABLE groups ADD COLUMN IF NOT EXISTS daily_leaderboard_done BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_groups_daily_overdue_at ON groups(daily_overdue_alert_at)"
        ))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_groups_daily_leaderboard_at ON groups(daily_leaderboard_at)"
        ))

    logger.info("Database tables created")


async def drop_db_tables() -> None:
    """Drop all database tables."""
    from database.base import Base
    
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    
    logger.info("Database tables dropped")


@asynccontextmanager
async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Get database session.
    
    Yields:
        AsyncSession instance
    """
    async with async_session_maker() as session:
        try:
            # Устанавливаем московскую таймзону для сессии
            # чтобы TIMESTAMPTZ возвращались в Europe/Moscow
            await session.execute(text("SET timezone = 'Europe/Moscow'"))
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
