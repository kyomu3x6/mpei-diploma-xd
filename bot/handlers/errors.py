"""Error handlers module."""

import sys
from aiogram import Router
from aiogram.types import ErrorEvent
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramAPIError,
    TelegramNetworkError,
)

from bot.utils.logger import logger
from bot.services.infra.http_session import recreate_bot_session
from config import config
from bot.services.infra.locale_loader import get_text

router = Router(name="errors")


@router.error(TelegramRetryAfter)
async def handle_retry_after(event: ErrorEvent):
    """Handle rate limit errors."""
    try:
        exception = event.exception
        retry_after = getattr(exception, 'retry_after', None)
        if retry_after:
            logger.warning(f"Rate limit exceeded. Retry after {retry_after} seconds")
        else:
            logger.warning(f"Rate limit exceeded (no retry_after specified): {exception}")
    except Exception as e:
        logger.error(f"Error in handle_retry_after: {e}", exc_info=True)
    
    # Always return True to stop error propagation
    return True


@router.error(TelegramNotFound)
async def handle_not_found(event: ErrorEvent):
    """Handle not found errors."""
    logger.error(f"Entity not found: {event.exception}")
    
    if event.update.message:
        await event.update.message.answer(
            get_text("errors.not_found_generic")
        )
    
    return True


@router.error(TelegramBadRequest)
async def handle_bad_request(event: ErrorEvent):
    """Handle bad request errors."""
    exception = event.exception
    logger.error(f"Bad request: {exception}")
    
    # Common bad request scenarios
    if "message to edit not found" in str(exception):
        logger.info("Message to edit not found, ignoring")
        return True
    
    if "message is not modified" in str(exception):
        logger.info("Message is not modified, ignoring")
        return True
    
    if "message to delete not found" in str(exception):
        logger.info("Message to delete not found, ignoring")
        return True
    
    return False


@router.error(TelegramAPIError)
async def handle_telegram_api_error(event: ErrorEvent):
    """Handle general Telegram API errors."""
    logger.error(f"Telegram API error: {event.exception}")
    
    if event.update.message:
        await event.update.message.answer(
            get_text("errors.telegram_api_error")
        )
    
    return True


@router.error(TelegramNetworkError)
async def handle_telegram_network_error(event: ErrorEvent):
    """
    Handle network errors: recreate bot session to recover network stack.
    
    Note: This handler is wrapped in multiple try-except blocks to prevent
    cascading errors (e.g., aiogram bug with TelegramRetryAfter constructor).
    """
    try:
        # Bot can be injected via context if available; fall back to update-bound bot
        bot = None
        if event.update and getattr(event.update, "bot", None):
            bot = event.update.bot
        
        if bot is None:
            # If not available, we cannot recover here; just log
            logger.warning("TelegramNetworkError: bot instance not available in ErrorEvent")
            # Still return True to stop further error propagation that could trigger aiogram bugs
            return True
        
        logger.warning(f"TelegramNetworkError occurred: {event.exception}. Recreating bot session...")
        
        try:
            await recreate_bot_session(bot, config)
            logger.info("Bot session has been recreated in error handler")
        except Exception as recreate_error:
            logger.error(f"Failed to recreate session in network error handler: {recreate_error}", exc_info=True)
            
    except TypeError as te:
        # Catch the specific aiogram bug with TelegramRetryAfter constructor
        if "TelegramRetryAfter" in str(te):
            logger.error(f"Caught aiogram TelegramRetryAfter bug: {te}. This is a known issue in aiogram 3.4.1")
        else:
            logger.error(f"TypeError in network error handler: {te}", exc_info=True)
    except Exception as e:
        logger.error(f"Unexpected error in network error handler: {e}", exc_info=True)
    
    # Always return True to stop error propagation and prevent aiogram internal bugs
    return True


@router.error()
async def handle_all_errors(event: ErrorEvent):
    """
    Handle all other errors.
    
    This is the catch-all handler that runs last. It's designed to be as defensive
    as possible to prevent cascading errors.
    """
    try:
        # Check if this is the aiogram TelegramRetryAfter bug
        exception_str = str(event.exception)
        exception_type = type(event.exception).__name__
        
        if isinstance(event.exception, TypeError) and "TelegramRetryAfter" in exception_str:
            logger.error(
                f"Caught aiogram TelegramRetryAfter constructor bug. "
                f"This is a known issue in aiogram 3.4.1. "
                f"Original error: {exception_str}"
            )
            # Don't try to notify user - might cause more errors
            return True
        
        logger.error(
            f"Unhandled error ({exception_type}): {event.exception}",
            exc_info=True
        )
        
        # Try to notify user - but be very defensive
        try:
            if event.update and hasattr(event.update, 'message') and event.update.message:
                await event.update.message.answer(
                    get_text("errors.unexpected_error_generic")
                )
            elif event.update and hasattr(event.update, 'callback_query') and event.update.callback_query:
                await event.update.callback_query.answer(
                    get_text("errors.unexpected_error_alert"),
                    show_alert=True
                )
        except Exception as notify_error:
            logger.error(f"Failed to send error message to user: {notify_error}")
        
        # You can add notification to admins here
        # await notify_admins(event.exception)
        
    except Exception as handler_error:
        # Last resort: log to stderr and suppress everything
        print(f"CRITICAL: Error in error handler itself: {handler_error}", file=sys.stderr)
        logger.critical(f"Error in handle_all_errors: {handler_error}", exc_info=True)
    
    # Always return True to stop error propagation
    return True