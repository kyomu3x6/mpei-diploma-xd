import argparse
import asyncio
from datetime import datetime
from pathlib import Path
import sys

from aiogram import Bot

# Add project root to PYTHONPATH when run directly
sys.path.append(str(Path(__file__).resolve().parents[1]))

from bot.services.deadline_reminder import DeadlineReminder
from config import config


def _parse_dt(value: str) -> datetime:
    """
    ISO-8601 datetime.
    Пример: 2026-02-02T09:00:00+03:00
    """
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("datetime must contain timezone offset, e.g. +03:00")
    return dt


async def _run(now_dt: datetime, run_morning: bool, run_weekly: bool) -> None:
    bot = Bot(token=config.bot.token)
    try:
        svc = DeadlineReminder(bot)
        if run_morning:
            await svc._process_morning_today_reminders(now_dt)
        if run_weekly:
            await svc._process_weekly_big_tasks_reminders(now_dt)
    finally:
        await bot.session.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run deadline batch reminders (local test helper)")
    parser.add_argument(
        "--now",
        required=True,
        help="ISO datetime with timezone, e.g. 2026-02-02T09:00:00+03:00",
    )
    parser.add_argument("--morning", action="store_true", help="Run morning batch")
    parser.add_argument("--weekly", action="store_true", help="Run weekly batch")
    args = parser.parse_args()

    if not args.morning and not args.weekly:
        raise SystemExit("Select at least one: --morning or --weekly")

    now_dt = _parse_dt(args.now)
    asyncio.run(_run(now_dt, run_morning=args.morning, run_weekly=args.weekly))


if __name__ == "__main__":
    main()

