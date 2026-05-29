from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional, Mapping, Any

from sqlalchemy import delete, select

from bot.utils.logger import logger
from bot.services.analytics.metrics import run_metric_query
from bot.utils.utm_labels import UTM_LABEL_ALL, get_active_utm_labels
from config import config
from database.engine import get_session
from database.models import ProductMetricsDaily, Group, User_new


METRIC_STUBS: tuple[str, ...] = (
    "admin_stub_1",
    "admin_stub_2",
    "admin_stub_3",
    "admin_stub_4",
    "admin_stub_5",
)
STUBS_WITH_CHAT_BREAKDOWN: set[str] = {
    "admin_stub_1",
    "admin_stub_2",
    "admin_stub_3",
    "admin_stub_4",
    "admin_stub_5",
}


async def _get_chats_for_utm(session, utm_label: Optional[str]) -> list[int]:
    stmt = select(Group.tg_chat_id).select_from(Group)
    if utm_label == UTM_LABEL_ALL:
        pass
    else:
        stmt = stmt.join(User_new, User_new.tg_user_id == Group.first_user)
        if utm_label is None:
            stmt = stmt.where(User_new.source_label.is_(None))
        else:
            stmt = stmt.where(User_new.source_label == utm_label)
    result = await session.execute(stmt)
    return [row[0] for row in result.fetchall()]


def _prepare_metric_value(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, (float, Decimal)):
        try:
            dec = Decimal(str(value))
            return dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except (InvalidOperation, ValueError):
            return None
    return None


async def _snapshot_metrics_once() -> int:
    now_local = datetime.now().astimezone()
    metric_ts = now_local.replace(minute=0, second=0, microsecond=0)

    written = 0
    async with get_session() as session:
        try:
            await session.execute(delete(ProductMetricsDaily).where(ProductMetricsDaily.metric_ts == metric_ts))
        except Exception:
            logger.warning("daily_metrics_snapshot: failed to delete existing rows for ts=%s", metric_ts)

        try:
            utm_variants = await get_active_utm_labels(session)
        except Exception as e:
            logger.error("daily_metrics_snapshot: failed to get active UTM labels: %s", e)
            utm_variants = [UTM_LABEL_ALL, None]

        for utm_label in utm_variants:
            for stub in METRIC_STUBS:
                try:
                    params = {"utm_label": utm_label, "chat_id": None}
                    result = await run_metric_query(session, stub, params=params)
                except Exception as e:
                    logger.warning(
                        "daily_metrics_snapshot: metric %s (utm=%s, chat_id=NULL) failed: %s",
                        stub,
                        utm_label,
                        e,
                    )
                    continue

                if not result:
                    continue

                row: Optional[Mapping[str, Any]] = None
                try:
                    if isinstance(result, list) and result:
                        candidate = result[0]
                        if isinstance(candidate, Mapping):
                            row = candidate
                    elif isinstance(result, Mapping):
                        row = result
                except Exception:
                    row = None
                if not row:
                    continue

                for key, value in row.items():
                    prepared_value = _prepare_metric_value(value)
                    if prepared_value is None and value is not None:
                        logger.warning(
                            "daily_metrics_snapshot: skipped non-numeric metric %s.%s (utm=%s, chat_id=NULL): %r",
                            stub,
                            key,
                            utm_label,
                            value,
                        )
                        continue
                    try:
                        obj = ProductMetricsDaily(
                            metric_ts=metric_ts,
                            stub_name=stub,
                            metric_key=str(key),
                            utm_label=utm_label,
                            chat_id=None,
                            value=prepared_value,
                        )
                        session.add(obj)
                        written += 1
                    except Exception as e:
                        logger.warning(
                            "daily_metrics_snapshot: failed to add metric %s.%s (utm=%s, chat_id=NULL): %s",
                            stub,
                            key,
                            utm_label,
                            e,
                        )

            try:
                chat_ids = await _get_chats_for_utm(session, utm_label)
            except Exception as e:
                logger.warning("daily_metrics_snapshot: failed to get chats for utm=%s: %s", utm_label, e)
                chat_ids = []

            for chat_id in chat_ids:
                for stub in STUBS_WITH_CHAT_BREAKDOWN:
                    try:
                        params = {"utm_label": utm_label, "chat_id": chat_id}
                        result = await run_metric_query(session, stub, params=params)
                    except Exception as e:
                        logger.warning(
                            "daily_metrics_snapshot: metric %s (utm=%s, chat_id=%s) failed: %s",
                            stub,
                            utm_label,
                            chat_id,
                            e,
                        )
                        continue

                    if not result:
                        continue

                    row: Optional[Mapping[str, Any]] = None
                    try:
                        if isinstance(result, list) and result:
                            candidate = result[0]
                            if isinstance(candidate, Mapping):
                                row = candidate
                        elif isinstance(result, Mapping):
                            row = result
                    except Exception:
                        row = None
                    if not row:
                        continue

                    for key, value in row.items():
                        prepared_value = _prepare_metric_value(value)
                        if prepared_value is None and value is not None:
                            logger.warning(
                                "daily_metrics_snapshot: skipped non-numeric metric %s.%s (utm=%s, chat_id=%s): %r",
                                stub,
                                key,
                                utm_label,
                                chat_id,
                                value,
                            )
                            continue
                        try:
                            obj = ProductMetricsDaily(
                                metric_ts=metric_ts,
                                stub_name=stub,
                                metric_key=str(key),
                                utm_label=utm_label,
                                chat_id=chat_id,
                                value=prepared_value,
                            )
                            session.add(obj)
                            written += 1
                        except Exception as e:
                            logger.warning(
                                "daily_metrics_snapshot: failed to add metric %s.%s (utm=%s, chat_id=%s): %s",
                                stub,
                                key,
                                utm_label,
                                chat_id,
                                e,
                            )

    logger.info("daily_metrics_snapshot: stored %d values for ts=%s", written, metric_ts)
    return written


class DailyMetricsSnapshotService:
    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    def start(self) -> None:
        if self._task is not None:
            return
        if not config.report.enabled:
            logger.info("DailyMetricsSnapshotService is disabled by config.report")
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run())
        logger.info("DailyMetricsSnapshotService started")

    async def stop(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("DailyMetricsSnapshotService stopped")

    async def _run(self) -> None:
        while True:
            try:
                if self._stop_event and self._stop_event.is_set():
                    return
                sleep_seconds = self._seconds_until_next_run()
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_seconds)
                    if self._stop_event and self._stop_event.is_set():
                        return
                except asyncio.TimeoutError:
                    pass
            except Exception as e:
                logger.warning("DailyMetricsSnapshotService wait loop error: %s", e)

            try:
                await _snapshot_metrics_once()
            except Exception as e:
                logger.error("DailyMetricsSnapshotService snapshot error: %s", e)

    def _seconds_until_next_run(self) -> float:
        now_local = datetime.now().astimezone()
        from datetime import timedelta

        target = now_local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        return (target - now_local).total_seconds()
