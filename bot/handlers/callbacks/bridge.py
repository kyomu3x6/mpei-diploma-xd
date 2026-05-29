"""Мост между inline-кнопками и LLM-роутером."""

from aiogram import Router, F
from aiogram.types import CallbackQuery

from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.services.infra.locale_loader import get_text
from bot.services.llm.router import (
    resolve_inline_choice,
    resolve_group_choice,
)

# Импортируем префиксы из waiters напрямую
from bot.services.llm.router.waiters import INLINE_CHOICE_PREFIX, GROUP_CHOICE_PREFIX

router = Router(name="bridge")


WORKLOAD_CHOICE_PREFIX = "wlchoice"


@router.callback_query(lambda c: bool(getattr(c, "data", None) and (
    str(c.data).startswith(f"{INLINE_CHOICE_PREFIX}:") or str(c.data).startswith(f"{WORKLOAD_CHOICE_PREFIX}:")
)))
async def handle_inline_choice_bridge(callback: CallbackQuery):
    """Bridge for inline choices from llm_router (offer_inline_choice + workload_defender)."""
    try:
        await safe_call(callback.answer)
    except Exception:
        pass

    data = (callback.data or "")
    try:
        _, value = data.split(":", 1)
    except ValueError:
        value = ""

    chat_id = callback.message.chat.id if callback.message else None
    message_id = callback.message.message_id if callback.message else None
    from_user_id = callback.from_user.id if callback.from_user else None

    if chat_id is None or message_id is None:
        return

    try:
        # Даже если waiter уже снят (таймаут/перезапуск/ошибка),
        # клавиатуру с сообщения лучше убрать, чтобы кнопки не "зависали" в чате.
        await resolve_inline_choice(chat_id, message_id, value=value, from_user_id=from_user_id)
        try:
            await safe_call(callback.message.edit_reply_markup, reply_markup=None)
        except Exception:
            pass
    except Exception:
        pass


@router.callback_query(lambda c: bool(getattr(c, "data", None) and str(c.data).startswith(f"{GROUP_CHOICE_PREFIX}:")))
async def handle_group_choice_bridge(callback: CallbackQuery):
    """Bridge for group choice from llm_router.route_task_to_group."""
    try:
        await safe_call(callback.answer)
    except Exception:
        pass

    data = (callback.data or "")
    try:
        _, value = data.split(":", 1)
    except ValueError:
        value = ""

    chat_id = callback.message.chat.id if callback.message else None
    message_id = callback.message.message_id if callback.message else None
    from_user_id = callback.from_user.id if callback.from_user else None

    if chat_id is None or message_id is None:
        return

    try:
        # Аналогично inline choice: убираем клавиатуру, чтобы не оставлять "мертвые" кнопки.
        await resolve_group_choice(chat_id, message_id, value=value, from_user_id=from_user_id)
        try:
            await safe_call(callback.message.edit_reply_markup, reply_markup=None)
        except Exception:
            pass
    except Exception:
        pass


@router.callback_query()
async def handle_unknown_callback(callback: CallbackQuery):
    """Handle unknown callbacks."""
    logger.warning(f"Unknown callback data: {callback.data}")
    await safe_call(callback.answer, get_text("callbacks.unknown_callback_alert"), show_alert=True)
