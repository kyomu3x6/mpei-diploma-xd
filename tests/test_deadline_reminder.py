import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from bot.services.jobs.timed.deadline_reminder import DeadlineReminder, count_business_days
from config import config


class DeadlineReminderLogicTests(unittest.IsolatedAsyncioTestCase):
    def test_count_business_days_excludes_weekends(self) -> None:
        tz = ZoneInfo("Europe/Moscow")
        start = datetime(2026, 2, 2, 10, 0, tzinfo=tz)  # Monday
        end = datetime(2026, 2, 8, 10, 0, tzinfo=tz)  # Sunday
        self.assertEqual(count_business_days(start, end), 5)

    def test_count_business_days_handles_inverted_dates(self) -> None:
        tz = ZoneInfo("Europe/Moscow")
        start = datetime(2026, 2, 10, 10, 0, tzinfo=tz)
        end = datetime(2026, 2, 2, 10, 0, tzinfo=tz)
        self.assertEqual(count_business_days(start, end), 0)

    async def test_morning_batch_runs_once_per_day(self) -> None:
        tz = ZoneInfo("Europe/Moscow")
        svc = DeadlineReminder(bot=object())  # type: ignore[arg-type]
        svc._process_morning_today_reminders = AsyncMock()  # type: ignore[method-assign]
        async def _run_under_lock(lock_id: int, lock_name: str, operation):  # type: ignore[no-untyped-def]
            await operation()
        svc._run_with_advisory_lock = AsyncMock(side_effect=_run_under_lock)  # type: ignore[method-assign]

        old_enabled = config.deadline.morning_enabled
        old_hour = config.deadline.morning_hour
        old_minute = config.deadline.morning_minute
        config.deadline.morning_enabled = True
        config.deadline.morning_hour = 9
        config.deadline.morning_minute = 0
        try:
            now = datetime(2026, 2, 3, 9, 1, tzinfo=tz)
            await svc._check_and_run_morning(now)
            await svc._check_and_run_morning(now)
        finally:
            config.deadline.morning_enabled = old_enabled
            config.deadline.morning_hour = old_hour
            config.deadline.morning_minute = old_minute

        self.assertEqual(svc._process_morning_today_reminders.await_count, 1)
        self.assertEqual(svc._run_with_advisory_lock.await_count, 1)  # type: ignore[attr-defined]

    async def test_morning_guard_blocks_retry_loop_after_exception(self) -> None:
        tz = ZoneInfo("Europe/Moscow")
        svc = DeadlineReminder(bot=object())  # type: ignore[arg-type]
        svc._run_with_advisory_lock = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

        old_enabled = config.deadline.morning_enabled
        old_hour = config.deadline.morning_hour
        old_minute = config.deadline.morning_minute
        config.deadline.morning_enabled = True
        config.deadline.morning_hour = 9
        config.deadline.morning_minute = 0
        try:
            now = datetime(2026, 2, 4, 9, 1, tzinfo=tz)
            await svc._check_and_run_morning(now)
            await svc._check_and_run_morning(now)
        finally:
            config.deadline.morning_enabled = old_enabled
            config.deadline.morning_hour = old_hour
            config.deadline.morning_minute = old_minute

        self.assertEqual(svc._run_with_advisory_lock.await_count, 1)  # type: ignore[attr-defined]

    async def test_weekly_batch_runs_only_on_monday_once(self) -> None:
        tz = ZoneInfo("Europe/Moscow")
        svc = DeadlineReminder(bot=object())  # type: ignore[arg-type]
        svc._process_weekly_big_tasks_reminders = AsyncMock()  # type: ignore[method-assign]
        async def _run_under_lock(lock_id: int, lock_name: str, operation):  # type: ignore[no-untyped-def]
            await operation()
        svc._run_with_advisory_lock = AsyncMock(side_effect=_run_under_lock)  # type: ignore[method-assign]

        old_enabled = config.deadline.weekly_enabled
        old_hour = config.deadline.weekly_hour
        old_minute = config.deadline.weekly_minute
        config.deadline.weekly_enabled = True
        config.deadline.weekly_hour = 9
        config.deadline.weekly_minute = 0
        try:
            monday = datetime(2026, 2, 2, 9, 5, tzinfo=tz)
            tuesday = datetime(2026, 2, 3, 9, 5, tzinfo=tz)
            await svc._check_and_run_weekly(monday)
            await svc._check_and_run_weekly(monday)
            await svc._check_and_run_weekly(tuesday)
        finally:
            config.deadline.weekly_enabled = old_enabled
            config.deadline.weekly_hour = old_hour
            config.deadline.weekly_minute = old_minute

        self.assertEqual(svc._process_weekly_big_tasks_reminders.await_count, 1)
        self.assertEqual(svc._run_with_advisory_lock.await_count, 1)  # type: ignore[attr-defined]

    async def test_morning_partial_failure_marks_only_successful_tasks(self) -> None:
        tz = ZoneInfo("Europe/Moscow")
        now = datetime(2026, 2, 3, 9, 5, tzinfo=tz)
        bot = SimpleNamespace(send_message=AsyncMock())
        svc = DeadlineReminder(bot=bot)  # type: ignore[arg-type]

        task_ok = SimpleNamespace(
            task_id=1,
            chat_id=-1001,
            priority="high",
            expiration=datetime(2026, 2, 3, 18, 0, tzinfo=tz),
            task="Сделать <b>отчет</b>",
        )
        task_fail = SimpleNamespace(
            task_id=2,
            chat_id=-1001,
            priority="low",
            expiration=datetime(2026, 2, 3, 19, 0, tzinfo=tz),
            task="Сверить цифры",
        )

        svc._fetch_morning_tasks = AsyncMock(return_value=[task_ok, task_fail])  # type: ignore[method-assign]
        svc._resolve_task_assignees = AsyncMock(side_effect=[([101], "@u1"), ([202], "@u2")])  # type: ignore[method-assign]
        svc._resolve_group = AsyncMock(return_value=("Group", None))  # type: ignore[method-assign]
        svc._record_metric_event = AsyncMock()  # type: ignore[method-assign]
        svc._mark_task_morning_reminded = AsyncMock()  # type: ignore[method-assign]

        async def _fake_safe_call(*args, **kwargs):  # type: ignore[no-untyped-def]
            if int(kwargs["chat_id"]) == 202:
                raise RuntimeError("dm failed")
            return None

        with patch(
            "bot.services.jobs.timed.deadline_reminder.safe_call",
            new=AsyncMock(side_effect=_fake_safe_call),
        ):
            await svc._process_morning_today_reminders(now)

        svc._mark_task_morning_reminded.assert_awaited_once()  # type: ignore[attr-defined]
        call_args = svc._mark_task_morning_reminded.await_args  # type: ignore[attr-defined]
        self.assertEqual(call_args.args[0], 1)

    async def test_morning_successful_task_not_resent_next_tick(self) -> None:
        tz = ZoneInfo("Europe/Moscow")
        now = datetime(2026, 2, 3, 9, 5, tzinfo=tz)
        bot = SimpleNamespace(send_message=AsyncMock())
        svc = DeadlineReminder(bot=bot)  # type: ignore[arg-type]

        task = SimpleNamespace(
            task_id=42,
            chat_id=-1001,
            priority=None,
            expiration=datetime(2026, 2, 3, 12, 0, tzinfo=tz),
            task="Подготовить демо",
        )
        state = {"reminded": False}

        async def _fake_fetch(day_start, day_end):  # type: ignore[no-untyped-def]
            return [] if state["reminded"] else [task]

        async def _fake_mark(task_id: int, reminded_at: datetime) -> None:
            state["reminded"] = True

        safe_call_mock = AsyncMock(return_value=None)
        svc._fetch_morning_tasks = AsyncMock(side_effect=_fake_fetch)  # type: ignore[method-assign]
        svc._resolve_task_assignees = AsyncMock(return_value=([303], "@u3"))  # type: ignore[method-assign]
        svc._resolve_group = AsyncMock(return_value=("Group", None))  # type: ignore[method-assign]
        svc._record_metric_event = AsyncMock()  # type: ignore[method-assign]
        svc._mark_task_morning_reminded = AsyncMock(side_effect=_fake_mark)  # type: ignore[method-assign]

        with patch("bot.services.jobs.timed.deadline_reminder.safe_call", new=safe_call_mock):
            await svc._process_morning_today_reminders(now)
            await svc._process_morning_today_reminders(now)

        self.assertEqual(safe_call_mock.await_count, 1)
        svc._mark_task_morning_reminded.assert_awaited_once()  # type: ignore[attr-defined]


if __name__ == "__main__":
    unittest.main()
