import asyncio
from typing import Optional

from sqlalchemy import text

from bot.utils.logger import logger
from database.engine import get_session


class PendingTasksExpirer:
    def __init__(self, tick_seconds: int = 30 * 60) -> None:
        self.tick_seconds = max(60, int(tick_seconds))
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    def start(self) -> None:
        if self._task is not None:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run())
        logger.info("PendingTasksExpirer started (tick=%ss)", self.tick_seconds)

    async def stop(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("PendingTasksExpirer stopped")

    async def _run(self) -> None:
        while True:
            try:
                if self._stop_event and self._stop_event.is_set():
                    return
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.tick_seconds)
                if self._stop_event and self._stop_event.is_set():
                    return
            except asyncio.TimeoutError:
                pass
            except Exception as e:
                logger.warning(f"PendingTasksExpirer wait loop error: {e}")

            try:
                await self._expire_pending_tasks()
            except Exception as e:
                logger.error(f"PendingTasksExpirer expire error: {e}")

    async def _expire_pending_tasks(self) -> None:
        sql = text(
            """
            UPDATE tasks
            SET status = 'expired'
            WHERE status = 'pending'
              AND created_at IS NOT NULL
              AND created_at <= NOW() - INTERVAL '1 day'
            """
        )
        async with get_session() as session:
            result = await session.execute(sql)
            try:
                affected = int(getattr(result, "rowcount", -1) or -1)
            except Exception:
                affected = -1
        if affected and affected > 0:
            logger.info("PendingTasksExpirer: expired %d task(s)", affected)
        else:
            logger.debug("PendingTasksExpirer: nothing to expire")
