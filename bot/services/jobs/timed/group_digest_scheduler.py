from __future__ import annotations

from datetime import datetime, timedelta
from typing import List, Optional

from sqlalchemy import select

from bot.utils.logger import logger
from database.engine import get_session
from database.models import Group
from bot.services.messaging import group_history
from bot.services.llm.validator import llm_summarize_creator, extract_prev_style_summary


DIGEST_THRESHOLD: int = 46
DIGEST_PERIOD: timedelta = timedelta(days=3)


async def on_message_appended(chat_id: int, now: Optional[datetime] = None) -> bool:
    try:
        size = await group_history.get_buffer_cursor(chat_id)
    except Exception as e:
        logger.warning("group_digest: failed to read buffer cursor for chat %s: %s", chat_id, e)
        return False

    if size < DIGEST_THRESHOLD:
        return False

    now_ts = now or datetime.now().astimezone()
    async with get_session() as session:
        group: Optional[Group] = await session.scalar(select(Group).where(Group.tg_chat_id == int(chat_id)))
        if group is None:
            logger.debug("group_digest: group not found for chat %s", chat_id)
            return False
        if group.first_run_done:
            return False
        if group.time_start and now_ts < group.time_start:
            return False

        group.first_run_done = True
        group.last_run_at = now_ts
        group.next_run_at = now_ts + DIGEST_PERIOD
        session.add(group)
        logger.info(
            "group_digest: first run scheduled for chat %s (size=%s), next_run_at=%s",
            chat_id,
            size,
            group.next_run_at,
        )
        return True


async def _get_group_last_llm_text(chat_id: int) -> Optional[str]:
    async with get_session() as session:
        group: Optional[Group] = await session.scalar(select(Group).where(Group.tg_chat_id == int(chat_id)))
        if group is None:
            return None
        return group.last_llm_text


async def persist_style_summary(chat_id: int, summary_json: str) -> bool:
    now_ts = datetime.now().astimezone()
    payload = f"[STYLE SUMMARY {now_ts.isoformat()}]\n\n{summary_json}"
    async with get_session() as session:
        group: Optional[Group] = await session.scalar(select(Group).where(Group.tg_chat_id == int(chat_id)))
        if group is None:
            return False
        group.last_llm_text = payload
        session.add(group)
        logger.info(
            "group_digest: persisted STYLE SUMMARY for chat %s (chars=%d)",
            chat_id,
            len(payload),
        )
        return True


async def maybe_trigger_periodic_runs(now: Optional[datetime] = None) -> List[int]:
    now_ts = now or datetime.now().astimezone()
    due_chat_ids: List[int] = []

    async with get_session() as session:
        result = await session.execute(
            select(Group).where(
                Group.first_run_done.is_(True),
                Group.next_run_at.is_not(None),
                Group.next_run_at <= now_ts,
            )
        )
        groups: List[Group] = list(result.scalars())

        for group in groups:
            due_chat_ids.append(int(group.tg_chat_id))
            group.last_run_at = now_ts
            group.next_run_at = now_ts + DIGEST_PERIOD
            session.add(group)

        if due_chat_ids:
            logger.info(
                "group_digest: %d group(s) due at %s -> rescheduled to +%s",
                len(due_chat_ids),
                now_ts,
                DIGEST_PERIOD,
            )

    return due_chat_ids


async def build_llm_input_from_buffer(chat_id: int, limit: int = 50) -> str:
    try:
        pairs = await group_history.get_last_chat_messages(chat_id, limit=limit)
    except Exception as e:
        logger.warning("group_digest: failed to read buffer for chat %s: %s", chat_id, e)
        return ""

    if not pairs:
        return ""

    texts = [text for (text, _username, _date) in reversed(pairs)]
    return " \n".join(texts)


async def persist_llm_result_stub(chat_id: int, llm_input: str) -> bool:
    now_ts = datetime.now().astimezone()
    stub_text = f"[LLM STUB {now_ts.isoformat()}]\n\n{llm_input}"
    async with get_session() as session:
        group: Optional[Group] = await session.scalar(select(Group).where(Group.tg_chat_id == int(chat_id)))
        if group is None:
            return False
        group.last_llm_text = stub_text
        session.add(group)
        logger.info("group_digest: persisted LLM stub for chat %s (chars=%d)", chat_id, len(stub_text))
        return True


class GroupDigestRunner:
    def __init__(self, tick_seconds: int = 15 * 60) -> None:
        import asyncio

        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._tick_seconds: int = int(max(5, tick_seconds))

    def start(self) -> None:
        import asyncio

        if self._task is not None:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run())
        logger.info("GroupDigestRunner started (tick=%ss)", self._tick_seconds)

    async def stop(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except Exception:
                pass
        logger.info("GroupDigestRunner stopped")

    async def _run(self) -> None:
        import asyncio

        while True:
            try:
                if self._stop_event and self._stop_event.is_set():
                    return
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._tick_seconds)
                    if self._stop_event and self._stop_event.is_set():
                        return
                except asyncio.TimeoutError:
                    pass

                try:
                    first_due = await maybe_trigger_first_runs()
                    if first_due:
                        logger.info("group_digest: first-run activated for: %s", first_due)

                    due = await maybe_trigger_periodic_runs()
                    if due:
                        logger.info("group_digest: due groups: %s", due)
                    for chat_id in due:
                        try:
                            history_text = await build_llm_input_from_buffer(chat_id, limit=300)
                            last_text = await _get_group_last_llm_text(chat_id)
                            prev_summary = extract_prev_style_summary(last_text)
                            summary_json = await llm_summarize_creator(
                                history_text, prev_summary, retries=2, temperature=1.1
                            )
                            if summary_json:
                                await persist_style_summary(chat_id, summary_json)
                            else:
                                await persist_llm_result_stub(chat_id, history_text)
                        except Exception as e:
                            logger.warning(
                                "GroupDigestRunner STYLE SUMMARY failed for chat %s: %s",
                                chat_id,
                                e,
                            )
                except Exception as e:
                    logger.warning("GroupDigestRunner tick error: %s", e)
            except Exception as e:
                logger.warning("GroupDigestRunner loop error: %s", e)


async def maybe_trigger_first_runs(now: Optional[datetime] = None) -> List[int]:
    now_ts = now or datetime.now().astimezone()
    activated: List[int] = []

    async with get_session() as session:
        result = await session.execute(
            select(Group).where(
                Group.first_run_done.is_(False),
                Group.time_start <= now_ts,
            )
        )
        groups: List[Group] = list(result.scalars())

        for group in groups:
            chat_id = int(group.tg_chat_id)
            try:
                size = await group_history.get_buffer_cursor(chat_id)
            except Exception:
                size = 0
            if size < DIGEST_THRESHOLD:
                continue

            try:
                history_text = await build_llm_input_from_buffer(chat_id, limit=300)
            except Exception:
                history_text = ""

            try:
                last_text = await _get_group_last_llm_text(chat_id)
            except Exception:
                last_text = None

            prev_summary = extract_prev_style_summary(last_text)
            try:
                summary_json = await llm_summarize_creator(
                    history_text,
                    prev_summary,
                    retries=2,
                    temperature=1.1,
                )
            except Exception:
                summary_json = None

            if summary_json:
                payload = f"[STYLE SUMMARY {now_ts.isoformat()}]\n\n{summary_json}"
            else:
                payload = f"[LLM STUB {now_ts.isoformat()}]\n\n{history_text}"

            group.last_llm_text = payload
            group.first_run_done = True
            group.last_run_at = now_ts
            group.next_run_at = now_ts + DIGEST_PERIOD
            session.add(group)
            activated.append(chat_id)

        if activated:
            logger.info(
                "group_digest: first runs activated: %s; next_run_at=now+%s",
                activated,
                DIGEST_PERIOD,
            )

    return activated
