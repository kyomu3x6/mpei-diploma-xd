"""Service for executing scheduled broadcasts."""

import asyncio
from datetime import datetime
from typing import Optional, List

from aiogram import Bot
from aiogram.types import InputMediaPhoto, InputMediaVideo, InputMediaDocument, MessageEntity
from aiogram.utils.text_decorations import markdown_decoration as md
from sqlalchemy import select, update

from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.services.infra.locale_loader import get_text
from database.engine import get_session
from database.models import ScheduledBroadcast, Group, User_reg, User_new


class ScheduledBroadcastRunner:
    def __init__(self, bot: Bot, tick_seconds: int = 30) -> None:
        self.bot = bot
        self.tick_seconds = tick_seconds
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    def start(self) -> None:
        if self._task is not None:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run())
        logger.info("ScheduledBroadcastRunner started (tick=%ds)", self.tick_seconds)

    async def stop(self) -> None:
        if self._stop_event:
            self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("ScheduledBroadcastRunner stopped")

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
                logger.warning(f"ScheduledBroadcastRunner wait error: {e}")

            try:
                await self._process_pending()
            except Exception as e:
                logger.error(f"ScheduledBroadcastRunner process error: {e}")

    async def _process_pending(self) -> None:
        now = datetime.now().astimezone()
        async with get_session() as session:
            stmt = select(ScheduledBroadcast).where(
                ScheduledBroadcast.status == "pending",
                ScheduledBroadcast.scheduled_at <= now,
            )
            res = await session.execute(stmt)
            broadcasts = list(res.scalars().all())

        if not broadcasts:
            return

        logger.info(f"ScheduledBroadcastRunner: found {len(broadcasts)} pending broadcasts")
        for broadcast in broadcasts:
            await self._execute_broadcast(broadcast)

    async def _execute_broadcast(self, broadcast: ScheduledBroadcast) -> None:
        logger.info(f"Executing scheduled broadcast id={broadcast.id} type={broadcast.broadcast_type}")
        try:
            if broadcast.broadcast_type == "group":
                success, fail, total = await self._run_group_broadcast(broadcast)
            else:
                success, fail, total = await self._run_dm_broadcast(broadcast)

            async with get_session() as session:
                await session.execute(
                    update(ScheduledBroadcast)
                    .where(ScheduledBroadcast.id == broadcast.id)
                    .values(
                        status="sent",
                        sent_at=datetime.now().astimezone(),
                        result_success=success,
                        result_fail=fail,
                        result_total=total,
                    )
                )

            logger.info(f"Broadcast id={broadcast.id} completed: {success}/{total} success")
            await self._notify_admin(broadcast, success, fail, total)
        except Exception as e:
            logger.error(f"Broadcast id={broadcast.id} failed: {e}")
            async with get_session() as session:
                await session.execute(
                    update(ScheduledBroadcast)
                    .where(ScheduledBroadcast.id == broadcast.id)
                    .values(status="failed", error_message=str(e)[:500])
                )

    async def _run_group_broadcast(self, broadcast: ScheduledBroadcast) -> tuple[int, int, int]:
        async with get_session() as session:
            res = await session.execute(select(Group.tg_chat_id))
            chat_ids: List[int] = [row[0] for row in res.all()]

        total = len(chat_ids)
        success = 0
        fail = 0
        sem = asyncio.Semaphore(20)

        async def _send_to_chat(chat_id: int) -> bool:
            async with sem:
                return await self._send_message(
                    chat_id=chat_id,
                    from_chat_id=broadcast.from_chat_id,
                    message_id=broadcast.message_id,
                    media_group=broadcast.media_group,
                )

        tasks = [asyncio.create_task(_send_to_chat(cid)) for cid in chat_ids]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if result is True:
                success += 1
            else:
                fail += 1
        return success, fail, total

    async def _run_dm_broadcast(self, broadcast: ScheduledBroadcast) -> tuple[int, int, int]:
        async with get_session() as session:
            reg_rows = await session.execute(select(User_reg.tg_user_id))
            new_rows = await session.execute(select(User_new.tg_user_id))
            reg_ids = [row[0] for row in reg_rows.all()]
            new_ids = [row[0] for row in new_rows.all()]

        recipient_ids = list({*reg_ids, *new_ids})
        total = len(recipient_ids)
        success = 0
        fail = 0
        sem = asyncio.Semaphore(20)

        async def _send_to_user(user_id: int) -> bool:
            async with sem:
                return await self._send_message(
                    chat_id=user_id,
                    from_chat_id=broadcast.from_chat_id,
                    message_id=broadcast.message_id,
                    media_group=broadcast.media_group,
                )

        tasks = [asyncio.create_task(_send_to_user(uid)) for uid in recipient_ids]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if result is True:
                success += 1
            else:
                fail += 1
        return success, fail, total

    async def _send_message(
        self,
        chat_id: int,
        from_chat_id: int,
        message_id: Optional[int],
        media_group: Optional[list],
    ) -> bool:
        try:
            if media_group:
                media_objects = []
                for idx, media_info in enumerate(media_group):
                    caption = media_info.get("caption") if idx == 0 else None
                    if idx == 0 and caption and media_info.get("caption_entities"):
                        try:
                            entities = [MessageEntity(**entity_dict) for entity_dict in media_info["caption_entities"]]
                            caption = md.unparse(caption, entities)
                        except Exception as e:
                            logger.error(f"Failed to convert entities: {e}")

                    if media_info["type"] == "photo":
                        media_objects.append(
                            InputMediaPhoto(
                                media=media_info["file_id"],
                                caption=caption,
                                parse_mode="MarkdownV2" if idx == 0 else None,
                            )
                        )
                    elif media_info["type"] == "video":
                        media_objects.append(
                            InputMediaVideo(
                                media=media_info["file_id"],
                                caption=caption,
                                parse_mode="MarkdownV2" if idx == 0 else None,
                            )
                        )
                    elif media_info["type"] == "document":
                        media_objects.append(
                            InputMediaDocument(
                                media=media_info["file_id"],
                                caption=caption,
                                parse_mode="MarkdownV2" if idx == 0 else None,
                            )
                        )

                await safe_call(
                    self.bot.send_media_group,
                    chat_id=chat_id,
                    media=media_objects,
                    retries=3,
                    base_delay=1.0,
                    max_delay=8.0,
                )
            else:
                await safe_call(
                    self.bot.copy_message,
                    chat_id=chat_id,
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                    retries=3,
                    base_delay=1.0,
                    max_delay=8.0,
                )
            return True
        except Exception as e:
            logger.warning(f"send failed for chat {chat_id}: {e}")
            return False

    async def _notify_admin(
        self,
        broadcast: ScheduledBroadcast,
        success: int,
        fail: int,
        total: int,
    ) -> None:
        try:
            if broadcast.broadcast_type == "group":
                template = get_text("admin.scheduled_broadcast_finished_report")
            else:
                template = get_text("admin.scheduled_dmbroadcast_finished_report")

            report = template.format(
                broadcast_id=broadcast.id,
                total=total,
                success=success,
                fail=fail,
            )

            await safe_call(
                self.bot.send_message,
                chat_id=broadcast.created_by_user_id,
                text=report,
            )
        except Exception as e:
            logger.warning(f"Failed to notify admin about broadcast {broadcast.id}: {e}")
