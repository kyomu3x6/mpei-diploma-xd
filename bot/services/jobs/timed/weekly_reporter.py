import asyncio
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Optional, Dict, List

from aiogram import Bot
from sqlalchemy import select

from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.services.infra.locale_loader import get_text
from database.engine import get_session
from database.models import Task


class WeeklyReporter:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    def start(self) -> None:
        if self._task is not None:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run())
        logger.info("WeeklyReporter started")

    async def stop(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("WeeklyReporter stopped")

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
                logger.warning(f"WeeklyReporter wait loop error: {e}")

            try:
                await self._send_reports()
            except Exception as e:
                logger.error(f"WeeklyReporter send error: {e}")

    def _seconds_until_next_run(self) -> float:
        now_local = datetime.now().astimezone()
        days_ahead = (4 - now_local.weekday()) % 7
        target = (now_local + timedelta(days=days_ahead)).replace(
            hour=19, minute=0, second=0, microsecond=0
        )
        if target <= now_local:
            target += timedelta(days=7)
        return (target - now_local).total_seconds()

    async def _fetch_weekly_data_grouped(self) -> Dict[int, Dict[str, List[Task]]]:
        now_local = datetime.now().astimezone()
        week_start_local = (now_local - timedelta(days=now_local.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

        async with get_session() as session:
            closed_q = select(Task).where(
                Task.status == "done",
                Task.expiration != None,
                Task.expiration >= week_start_local,
            )
            overdue_q = select(Task).where(
                Task.expiration != None,
                Task.expiration <= now_local,
                Task.expiration >= week_start_local,
                Task.status == "active",
            )

            closed_tasks = list((await session.execute(closed_q)).scalars().all())
            overdue_tasks = list((await session.execute(overdue_q)).scalars().all())

        by_chat: Dict[int, Dict[str, List[Task]]] = defaultdict(lambda: {"closed": [], "overdue": []})
        for task in closed_tasks:
            if task.chat_id:
                by_chat[task.chat_id]["closed"].append(task)
        for task in overdue_tasks:
            if task.chat_id:
                by_chat[task.chat_id]["overdue"].append(task)
        return by_chat

    def _fmt_td(self, td: timedelta) -> str:
        total = int(abs(td.total_seconds()))
        d, r = divmod(total, 86400)
        h, r = divmod(r, 3600)
        m, _ = divmod(r, 60)
        parts = []
        if d:
            parts.append(f"{d}д")
        if h:
            parts.append(f"{h}ч")
        if m:
            parts.append(f"{m}м")
        return " ".join(parts) or "менее минуты"

    def _build_report_text(self, tasks_closed: List[Task], tasks_overdue: List[Task]) -> str:
        now_local = datetime.now().astimezone()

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

        def _format_date(exp: Optional[datetime]) -> str:
            if not exp:
                return ""
            try:
                dt = exp
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=now_local.tzinfo)
                else:
                    dt = dt.astimezone(now_local.tzinfo)
                return dt.strftime('%d.%m')
            except Exception:
                return ""

        def _priority_emoji(priority: Optional[str]) -> str:
            pr = (priority or "").strip().lower()
            if pr == "высокий":
                return "📕"
            if pr == "средний":
                return "📗"
            if pr == "низкий":
                return "📒"
            return ""

        def _format_two_line(task: Task, idx: int, include_overdue: bool) -> str:
            title = _collapse_and_trim(getattr(task, "task", "") or "")
            emoji = _priority_emoji(getattr(task, "priority", None))
            first_line = f"{idx}) {title}{(' ' + emoji) if emoji else ''}"

            parts: List[str] = []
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
                parts.append(assignees_display)
            date_text = _format_date(getattr(task, "expiration", None))
            if date_text:
                if parts:
                    parts.append("•")
                parts.append(f"до {date_text}")
            if include_overdue:
                exp = getattr(task, "expiration", None)
                try:
                    if exp:
                        dt = exp
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=now_local.tzinfo)
                        else:
                            dt = dt.astimezone(now_local.tzinfo)
                        overdue_by = self._fmt_td(now_local - dt)
                        if parts:
                            parts.append("•")
                        parts.append(f"просрочка {overdue_by}")
                except Exception:
                    pass
            if parts:
                return f"{first_line}\n   {' '.join(parts)}"
            return first_line

        lines: List[str] = []
        lines.append(get_text("reports.weekly_intro"))
        lines.append("")
        lines.append(get_text("reports.weekly_closed_header").format(n=len(tasks_closed)))
        if tasks_closed:
            closed_blocks = [_format_two_line(t, idx, include_overdue=False) for idx, t in enumerate(tasks_closed, start=1)]
            lines.append("")
            lines.append("\n\n".join(closed_blocks))
            lines.append("")
        else:
            lines.append("")
            lines.append(get_text("reports.weekly_closed_none"))
            lines.append("")

        lines.append(get_text("reports.weekly_overdue_header").format(n=len(tasks_overdue)))
        if tasks_overdue:
            overdue_blocks = [_format_two_line(t, idx, include_overdue=True) for idx, t in enumerate(tasks_overdue, start=1)]
            lines.append("")
            lines.append("\n\n".join(overdue_blocks))
        else:
            lines.append("")
            lines.append(get_text("reports.weekly_overdue_none"))
        return "\n".join(lines).rstrip()

    async def _send_reports(self) -> None:
        groups = await self._fetch_weekly_data_grouped()
        if not groups:
            logger.info("WeeklyReporter: nothing to report")
            return

        for chat_id, data in groups.items():
            try:
                text = self._build_report_text(data.get("closed", []), data.get("overdue", []))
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
                logger.warning(f"WeeklyReporter failed to send to {chat_id}: {e}")
