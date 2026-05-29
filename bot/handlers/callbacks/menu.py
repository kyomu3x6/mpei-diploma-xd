"""Обработчики меню."""

from aiogram import Router, F
from aiogram.types import CallbackQuery
from aiogram.exceptions import TelegramBadRequest

from bot.keyboards.callback_data import MenuCallback
from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.services.infra.locale_loader import get_text

router = Router(name="menu")


@router.callback_query(MenuCallback.filter())
async def handle_menu_callback(callback: CallbackQuery, callback_data: MenuCallback):
    """Handle menu callbacks."""
    action = callback_data.action

    try:
        if action == "help":
            text = "❓ <b>Help Section</b>\n\nWhat do you need help with?"
        elif action == "back":
            text = "🔙 <b>Main Menu</b>\n\nChoose an option:"
        else:
            text = "Unknown action"

        await safe_call(callback.message.edit_text, text)

    except TelegramBadRequest as e:
        logger.error(f"Failed to edit message: {e}")
        await safe_call(callback.answer, "Failed to update message", show_alert=True)

    await safe_call(callback.answer)


@router.callback_query(F.data == "close")
async def handle_close_callback(callback: CallbackQuery):
    """Handle close button callback."""
    try:
        await safe_call(callback.message.delete)
    except TelegramBadRequest:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)

    await safe_call(callback.answer)

