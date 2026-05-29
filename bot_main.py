"""Main bot entry point."""

import asyncio
import os
import platform
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from typing import Optional
from bot.services.runtime import registry
# from bot.services.llm_consumer import LlmConsumer  # LlmConsumer больше не используется
from bot.services.jobs.timed.daily_reporter import DailyReporter
from bot.services.jobs.timed.group_digest_scheduler import GroupDigestRunner
from bot.services.jobs.timed.weekly_reporter import WeeklyReporter
from bot.services.jobs.timed.deadline_reminder import DeadlineReminder
from bot.services.jobs.timed.pending_tasks_expirer import PendingTasksExpirer
from bot.services.jobs.timed.daily_metrics_snapshot import DailyMetricsSnapshotService
from bot.services.maintenance.group_invite_migrator import migrate_group_invite_links
from bot.services.jobs.timed.scheduled_broadcast import ScheduledBroadcastRunner
from bot.services.jobs.timed.daily_engagement import DailyEngagementService

from aiogram import Bot, Dispatcher
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
# Add project root to path
sys.path.append(str(Path(__file__).parent))

from config import config
from bot import create_bot, create_dispatcher
from bot.handlers import setup_routers
from bot.middlewares import setup_middlewares
from bot.utils.commands import setup_bot_commands
from bot.utils.logger import logger
from database.engine import create_db_tables

# _llm_consumer: Optional[LlmConsumer] = None  # LlmConsumer больше не используется
_daily_reporter: Optional[DailyReporter] = None
_group_digest_runner: Optional[GroupDigestRunner] = None
_weekly_reporter: Optional[DailyReporter] = None
_deadline_reminder: Optional[DeadlineReminder] = None
_pending_expirer: Optional[PendingTasksExpirer] = None
_daily_metrics_snapshot: Optional[DailyMetricsSnapshotService] = None
_scheduled_broadcast_runner: Optional[ScheduledBroadcastRunner] = None
_daily_engagement: Optional[DailyEngagementService] = None


def _safe_pkg_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "not-installed"
    except Exception:
        return "unknown"


async def on_startup(bot: Bot) -> None:
    """Startup callback."""
    logger.info("Bot starting...")
    logger.info(
        "Runtime diagnostics | python=%s | platform=%s | langgraph=%s | aiogram=%s",
        sys.version.replace("\n", " "),
        platform.platform(),
        _safe_pkg_version("langgraph"),
        _safe_pkg_version("aiogram"),
    )
    logger.info(
        "Railway diagnostics | RAILWAY_ENVIRONMENT=%s | RAILWAY_DEPLOYMENT_ID=%s | RAILWAY_GIT_COMMIT_SHA=%s",
        os.getenv("RAILWAY_ENVIRONMENT"),
        os.getenv("RAILWAY_DEPLOYMENT_ID"),
        os.getenv("RAILWAY_GIT_COMMIT_SHA"),
    )

    # Setup database
    await create_db_tables()

    # Setup bot commands
    await setup_bot_commands(bot)

    # Миграция invite-ссылок для существующих групп (выполняется в фоне)
    asyncio.create_task(migrate_group_invite_links(bot))

    # LlmConsumer отключён и больше не используется
    # global _llm_consumer
    # if registry.REQUEST_QUEUE:
    #     _llm_consumer = LlmConsumer(registry.REQUEST_QUEUE, bot, interval_sec=5)
    #     _llm_consumer.start()
    #     logger.info("queue started")

    # Start daily reporter (required by thesis spec: автоматические ежедневные отчёты)
    global _daily_reporter
    _daily_reporter = DailyReporter(bot)
    _daily_reporter.start()

    # Start daily metrics snapshot service (same schedule flag as daily reporter)
    global _daily_metrics_snapshot
    _daily_metrics_snapshot = DailyMetricsSnapshotService()
    _daily_metrics_snapshot.start()

    # Start group digest runner (15m tick)
    global _group_digest_runner
    _group_digest_runner = GroupDigestRunner(tick_seconds=15 * 60)
    _group_digest_runner.start()

    global _weekly_reporter
    _weekly_reporter = WeeklyReporter(bot)
    _weekly_reporter.start()

    # Start deadline reminder service if enabled
    global _deadline_reminder
    _deadline_reminder = DeadlineReminder(bot)
    _deadline_reminder.start()

    # Start pending tasks expirer (30m tick)
    global _pending_expirer
    _pending_expirer = PendingTasksExpirer()
    _pending_expirer.start()

    # Start scheduled broadcast runner (30s tick)
    global _scheduled_broadcast_runner
    _scheduled_broadcast_runner = ScheduledBroadcastRunner(bot, tick_seconds=30)
    _scheduled_broadcast_runner.start()

    # Start daily engagement service if enabled
    global _daily_engagement
    _daily_engagement = DailyEngagementService(bot)
    _daily_engagement.start()

    logger.info("Bot started successfully")


async def on_shutdown(bot: Bot) -> None:
    """Shutdown callback."""
    logger.info("Bot shutting down...")

    # LlmConsumer отключён и больше не используется
    # global _llm_consumer
    # if _llm_consumer:
    #     await _llm_consumer.stop()

    global _daily_reporter
    if _daily_reporter:
        await _daily_reporter.stop()

    global _daily_metrics_snapshot
    if _daily_metrics_snapshot:
        await _daily_metrics_snapshot.stop()

    global _weekly_reporter
    if _weekly_reporter:
        await _weekly_reporter.stop()

    global _group_digest_runner
    if _group_digest_runner:
        await _group_digest_runner.stop()

    global _deadline_reminder
    if _deadline_reminder:
        await _deadline_reminder.stop()

    global _pending_expirer
    if _pending_expirer:
        await _pending_expirer.stop()

    global _scheduled_broadcast_runner
    if _scheduled_broadcast_runner:
        await _scheduled_broadcast_runner.stop()

    global _daily_engagement
    if _daily_engagement:
        await _daily_engagement.stop()

    # Close bot session
    try:
        await bot.session.close()
    except Exception:
        pass

    logger.info("Bot shut down successfully")


def setup_handlers(dp: Dispatcher) -> None:
    """Setup all handlers and middlewares."""
    # Setup routers
    router = setup_routers()
    dp.include_router(router)

    # Setup middlewares
    setup_middlewares(dp)


async def main_polling() -> None:
    """Start bot in polling mode."""
    # Create dispatcher and bot inside running loop
    dp: Dispatcher = create_dispatcher()
    bot: Bot = create_bot()

    # Setup handlers
    setup_handlers(dp)

    # Set startup/shutdown callbacks
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    # Явно очистить очередь для polling
    try:
        await bot.delete_webhook(drop_pending_updates=True)  # очищает очередь вебхука, если была
        await bot.get_updates(offset=-1)  # продвигает offset очереди getUpdates на последний апдейт
    except Exception:
        pass

    # Start polling
    try:
        await dp.start_polling(
            bot,
            drop_pending_updates=True,
            allowed_updates=["message", "callback_query", "my_chat_member", "message_reaction", "edited_message"],
        )
    finally:
        try:
            await bot.session.close()
        except Exception:
            pass


async def main_webhook() -> None:
    """Start bot in webhook mode."""
    # Create dispatcher and bot inside running loop
    dp: Dispatcher = create_dispatcher()
    bot: Bot = create_bot()

    # Setup handlers
    setup_handlers(dp)

    # Create aiohttp app
    app = web.Application()

    # Create webhook handler
    webhook_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=config.bot.webhook_secret,
    )

    # Register webhook handler
    webhook_handler.register(app, path=config.bot.webhook_path)

    # Setup application
    setup_application(app, dp, bot=bot)

    # Set startup/shutdown callbacks
    app.on_startup.append(lambda _: on_startup(bot))
    app.on_shutdown.append(lambda _: on_shutdown(bot))

    # Start web server
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=8080)
    await site.start()

    logger.info(f"Webhook server started on port 8080")

    # Keep running
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


def main() -> None:
    """Main function."""
    try:
        if config.bot.webhook_url:
            logger.info("Starting bot in webhook mode")
            asyncio.run(main_webhook())
        else:
            logger.info("Starting bot in polling mode")
            asyncio.run(main_polling())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user")
    except Exception as e:
        logger.error(f"Bot crashed: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()

