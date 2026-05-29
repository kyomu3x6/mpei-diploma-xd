import asyncio
from collections import defaultdict
import re
from datetime import date, datetime, time, timedelta
from typing import Awaitable, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from aiogram import Bot
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from bot.keyboards.inline import (
    get_deadline_hour_reminder_keyboard,
    get_overdue_reminder_keyboard,
)
from bot.services.analytics.metrics import record_task_event
from bot.services.infra.locale_loader import get_text
from bot.services.llm.validator import llm_style_creator
from bot.utils.helpers import escape_html, format_duration, format_group_link, truncate_task_text
from bot.utils.logger import logger
from bot.utils.retry import safe_call
from config import config
from database.engine import engine, get_session
from database.models import Group, Task, TaskMetricEvent, User_new, User_reg


_URL_RE = re.compile(r"(https?://[^\s\"<>]+|tg://[^\s\"<>]+)")


def _extract_urls(text: str) -> set[str]:
    if not text:
        return set()
    return set(_URL_RE.findall(text))


def _urls_preserved(base_text: str, styled_text: str) -> bool:
    """Возвращает True, если все URL из base_text сохранились в styled_text."""
    base_urls = _extract_urls(base_text)
    if not base_urls:
        return True
    styled_urls = _extract_urls(styled_text or "")
    return base_urls.issubset(styled_urls)


def count_business_days(start_dt: Optional[datetime], end_dt: Optional[datetime]) -> int:
    """Количество рабочих дней между датами (пн-пт, включая границы)."""
    if not start_dt or not end_dt:
        return 0
    start_date = start_dt.date()
    end_date = end_dt.date()
    if end_date < start_date:
        return 0
    days = 0
    cursor = start_date
    while cursor <= end_date:
        if cursor.weekday() < 5:
            days += 1
        cursor += timedelta(days=1)
    return days


class DeadlineReminder:
    _MORNING_BATCH_LOCK_ID = 7_101_001
    _WEEKLY_BATCH_LOCK_ID = 7_101_002

    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._last_run_utc: Optional[datetime] = None
        self._last_morning_run_date: Optional[date] = None
        self._last_weekly_run_key: Optional[Tuple[int, int]] = None

    def start(self) -> None:
        if self._task is not None:
            return
        if not config.deadline.enabled:
            logger.info("DeadlineReminder is disabled by config")
            return
        self._stop_event = asyncio.Event()
        # инициализируем точку отсчёта, чтобы не рассылать задним числом
        self._last_run_utc = datetime.now().astimezone()
        self._task = asyncio.create_task(self._run())
        logger.info("DeadlineReminder started")

    async def stop(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("DeadlineReminder stopped")

    async def _run(self) -> None:
        while True:
            try:
                if self._stop_event and self._stop_event.is_set():
                    return
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=max(1, int(config.deadline.tick_seconds))
                )
                if self._stop_event and self._stop_event.is_set():
                    return
            except asyncio.TimeoutError:
                # тик
                pass
            except Exception as e:
                logger.warning(f"DeadlineReminder wait loop error: {e}")

            try:
                await self._send_reminders()
            except Exception as e:
                logger.error(f"DeadlineReminder send error: {e}")

    async def _send_reminders(self) -> None:
        # Общая обвязка: вычислить окно тика и выполнить все сценарии
        now_utc = datetime.now().astimezone()
        prev_utc = self._last_run_utc or now_utc - timedelta(seconds=int(config.deadline.tick_seconds))

        await self._process_reminder_window(
            now_utc=now_utc,
            prev_utc=prev_utc,
            offset=timedelta(days=1),
            kind="day",
        )
        await self._process_reminder_window(
            now_utc=now_utc,
            prev_utc=prev_utc,
            offset=timedelta(hours=1),
            kind="hour",
        )
        if config.deadline.overdue_24h_enabled:
            await self._process_reminder_window(
                now_utc=now_utc,
                prev_utc=prev_utc,
                offset=timedelta(hours=-24),
                kind="overdue_24h",
            )
        if config.deadline.overdue_48h_enabled:
            await self._process_reminder_window(
                now_utc=now_utc,
                prev_utc=prev_utc,
                offset=timedelta(hours=-48),
                kind="overdue_48h_author",
            )

        local_now = self._local_now()
        await self._check_and_run_morning(local_now)
        await self._check_and_run_weekly(local_now)

        self._last_run_utc = now_utc

    async def _process_reminder_window(self, now_utc: datetime, prev_utc: datetime, offset: timedelta, kind: str) -> None:
        """
        Обрабатывает окно напоминаний для заданного смещения дедлайна.

        kind: day | hour | overdue_24h | overdue_48h_author
        """
        start = prev_utc + offset
        end = now_utc + offset
        reminded_field_by_kind = {
            "day": "reminded_minus1d_at",
            "hour": "reminded_minus1h_at",
            "overdue_24h": "reminded_overdue_24h_at",
            "overdue_48h_author": "reminded_overdue_48h_at",
        }
        reminded_field = reminded_field_by_kind.get(kind)
        if not reminded_field:
            logger.warning("DeadlineReminder(%s): unknown kind", kind)
            return

        async with get_session() as session:
            stmt = select(Task).where(
                Task.status == "active",
                Task.expiration != None,  # noqa: E711
                getattr(Task, reminded_field) == None,  # noqa: E711
                Task.expiration > start,
                Task.expiration <= end,
            )
            res = await session.execute(stmt)
            tasks: List[Task] = list(res.scalars().all())
        total_found = len(tasks)

        if not tasks:
            return

        sent_task_ids: List[int] = []
        grouped: Dict[int, List[Task]] = defaultdict(list)
        for task in tasks:
            grouped[int(task.chat_id or 0)].append(task)
        send_failures = 0
        for chat_id, items in grouped.items():
            group_name, group_invite_link = await self._resolve_group(chat_id if chat_id != 0 else None)
            for task in items:
                try:
                    sent = await self._send_task_reminder(
                        task=task,
                        kind=kind,
                        chat_id=chat_id if chat_id != 0 else None,
                        group_name=group_name,
                        group_invite_link=group_invite_link,
                    )
                    if sent and task.task_id:
                        sent_task_ids.append(task.task_id)
                except Exception as e:
                    send_failures += 1
                    logger.warning(f"DeadlineReminder({kind}) failed to send to {chat_id}: {e}")

        if sent_task_ids:
            try:
                async with get_session() as session:
                    result = await session.execute(
                        update(Task)
                        .where(Task.task_id.in_(sent_task_ids))
                        .where(getattr(Task, reminded_field) == None)  # noqa: E711
                        .values(**{reminded_field: now_utc})
                    )
                logger.info(
                    "deadline_reminder.flags.updated kind=%s field=%s rows=%s",
                    kind,
                    reminded_field,
                    result.rowcount,
                )
            except Exception as e:
                logger.warning(f"DeadlineReminder({kind}) failed to update reminded flags: {e}")

        logger.info(
            "deadline_reminder.window.processed kind=%s start=%s end=%s found=%d sent=%d failures=%d grouped_chats=%d",
            kind,
            start.isoformat(),
            end.isoformat(),
            total_found,
            len(sent_task_ids),
            send_failures,
            len(grouped),
        )

    async def _send_task_reminder(
        self,
        task: Task,
        kind: str,
        chat_id: Optional[int],
        group_name: str,
        group_invite_link: Optional[str],
    ) -> bool:
        dm_chat_ids, assignee = await self._resolve_task_assignees(task)
        pm = (task.from_ or "руководителю").strip()
        pm_text = pm if pm.startswith("@") else f"руководителю {pm}"
        pr_ru = self._priority_ru(task.priority)
        pr_part = f' с приоритетом "{pr_ru}"' if pr_ru else ""
        formatted_group = format_group_link(group_name, group_invite_link, is_private=True)
        now_ts = datetime.now().astimezone()
        overdue_seconds = int(max(0, (now_ts - task.expiration).total_seconds())) if task.expiration else 0
        overdue_time = format_duration(overdue_seconds)

        if kind == "overdue_48h_author":
            if not task.user:
                return False
            base = get_text("reminders.overdue_48h_author_dm").format(
                executor=assignee or "исполнитель",
                overdue_time=overdue_time,
                task=task.task or "",
            )
            styled = await llm_style_creator(base, int(task.user))
            text_to_send = (styled or "").strip() or base
            await safe_call(
                self.bot.send_message,
                chat_id=int(task.user),
                text=text_to_send,
                parse_mode="HTML",
                retries=3,
                base_delay=1.0,
                max_delay=8.0,
            )
            await self._record_metric_event(task, int(task.user), "deadline_over48_sent", {"kind": kind})
            return True

        if not dm_chat_ids:
            return False

        if kind == "overdue_24h":
            success_any = False
            for dm_id in dm_chat_ids:
                base = get_text("reminders.overdue_24h_dm").format(
                    overdue_time=overdue_time,
                    task=task.task or "",
                )
                keyboard = get_overdue_reminder_keyboard(int(task.task_id), int(dm_id))
                await safe_call(
                    self.bot.send_message,
                    chat_id=int(dm_id),
                    text=base,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                    retries=3,
                    base_delay=1.0,
                    max_delay=8.0,
                )
                await self._record_metric_event(task, int(dm_id), "deadline_over24_sent", {"kind": kind})
                success_any = True
            return success_any

        # day/hour: group + dm (как раньше), но hour в DM с кнопками
        if chat_id is not None:
            if kind == "day":
                group_base = get_text("reminders.deadline_day_before").format(
                    assignee=assignee,
                    task=truncate_task_text(task.task),
                    priority_part=pr_part,
                    pm_text=pm_text,
                )
            else:
                group_base = get_text("reminders.deadline_hour_before").format(
                    assignee=assignee,
                    task=truncate_task_text(task.task),
                    priority_part=pr_part,
                    pm_text=pm_text,
                )
            styled_group = await llm_style_creator(group_base, chat_id)
            group_text = (styled_group or "").strip() or group_base
            await safe_call(
                self.bot.send_message,
                chat_id=chat_id,
                text=group_text,
                retries=3,
                base_delay=1.0,
                max_delay=8.0,
            )

            if kind in {"day", "hour"} and chat_id < 0:
                await self._schedule_link_nudge(chat_id, task, dm_chat_ids, kind)

        success_any = False
        for dm_id in dm_chat_ids:
            if kind == "day":
                dm_base = get_text("reminders.deadline_day_before_dm").format(
                    assignee=assignee,
                    task=task.task,
                    priority_part=pr_part,
                    pm_text=pm_text,
                    group_name=formatted_group,
                )
                keyboard = None
            else:
                dm_base = get_text("reminders.deadline_hour_before_dm").format(
                    assignee=assignee,
                    task=task.task,
                    priority_part=pr_part,
                    pm_text=pm_text,
                    group_name=formatted_group,
                )
                keyboard = get_deadline_hour_reminder_keyboard(int(task.task_id), int(dm_id))

            styled_dm = await llm_style_creator(dm_base, chat_id or dm_id)
            dm_text = (styled_dm or "").strip() or dm_base
            if not _urls_preserved(dm_base, dm_text):
                dm_text = dm_base

            await safe_call(
                self.bot.send_message,
                chat_id=int(dm_id),
                text=dm_text,
                parse_mode="HTML",
                reply_markup=keyboard,
                retries=3,
                base_delay=1.0,
                max_delay=8.0,
            )
            await self._record_metric_event(
                task,
                int(dm_id),
                "deadline_hour_sent" if kind == "hour" else "deadline_day_sent",
                {"kind": kind},
            )
            success_any = True
        return success_any

    async def _resolve_group(self, chat_id: Optional[int]) -> Tuple[str, Optional[str]]:
        if chat_id is None:
            return "личный чат", None
        try:
            async with get_session() as session:
                group_res = await session.execute(select(Group).where(Group.tg_chat_id == chat_id).limit(1))
                group = group_res.scalars().first()
                if not group:
                    return str(chat_id), None
                return group.tg_group_name or str(chat_id), group.invite_link
        except Exception:
            return str(chat_id), None

    async def _resolve_task_assignees(self, task: Task) -> Tuple[List[int], str]:
        assignees_list = getattr(task, "assignees", None)
        dm_chat_ids: List[int] = []
        assignee = (task.to_ or "").strip()
        if assignees_list and isinstance(assignees_list, list):
            labels: List[str] = []
            for assignee_obj in assignees_list:
                if not isinstance(assignee_obj, dict):
                    continue
                uid = assignee_obj.get("user_id")
                username = (assignee_obj.get("username") or "").strip()
                nickname = (assignee_obj.get("nickname") or "").strip()
                if username:
                    labels.append(username if username.startswith("@") else f"@{username}")
                elif nickname:
                    labels.append(nickname)
                elif uid is not None:
                    labels.append(str(uid))

                if uid is None:
                    continue
                try:
                    dm_chat_ids.append(int(uid))
                except (ValueError, TypeError):
                    pass
            assignee = ", ".join(labels) if labels else assignee
        else:
            if task.to_user_id:
                dm_chat_ids.append(int(task.to_user_id))
            elif assignee:
                resolved = await self._resolve_user_id_by_username(assignee)
                if resolved:
                    dm_chat_ids.append(resolved)

        deduped: List[int] = []
        seen = set()
        for uid in dm_chat_ids:
            if uid in seen:
                continue
            seen.add(uid)
            deduped.append(uid)
        return deduped, assignee or "исполнитель"

    async def _resolve_user_id_by_username(self, assignee: str) -> Optional[int]:
        username = assignee.strip()
        if not username:
            return None
        async with get_session() as session:
            reg_res = await session.execute(
                select(User_reg).where(func.lower(User_reg.username) == username.lstrip("@").lower()).limit(1)
            )
            reg_user = reg_res.scalars().first()
            if reg_user:
                return int(reg_user.tg_user_id)
            new_res = await session.execute(
                select(User_new)
                .where(func.concat("@", func.lower(User_new.username)) == username.lower())
                .limit(1)
            )
            new_user = new_res.scalars().first()
            if new_user:
                return int(new_user.tg_user_id)
        return None

    async def _schedule_link_nudge(self, chat_id: int, task: Task, dm_chat_ids: List[int], kind: str) -> None:
        try:
            primary_assignee_id = int(dm_chat_ids[0]) if dm_chat_ids else None
            if not primary_assignee_id:
                return
            now_ts = datetime.now().astimezone()
            async with get_session() as session:
                recent_sent = (
                    await session.execute(
                        select(TaskMetricEvent.id)
                        .where(
                            TaskMetricEvent.chat_id == int(chat_id),
                            TaskMetricEvent.event_type == "deadline_link_nudge_sent",
                            TaskMetricEvent.created_at >= (now_ts - timedelta(days=2)),
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if recent_sent:
                    return

                due_at = now_ts + timedelta(minutes=15)
                ins = (
                    pg_insert(TaskMetricEvent)
                    .values(
                        task_id=task.task_id,
                        user_id=int(primary_assignee_id),
                        chat_id=int(chat_id),
                        event_type="deadline_link_nudge",
                        status="scheduled",
                        expiration=due_at,
                        source="deadline_reminder",
                        payload={"kind": kind, "trigger": "deadline_reminder", "triggered_at": now_ts.isoformat()},
                        created_at=now_ts,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[TaskMetricEvent.chat_id],
                        index_where=text("event_type = 'deadline_link_nudge' AND status = 'scheduled'"),
                    )
                    .returning(TaskMetricEvent.id)
                )
                await session.execute(ins)
        except Exception as e:
            logger.warning("DeadlineReminder(%s) failed to schedule link nudge: %s", kind, e)

    async def _check_and_run_morning(self, local_now: datetime) -> None:
        if not config.deadline.morning_enabled:
            return
        target = time(hour=config.deadline.morning_hour, minute=config.deadline.morning_minute)
        if self._last_morning_run_date == local_now.date():
            return
        if local_now.time() < target:
            return
        try:
            await self._run_with_advisory_lock(
                lock_id=self._MORNING_BATCH_LOCK_ID,
                lock_name="morning",
                operation=lambda: self._process_morning_today_reminders(local_now),
            )
        except Exception as e:
            logger.error("deadline_reminder.morning.failed date=%s err=%s", local_now.date().isoformat(), e, exc_info=True)
        finally:
            # Блокируем повторный автозапуск в тот же день даже при частичном падении батча.
            self._last_morning_run_date = local_now.date()

    async def _check_and_run_weekly(self, local_now: datetime) -> None:
        if not config.deadline.weekly_enabled:
            return
        if local_now.weekday() != 0:
            return
        iso = local_now.isocalendar()
        week_key = (iso.year, iso.week)
        if self._last_weekly_run_key == week_key:
            return
        target = time(hour=config.deadline.weekly_hour, minute=config.deadline.weekly_minute)
        if local_now.time() < target:
            return
        await self._run_with_advisory_lock(
            lock_id=self._WEEKLY_BATCH_LOCK_ID,
            lock_name="weekly",
            operation=lambda: self._process_weekly_big_tasks_reminders(local_now),
        )
        self._last_weekly_run_key = week_key

    async def _run_with_advisory_lock(
        self,
        lock_id: int,
        lock_name: str,
        operation: Callable[[], Awaitable[None]],
    ) -> None:
        async with engine.connect() as conn:
            lock_res = await conn.execute(text("SELECT pg_try_advisory_lock(:lock_id)"), {"lock_id": lock_id})
            is_locked = bool(lock_res.scalar())
            if not is_locked:
                logger.info("deadline_reminder.%s.skip lock=busy", lock_name)
                return
            try:
                await operation()
            finally:
                await conn.execute(text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": lock_id})

    async def _process_morning_today_reminders(self, now_dt: datetime) -> None:
        local_tz = now_dt.tzinfo or self._local_now().tzinfo
        day_start = datetime.combine(now_dt.date(), time.min, tzinfo=local_tz)
        day_end = day_start + timedelta(days=1)
        tasks = await self._fetch_morning_tasks(day_start=day_start, day_end=day_end)
        total_found = len(tasks)
        sent_tasks = 0
        failed_tasks = 0
        for task in tasks:
            try:
                dm_ids, _assignee = await self._resolve_task_assignees(task)
                if not dm_ids:
                    continue
                group_name, invite = await self._resolve_group(task.chat_id)
                formatted_group = format_group_link(group_name, invite, is_private=True)
                pr_ru = self._priority_ru(task.priority)
                pr_part = f' с приоритетом "{pr_ru}"' if pr_ru else ""
                deadline_label = task.expiration.astimezone(local_tz).strftime("%d.%m %H:%M") if task.expiration else "-"
                message = get_text("reminders.morning_today_dm").format(
                    task=escape_html(task.task or ""),
                    deadline=deadline_label,
                    priority_part=pr_part,
                    group_name=formatted_group,
                )

                sent_to_any_dm = False
                for dm_id in dm_ids:
                    try:
                        await safe_call(
                            self.bot.send_message,
                            chat_id=int(dm_id),
                            text=message,
                            parse_mode="HTML",
                            retries=3,
                            base_delay=1.0,
                            max_delay=8.0,
                        )
                        await self._record_metric_event(task, int(dm_id), "deadline_morning_sent", {"kind": "morning"})
                        sent_to_any_dm = True
                    except Exception as e:
                        logger.warning(
                            "deadline_reminder.morning.task_send_failed task_id=%s dm_id=%s err=%s",
                            task.task_id,
                            dm_id,
                            e,
                        )
                if sent_to_any_dm and task.task_id:
                    await self._mark_task_morning_reminded(int(task.task_id), now_dt.astimezone())
                    sent_tasks += 1
                elif dm_ids:
                    failed_tasks += 1
            except Exception as e:
                failed_tasks += 1
                logger.warning("deadline_reminder.morning.task_failed task_id=%s err=%s", task.task_id, e)

        logger.info(
            "deadline_reminder.morning.processed date=%s found=%d sent=%d failed=%d",
            now_dt.date().isoformat(),
            total_found,
            sent_tasks,
            failed_tasks,
        )

    async def _fetch_morning_tasks(self, day_start: datetime, day_end: datetime) -> List[Task]:
        async with get_session() as session:
            tasks = list(
                (
                    await session.execute(
                        select(Task).where(
                            Task.status == "active",
                            Task.expiration != None,  # noqa: E711
                            Task.reminded_morning_at == None,  # noqa: E711
                            Task.expiration >= day_start,
                            Task.expiration < day_end,
                        )
                    )
                ).scalars().all()
            )
        return tasks

    async def _mark_task_morning_reminded(self, task_id: int, reminded_at: datetime) -> None:
        async with get_session() as session:
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .where(Task.reminded_morning_at == None)  # noqa: E711
                .values(reminded_morning_at=reminded_at)
            )

    async def _process_weekly_big_tasks_reminders(self, now_dt: datetime) -> None:
        local_tz = now_dt.tzinfo or self._local_now().tzinfo
        week_start = datetime.combine((now_dt - timedelta(days=now_dt.weekday())).date(), time.min, tzinfo=local_tz)
        week_end = week_start + timedelta(days=7)
        sent_task_ids: List[int] = []
        async with get_session() as session:
            tasks = list(
                (
                    await session.execute(
                        select(Task).where(
                            Task.status == "active",
                            Task.expiration != None,  # noqa: E711
                            Task.created_at != None,  # noqa: E711
                            Task.reminded_weekly_at == None,  # noqa: E711
                            Task.expiration >= week_start,
                            Task.expiration < week_end,
                        )
                    )
                ).scalars().all()
            )
        for task in tasks:
            business_days = count_business_days(task.created_at, task.expiration)
            if business_days <= int(config.deadline.weekly_min_business_days):
                continue
            dm_ids, _assignee = await self._resolve_task_assignees(task)
            if not dm_ids:
                continue
            group_name, invite = await self._resolve_group(task.chat_id)
            formatted_group = format_group_link(group_name, invite, is_private=True)
            pr_ru = self._priority_ru(task.priority)
            pr_part = f' с приоритетом "{pr_ru}"' if pr_ru else ""
            deadline_label = task.expiration.astimezone(local_tz).strftime("%d.%m %H:%M") if task.expiration else "-"
            message = get_text("reminders.weekly_big_task_dm").format(
                task=task.task or "",
                deadline=deadline_label,
                priority_part=pr_part,
                group_name=formatted_group,
            )
            for dm_id in dm_ids:
                await safe_call(
                    self.bot.send_message,
                    chat_id=int(dm_id),
                    text=message,
                    parse_mode="HTML",
                    retries=3,
                    base_delay=1.0,
                    max_delay=8.0,
                )
                await self._record_metric_event(task, int(dm_id), "deadline_weekly_sent", {"kind": "weekly"})
            if task.task_id:
                sent_task_ids.append(task.task_id)
        if sent_task_ids:
            async with get_session() as session:
                await session.execute(
                    update(Task)
                    .where(Task.task_id.in_(sent_task_ids))
                    .where(Task.reminded_weekly_at == None)  # noqa: E711
                    .values(reminded_weekly_at=now_dt.astimezone())
                )
        logger.info("deadline_reminder.weekly sent=%d", len(sent_task_ids))

    async def _record_metric_event(self, task: Task, user_id: int, event_type: str, payload: dict) -> None:
        try:
            async with get_session() as session:
                await record_task_event(
                    session,
                    event_type=event_type,
                    task_id=task.task_id,
                    user_id=user_id,
                    chat_id=task.chat_id,
                    status=task.status,
                    priority=task.priority,
                    expiration=task.expiration,
                    to_=task.to_,
                    task_text=task.task,
                    source="deadline_reminder",
                    payload=payload,
                    created_at=datetime.now().astimezone(),
                )
        except Exception as e:
            logger.warning("deadline_reminder.metric_failed event=%s task_id=%s err=%s", event_type, task.task_id, e)

    def _local_now(self) -> datetime:
        tz_name = "Europe/Moscow"
        try:
            return datetime.now(ZoneInfo(tz_name))
        except Exception:
            return datetime.now().astimezone()

    def _priority_ru(self, pr: Optional[str]) -> str:
        if not pr:
            return ""
        p = (pr or "").strip().lower()
        if p == "high":
            return "высокий"
        if p == "medium":
            return "средний"
        if p == "low":
            return "низкий"
        return ""
