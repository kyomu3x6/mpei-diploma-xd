"""Logging middleware module."""

from typing import Any, Awaitable, Callable, Dict, Union
from datetime import datetime

from aiogram import BaseMiddleware
from aiogram.types import Message, CallbackQuery, Update

from bot.utils.logger import logger


class LoggingMiddleware(BaseMiddleware):
    """Middleware for logging requests."""
    
    async def __call__(
        self,
        handler: Callable[[Union[Message, CallbackQuery], Dict[str, Any]], Awaitable[Any]],
        event: Union[Message, CallbackQuery],
        data: Dict[str, Any]
    ) -> Any:
        """
        Log request details.
        
        Args:
            handler: Request handler
            event: Message or CallbackQuery event
            data: Additional data
            
        Returns:
            Handler result
        """
        start_time = datetime.now()
        user = event.from_user
        
        # Log request
        if isinstance(event, Message):
            logger.info(
                f"Message from {user.full_name} ({user.id}): "
                f"{event.text or '[non-text]'}"
            )
        elif isinstance(event, CallbackQuery):
            logger.info(
                f"Callback from {user.full_name} ({user.id}): "
                f"{event.data}"
            )
        
        try:
            # Process request
            result = await handler(event, data)
            
            # Log success
            process_time = (datetime.now() - start_time).total_seconds()
            logger.info(f"Request processed in {process_time:.3f}s")
            
            return result
            
        except Exception as e:
            # Log error
            logger.error(
                f"Error processing request from {user.id}: {e}",
                exc_info=True
            )
            raise