"""Throttling middleware module."""

from typing import Any, Awaitable, Callable, Dict, Union
from datetime import datetime, timedelta

from aiogram import BaseMiddleware
from aiogram.types import Message, CallbackQuery

from bot.utils.logger import logger


class ThrottlingMiddleware(BaseMiddleware):
    """Middleware for throttling user requests."""
    
    def __init__(self, rate_limit: float = 0.5):
        """
        Initialize throttling middleware.
        
        Args:
            rate_limit: Minimum time between requests in seconds
        """
        self.rate_limit = rate_limit
        self.user_last_request: Dict[int, datetime] = {}
    
    async def __call__(
        self,
        handler: Callable[[Union[Message, CallbackQuery], Dict[str, Any]], Awaitable[Any]],
        event: Union[Message, CallbackQuery],
        data: Dict[str, Any]
    ) -> Any:
        """
        Process request with throttling.
        
        Args:
            handler: Request handler
            event: Message or CallbackQuery event
            data: Additional data
            
        Returns:
            Handler result or None if throttled
        """
        user_id = event.from_user.id
        current_time = datetime.now()
        
        # Исключаем медиа-группы из throttling (альбомы приходят batch-ом)
        if isinstance(event, Message) and event.media_group_id:
            logger.debug(f"Skipping throttling for media group: {event.media_group_id}")
            return await handler(event, data)
        
        # Check if user has made a request before
        if user_id in self.user_last_request:
            time_passed = (current_time - self.user_last_request[user_id]).total_seconds()
            
            if time_passed < self.rate_limit:
                # Too many requests
                logger.warning(f"User {user_id} is throttled (rate limit: {self.rate_limit}s)")
                
                # if isinstance(event, Message):
                #     await event.answer("⏱ Too many requests. Please slow down.")
                # elif isinstance(event, CallbackQuery):
                #     await event.answer("⏱ Please wait a moment...", show_alert=True)
                
                return None
        
        # Update last request time
        self.user_last_request[user_id] = current_time
        
        # Clean old entries (older than 1 hour)
        cutoff_time = current_time - timedelta(hours=1)
        self.user_last_request = {
            uid: time
            for uid, time in self.user_last_request.items()
            if time > cutoff_time
        }
        
        # Process request
        return await handler(event, data)