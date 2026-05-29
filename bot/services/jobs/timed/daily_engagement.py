"""Сервис daily engagement — ежедневные события вовлечения в группах."""

import asyncio
import random
from collections import defaultdict
from datetime import datetime, date, time
from typing import Optional, List, Tuple, Dict
from zoneinfo import ZoneInfo

from aiogram import Bot
from sqlalchemy import select, update, or_

from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.services.infra.locale_loader import get_text, get_prompt
from bot.services.llm.client import chat_with_metrics
from bot.services.messaging.messages_store import record_message_metadata
from bot.utils.helpers import escape_html
from config import config
from database.engine import get_session
from database.models import Task, Group, User_reg, User_new, User_group


class DailyEngagementService:
    """Сервис ежедневных событий вовлечения в группах.

    Утром: уведомление о просроченной задаче (8:00-12:00)
    Вечером: поздравление лидера дня (18:00-20:00)
    """

    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    def start(self) -> None:
        if self._task is not None:
            return
        if not config.daily_engagement.enabled:
            logger.info("DailyEngagementService is disabled by config")
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run())
        logger.info("DailyEngagementService started")

    async def stop(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("DailyEngagementService stopped")

    async def _run(self) -> None:
        while True:
            try:
                if self._stop_event and self._stop_event.is_set():
                    return
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=config.daily_engagement.tick_seconds,
                )
                if self._stop_event and self._stop_event.is_set():
                    return
            except asyncio.TimeoutError:
                pass
            except Exception as e:
                logger.warning(f"DailyEngagementService wait loop error: {e}")

            try:
                await self._schedule_daily_events()
                await self._process_due_events()
            except Exception as e:
                logger.error(f"DailyEngagementService process error: {e}")

    def _get_local_now(self) -> datetime:
        tz = ZoneInfo("Europe/Moscow")
        return datetime.now(tz)

    def _get_today_local(self) -> date:
        return self._get_local_now().date()

    def _random_time_in_range(self, start_hour: int, end_hour: int, day: date) -> datetime:
        tz = ZoneInfo("Europe/Moscow")
        hour = random.randint(start_hour, end_hour - 1)
        minute = random.randint(0, 59)
        return datetime.combine(day, time(hour, minute), tzinfo=tz)

    async def _schedule_daily_events(self) -> None:
        today = self._get_today_local()
        async with get_session() as session:
            stmt = select(Group).where(
                or_(
                    Group.daily_events_date.is_(None),
                    Group.daily_events_date < today,
                )
            )
            groups = (await session.execute(stmt)).scalars().all()
            for group in groups:
                group.daily_events_date = today
                group.daily_overdue_alert_at = self._random_time_in_range(
                    config.daily_engagement.morning_start_hour,
                    config.daily_engagement.morning_end_hour,
                    today,
                )
                group.daily_overdue_alert_done = False
                group.daily_overdue_task_id = None
                group.daily_leaderboard_at = self._random_time_in_range(
                    config.daily_engagement.evening_start_hour,
                    config.daily_engagement.evening_end_hour,
                    today,
                )
                group.daily_leaderboard_done = False
                session.add(group)

            if groups:
                logger.info(f"DailyEngagement: scheduled events for {len(groups)} groups")

    async def _process_due_events(self) -> None:
        now = self._get_local_now()
        async with get_session() as session:
            stmt_morning = select(Group).where(
                Group.daily_overdue_alert_at.isnot(None),
                Group.daily_overdue_alert_at <= now,
                Group.daily_overdue_alert_done == False,  # noqa: E712
            )
            morning_groups = list((await session.execute(stmt_morning)).scalars().all())

            stmt_evening = select(Group).where(
                Group.daily_leaderboard_at.isnot(None),
                Group.daily_leaderboard_at <= now,
                Group.daily_leaderboard_done == False,  # noqa: E712
            )
            evening_groups = list((await session.execute(stmt_evening)).scalars().all())

        for group in morning_groups:
            try:
                await self._send_overdue_alert(group)
            except Exception as e:
                logger.warning(f"DailyEngagement: failed to send overdue alert for {group.tg_chat_id}: {e}")

        for group in evening_groups:
            try:
                await self._send_leaderboard(group)
            except Exception as e:
                logger.warning(f"DailyEngagement: failed to send leaderboard for {group.tg_chat_id}: {e}")

    async def _find_most_overdue_task(self, chat_id: int) -> Optional[Task]:
        now = self._get_local_now()
        async with get_session() as session:
            stmt = (
                select(Task)
                .where(
                    Task.chat_id == chat_id,
                    Task.status == "active",
                    Task.expiration.isnot(None),
                    Task.expiration < now,
                )
                .order_by(Task.expiration.asc())
                .limit(1)
            )
            result = await session.execute(stmt)
            return result.scalars().first()

    async def _generate_overdue_message(self, task: Task, chat_style: Optional[str]) -> str:
        task_text = escape_html(task.task or "задача без описания")
        deadline = task.expiration.strftime("%d.%m.%Y %H:%M") if task.expiration else "не указан"
        assignee_name = await self._get_task_assignee_name(task)
        author_name = task.from_ or "автор"

        task_info = f"""
Исполнитель: {assignee_name}
Автор: {author_name}
Задача: {task_text}
Дедлайн был: {deadline}
"""

        if not chat_style:
            chat_style = "Стиль не определён, используй нейтральный дружелюбный тон."

        try:
            prompt = get_prompt("daily_engagement.overdue_task_helper").format(
                task_info=task_info,
                chat_style=chat_style,
            )
        except Exception as e:
            logger.warning(f"Failed to get prompt for overdue task: {e}")
            return get_text("daily_engagement.overdue_alert_fallback").format(
                assignee=assignee_name,
                task=task_text,
                deadline=deadline,
                author=author_name,
            )

        try:
            response = await chat_with_metrics(
                messages=[{"role": "system", "content": prompt}],
                temperature=0.7,
                timeout_s=30,
                source="daily_engagement_overdue",
            )
            if response and response.get("content"):
                return response["content"]
        except Exception as e:
            logger.warning(f"LLM failed for overdue message: {e}")

        return get_text("daily_engagement.overdue_alert_fallback").format(
            assignee=assignee_name,
            task=task_text,
            deadline=deadline,
            author=author_name,
        )

    async def _get_task_assignee_name(self, task: Task) -> str:
        assignees_list = getattr(task, "assignees", None)
        if assignees_list and isinstance(assignees_list, list) and len(assignees_list) > 0:
            first = assignees_list[0]
            if isinstance(first, dict):
                username = first.get("username")
                user_id = first.get("user_id")
                nickname = first.get("nickname")
                if username:
                    return f"@{username}" if not username.startswith("@") else username
                if user_id:
                    return await self._get_user_display_name(user_id, task.chat_id)
                if nickname:
                    return nickname

        if task.to_user_id:
            return await self._get_user_display_name(task.to_user_id, task.chat_id)
        if task.to_:
            return task.to_

        return "исполнитель"

    async def _resolve_user_id_by_username(self, username: str, chat_id: int) -> Optional[int]:
        if not username:
            return None
        clean_username = username.lstrip("@")
        logger.debug(f"DailyEngagement: resolving user_id for username={username} in chat {chat_id}")

        async with get_session() as session:
            stmt = select(User_group.tg_user_id).where(
                User_group.chat_id == chat_id,
                User_group.username == clean_username,
            ).limit(1)
            result = await session.execute(stmt)
            user_id = result.scalar_one_or_none()
            if user_id:
                return user_id

            stmt = select(User_reg.tg_user_id).where(User_reg.username == clean_username).limit(1)
            result = await session.execute(stmt)
            user_id = result.scalar_one_or_none()
            if user_id:
                return user_id

            stmt = select(User_new.tg_user_id).where(User_new.username == clean_username).limit(1)
            result = await session.execute(stmt)
            user_id = result.scalar_one_or_none()
            if user_id:
                return user_id

        logger.warning(f"DailyEngagement: could not resolve user_id for username={username} in chat {chat_id}")
        return None

    async def _get_user_display_name(self, user_id: int, chat_id: int) -> str:
        async with get_session() as session:
            stmt = select(User_group).where(
                User_group.tg_user_id == user_id,
                User_group.chat_id == chat_id,
            ).limit(1)
            result = await session.execute(stmt)
            user_group = result.scalars().first()
            if user_group:
                if user_group.nickname:
                    return user_group.nickname
                if user_group.username:
                    return f"@{user_group.username}"

            stmt = select(User_reg).where(User_reg.tg_user_id == user_id).limit(1)
            result = await session.execute(stmt)
            user_reg = result.scalars().first()
            if user_reg:
                if user_reg.nickname:
                    return user_reg.nickname
                if user_reg.username:
                    return f"@{user_reg.username}"

            stmt = select(User_new).where(User_new.tg_user_id == user_id).limit(1)
            result = await session.execute(stmt)
            user_new = result.scalars().first()
            if user_new:
                if user_new.nickname:
                    return user_new.nickname
                if user_new.username:
                    return f"@{user_new.username}"

        return str(user_id)

    async def _send_overdue_alert(self, group: Group) -> None:
        task = await self._find_most_overdue_task(group.tg_chat_id)
        if not task:
            async with get_session() as session:
                await session.execute(
                    update(Group)
                    .where(Group.tg_chat_id == group.tg_chat_id)
                    .values(daily_overdue_alert_done=True, daily_overdue_task_id=None)
                )
            logger.info(f"DailyEngagement: no overdue tasks for chat {group.tg_chat_id}")
            return

        async with get_session() as session:
            await session.execute(
                update(Group)
                .where(Group.tg_chat_id == group.tg_chat_id)
                .values(daily_overdue_task_id=task.task_id)
            )

        message = await self._generate_overdue_message(task, group.last_llm_text)
        try:
            sent = await safe_call(self.bot.send_message, chat_id=group.tg_chat_id, text=message)
            logger.info(f"DailyEngagement: sent overdue alert to chat {group.tg_chat_id}")
            try:
                await record_message_metadata(sent, text=message, onboarding_stage="overdue_alert")
            except Exception as e:
                logger.warning(f"DailyEngagement: failed to record overdue alert message: {e}")

            async with get_session() as session:
                await session.execute(
                    update(Group).where(Group.tg_chat_id == group.tg_chat_id).values(daily_overdue_alert_done=True)
                )
        except Exception as e:
            logger.error(f"DailyEngagement: failed to send overdue alert to {group.tg_chat_id}: {e}")

    async def _find_daily_leader(self, chat_id: int) -> Optional[Tuple[int, str, int, List[int]]]:
        tz = ZoneInfo("Europe/Moscow")
        today = datetime.now(tz).date()
        today_start = datetime.combine(today, time.min, tzinfo=tz)
        today_end = datetime.combine(today, time.max, tzinfo=tz)

        async with get_session() as session:
            stmt = select(Task).where(
                Task.chat_id == chat_id,
                Task.status == "done",
                Task.updated_at.isnot(None),
                Task.updated_at >= today_start,
                Task.updated_at <= today_end,
            )
            tasks = list((await session.execute(stmt)).scalars().all())
            if not tasks:
                return None

            by_user: Dict[int, List[Task]] = defaultdict(list)
            for task in tasks:
                assignees_list = getattr(task, "assignees", None)
                if assignees_list and isinstance(assignees_list, list):
                    for assignee_obj in assignees_list:
                        if isinstance(assignee_obj, dict):
                            username = assignee_obj.get("username")
                            uid = assignee_obj.get("user_id")
                            nickname = assignee_obj.get("nickname")
                            if username:
                                resolved_uid = await self._resolve_user_id_by_username(username, chat_id)
                                if resolved_uid:
                                    by_user[resolved_uid].append(task)
                            elif uid:
                                by_user[int(uid)].append(task)
                            elif nickname:
                                resolved_uid = await self._resolve_user_id_by_username(nickname, chat_id)
                                if resolved_uid:
                                    by_user[resolved_uid].append(task)
                elif task.to_user_id:
                    by_user[task.to_user_id].append(task)

            if not by_user:
                return None

            leader_id = max(by_user, key=lambda uid: len(by_user[uid]))
            leader_tasks = by_user[leader_id]
            count = len(leader_tasks)
            task_ids = [task.task_id for task in leader_tasks]
            display_name = await self._get_user_display_name(leader_id, chat_id)
            return (leader_id, display_name, count, task_ids)

    def _format_tasks_word(self, count: int) -> str:
        if count % 10 == 1 and count % 100 != 11:
            return "задачу"
        if 2 <= count % 10 <= 4 and (count % 100 < 10 or count % 100 >= 20):
            return "задачи"
        return "задач"

    async def _send_leaderboard(self, group: Group) -> None:
        leader = await self._find_daily_leader(group.tg_chat_id)
        if not leader:
            async with get_session() as session:
                await session.execute(
                    update(Group).where(Group.tg_chat_id == group.tg_chat_id).values(daily_leaderboard_done=True)
                )
            logger.info(f"DailyEngagement: no leader for chat {group.tg_chat_id}")
            return

        _user_id, display_name, count, closed_task_ids = leader
        morning_task_id = group.daily_overdue_task_id
        is_redemption = morning_task_id and morning_task_id in closed_task_ids
        tasks_word = self._format_tasks_word(count)

        if is_redemption:
            text = get_text("daily_engagement.leaderboard_winner_redeemed").format(
                winner=display_name,
                count=count,
                tasks_word=tasks_word,
            )
        else:
            text = get_text("daily_engagement.leaderboard_winner").format(
                winner=display_name,
                count=count,
                tasks_word=tasks_word,
            )

        try:
            await safe_call(self.bot.send_message, chat_id=group.tg_chat_id, text=text)
            logger.info(f"DailyEngagement: sent leaderboard to chat {group.tg_chat_id}")
            async with get_session() as session:
                await session.execute(
                    update(Group).where(Group.tg_chat_id == group.tg_chat_id).values(daily_leaderboard_done=True)
                )
        except Exception as e:
            logger.error(f"DailyEngagement: failed to send leaderboard to {group.tg_chat_id}: {e}")
