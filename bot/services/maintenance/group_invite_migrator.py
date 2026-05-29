"""Service to create invite links for existing groups."""

import asyncio
from typing import Optional

from aiogram import Bot
from sqlalchemy import select, update

from bot.utils.logger import logger
from bot.utils.retry import safe_call
from database.engine import get_session
from database.models import Group


async def create_invite_link_for_group(bot: Bot, group: Group) -> Optional[str]:
    try:
        invite = await safe_call(
            bot.create_chat_invite_link,
            chat_id=group.tg_chat_id,
            creates_join_request=True,
        )
        if invite:
            return invite.invite_link
    except Exception as e:
        logger.warning(f"Failed to create invite link for group {group.tg_chat_id}: {e}")
    return None


async def migrate_group_invite_links(bot: Bot) -> None:
    logger.info("Starting group invite links migration...")

    try:
        async with get_session() as session:
            result = await session.execute(select(Group).where(Group.invite_link == None))  # noqa: E711
            groups = result.scalars().all()

            if not groups:
                logger.info("No groups without invite links found")
                return

            logger.info(f"Found {len(groups)} groups without invite links")

            success_count = 0
            failed_count = 0

            for group in groups:
                invite_link = await create_invite_link_for_group(bot, group)

                if invite_link:
                    await session.execute(
                        update(Group).where(Group.tg_chat_id == group.tg_chat_id).values(invite_link=invite_link)
                    )
                    success_count += 1
                    logger.info(f"Created invite link for group {group.tg_chat_id}")
                else:
                    failed_count += 1

                await asyncio.sleep(0.5)

            logger.info(
                f"Group invite links migration completed: "
                f"success={success_count}, failed={failed_count}"
            )
    except Exception as e:
        logger.error(f"Group invite links migration failed: {e}")
