import asyncio
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Optional, Dict, List

from aiogram import Bot
from sqlalchemy import select

from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.services.infra.locale_loader import get_text
from config import config
from database.engine import get_session
from database.models import Task


class DailyReporter:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    def start(self) -> None:
        if self._task is not None:
            return
        if not config.report.enabled:
            logger.info("DailyReporter is disabled by config")
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run())
        logger.info("DailyReporter started")

    async def stop(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("DailyReporter stopped")

    async def _run(self) -> None:
        while True:
            try:
                if self._stop_event and self._stop_event.is_set():
                    return
                sleep_seconds = self._seconds_until_next_run()
                await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_seconds)
                if self._stop_event and self._stop_event.is_set():
                    return
            except asyncio.TimeoutError:
                pass
            except Exception as e:
                logger.warning(f"DailyReporter wait loop error: {e}")

            try:
                await self._send_reports()
            except Exception as e:
                logger.error(f"DailyReporter send error: {e}")

    def _seconds_until_next_run(self) -> float:
        now_local = datetime.now().astimezone()
        target = now_local.replace(
            hour=config.report.hour,
            minute=config.report.minute,
            second=0,
            microsecond=0,
        )
        if target <= now_local:
            target += timedelta(days=1)
        return (target - now_local).total_seconds()

    async def _fetch_active_tasks_grouped(self) -> Dict[int, List[Task]]:
        async with get_session() as session:
            result = await session.execute(select(Task).where(Task.status == "active"))
            tasks: List[Task] = list(result.scalars().all())

        by_chat: Dict[int, List[Task]] = defaultdict(list)
        for task in tasks:
            if task.chat_id:
                by_chat[task.chat_id].append(task)
        return by_chat

    def _format_task(self, task: Task) -> str:
        def _collapse_and_trim(text: str, max_len: int = 70) -> str:
            if not text:
                return ""
            cleaned = " ".join(str(text).split())
            if len(cleaned) <= max_len:
                return cleaned
            cut = cleaned[:max_len].rstrip()
            last_space = cut.rfind(" ")
            if last_space >= max_len * 0.6:
                cut = cut[:last_space]
            return f"{cut}…"

        title = _collapse_and_trim(getattr(task, "task", "") or "")

        second_parts: List[str] = []
        from bot.services.llm.router.helpers import format_assignees_display

        assignees_display = format_assignees_display(getattr(task, "assignees", None))
        if not assignees_display:
            to_value = (getattr(task, "to_", None) or "").strip()
            if to_value:
                if not to_value.startswith("@") and hasattr(task, "to_user_id") and task.to_user_id:
                    assignees_display = f'<a href="tg://user?id={task.to_user_id}">{to_value}</a>'
                elif not to_value.startswith("@"):
                    assignees_display = f"@{to_value}"
                else:
                    assignees_display = to_value

        if assignees_display:
            second_parts.append(assignees_display)
        expiration_text = ""
        exp = getattr(task, "expiration", None)
        if exp:
            try:
                expiration_text = f"до {exp.strftime('%d.%m')}"
            except Exception:
                expiration_text = ""
        if expiration_text:
            if second_parts:
                second_parts.append("•")
            second_parts.append(expiration_text)

        if second_parts:
            return f"{title}\n   {' '.join(second_parts)}"
        return title

    def _build_report_text(self, tasks: List[Task]) -> str:
        if not tasks:
            return get_text("reports.daily_no_active_tasks")
        header = get_text("reports.daily_intro") + "\n\n"
        now_local = datetime.now().astimezone()

        def _normalize(dt: Optional[datetime]) -> Optional[datetime]:
            if not dt:
                return None
            try:
                if dt.tzinfo is None:
                    return dt.replace(tzinfo=now_local.tzinfo)
                return dt.astimezone(now_local.tzinfo)
            except Exception:
                return None

        def _sort_key(task: Task):
            exp = _normalize(getattr(task, "expiration", None))
            return (exp is None, exp or now_local.replace(year=now_local.year + 100))

        tasks_sorted = sorted(tasks, key=_sort_key)

        def _deadline_emoji(exp: Optional[datetime]) -> str:
            exp_norm = _normalize(exp)
            if not exp_norm:
                return "📗"
            exp_date = exp_norm.date()
            now_date = now_local.date()
            if exp_date < now_date:
                return "📕"
            if exp_date == now_date:
                return "📒"
            return "📗"

        formatted_blocks: List[str] = []
        for idx, task in enumerate(tasks_sorted, start=1):
            two_line = self._format_task(task)
            emoji = _deadline_emoji(getattr(task, "expiration", None))
            if "\n" in two_line:
                first, rest = two_line.split("\n", 1)
                block = f"{idx}) {emoji} {first}\n{rest}"
            else:
                block = f"{idx}) {emoji} {two_line}"
            formatted_blocks.append(block)
        return header + "\n\n".join(formatted_blocks)

    async def _send_reports(self) -> None:
        groups = await self._fetch_active_tasks_grouped()
        if not groups:
            logger.info("DailyReporter: no active tasks to report")
            return
        for chat_id, tasks in groups.items():
            try:
                text = self._build_report_text(tasks)
                await safe_call(
                    self.bot.send_message,
                    chat_id=chat_id,
                    text=text,
                    parse_mode="HTML",
                    disable_notification=True,
                    retries=3,
                    base_delay=1.0,
                    max_delay=8.0,
                )
            except Exception as e:
                logger.warning(f"DailyReporter failed to send to {chat_id}: {e}")
