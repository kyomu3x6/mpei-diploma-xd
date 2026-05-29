"""Узел графа: предложение рекомендуемого дедлайна после подтверждения задачи."""

from datetime import datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from bot.keyboards.callback_data import SuggestDeadlineCallback
from bot.services.infra.locale_loader import get_text
from bot.services.llm.validator import suggest_deadline_for_task
from bot.utils.logger import logger
from bot.utils.retry import safe_call
from database.engine import get_session
from database.models import Task

from ..helpers import _extract_message_identities
from ..state import RouterState


async def _node_suggest_deadline(state: RouterState) -> RouterState:
    """После подтверждения задачи предлагает рекомендуемый дедлайн."""
    logger.info("-> node: suggest_deadline | msg_id=%s", getattr(state.get("message"), "message_id", None))
    msg = state.get("message")
    chat_id, _, _ = _extract_message_identities(state)
    task_id = state.get("updated_task_id") or state.get("created_task_id")
    confirm_message_id = state.get("confirm_message_id")

    if not task_id:
        logger.warning(
            "suggest_deadline: skip - no task_id in state (created_task_id=%s, updated_task_id=%s)",
            state.get("created_task_id"),
            state.get("updated_task_id"),
        )
        return state
    if not confirm_message_id:
        logger.warning("suggest_deadline: skip - no confirm_message_id in state")
        return state
    if chat_id is None or msg is None:
        logger.warning("suggest_deadline: skip - chat_id=%s or msg missing", chat_id)
        return state

    try:
        task_text = None
        async with get_session() as session:
            row = await session.execute(select(Task).where(Task.task_id == task_id))
            task = row.scalars().first()
            if not task:
                logger.warning("suggest_deadline: skip - task_id=%s not found in DB", task_id)
                return state
            task_text = (getattr(task, "task", None) or "").strip()

        if not task_text:
            logger.info("suggest_deadline: skip - empty task text for task_id=%s", task_id)
            return state

        suggested = await suggest_deadline_for_task(task_text)
        if suggested is None:
            logger.info("suggest_deadline: skip - LLM did not suggest a deadline for task_id=%s", task_id)
            return state

        deadline, summary = suggested
        deadline_iso = deadline.strftime("%Y-%m-%dT%H%M")
        deadline_display = deadline.strftime("%d.%m.%Y %H:%M")
        summary_text = (summary or "").strip() if summary else (
            get_text("llm_router.suggested_deadline_default_reason") or "Срок по умолчанию."
        )
        text = (
            get_text("llm_router.suggested_deadline_message")
            or "Предлагаемый дедлайн: {deadline}. {reasoning}"
        ).format(
            deadline=deadline_display,
            reasoning=summary_text,
        )
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=get_text("llm_router.suggested_deadline_accept") or "✅ Принять",
                        callback_data=SuggestDeadlineCallback(
                            task_id=task_id,
                            deadline_iso=deadline_iso,
                            action="accept",
                        ).pack(),
                    ),
                    InlineKeyboardButton(
                        text=get_text("llm_router.suggested_deadline_decline") or "❌ Отклонить",
                        callback_data=SuggestDeadlineCallback(
                            task_id=task_id,
                            deadline_iso=deadline_iso,
                            action="decline",
                        ).pack(),
                    ),
                ],
            ]
        )
        bot = getattr(msg, "bot", None)
        if bot:
            await safe_call(
                bot.send_message,
                chat_id=chat_id,
                text=text,
                reply_to_message_id=confirm_message_id,
                reply_markup=keyboard,
            )
            logger.info("suggest_deadline: sent suggestion task_id=%s deadline=%s", task_id, deadline_display)
        else:
            logger.warning("suggest_deadline: no bot in message, skip send")
    except Exception as e:
        logger.warning("suggest_deadline error: %s", e)

    return state
