"""Maintenance mode middleware module."""

from typing import Any, Awaitable, Callable, Dict, Union
from datetime import datetime

from aiogram import BaseMiddleware
from aiogram.types import Message, CallbackQuery, InlineQuery
from aiogram.fsm.storage.base import StorageKey

from config import config
from bot.utils.logger import logger


class MaintenanceMiddleware(BaseMiddleware):
    """Middleware to handle maintenance mode."""
    
    def __init__(self):
        """Initialize maintenance middleware."""
        self.maintenance_storage_key = "maintenance_mode"
        
    async def __call__(
        self,
        handler: Callable[[Union[Message, CallbackQuery, InlineQuery], Dict[str, Any]], Awaitable[Any]],
        event: Union[Message, CallbackQuery, InlineQuery],
        data: Dict[str, Any]
    ) -> Any:
        """
        Check if bot is in maintenance mode.
        
        Args:
            handler: Request handler
            event: Message, CallbackQuery, or InlineQuery event
            data: Additional data
            
        Returns:
            Handler result or None if maintenance mode is active
        """
        user = event.from_user
        if not user:
            return await handler(event, data)
        
        # Check dynamic maintenance status from storage
        storage = data.get("state_storage")
        maintenance_info = None
        
        if storage:
            try:
                key = StorageKey(bot_id=data["bot"].id, chat_id=user.id, user_id=user.id)
                maintenance_data = await storage.get_data(key=key, default={})
                maintenance_info = maintenance_data.get(self.maintenance_storage_key)
            except Exception as e:
                logger.error(f"Failed to get maintenance status from storage: {e}")
        
        # Check if maintenance is enabled (from config or dynamic)
        is_maintenance = config.maintenance.enabled or (maintenance_info and maintenance_info.get("enabled", False))
        
        if not is_maintenance:
            return await handler(event, data)
        
        # Allow admins if configured
        if config.maintenance.allow_admins and user.id in config.bot.admin_ids:
            logger.info(f"Admin {user.id} accessed bot during maintenance")
            return await handler(event, data)
        
        # Prepare maintenance message
        message = config.maintenance.message
        if maintenance_info and maintenance_info.get("message"):
            message = maintenance_info["message"]
        
        # Add estimated end time if available
        end_time = config.maintenance.estimated_end_time
        if maintenance_info and maintenance_info.get("end_time"):
            end_time = maintenance_info["end_time"]
        
        if end_time:
            try:
                end_dt = datetime.fromisoformat(end_time)
                now = datetime.now()
                if end_dt > now:
                    duration = end_dt - now
                    hours = duration.total_seconds() // 3600
                    minutes = (duration.total_seconds() % 3600) // 60
                    
                    if hours > 0:
                        message += f"\n\n⏱ Estimated time: {int(hours)}h {int(minutes)}m"
                    else:
                        message += f"\n\n⏱ Estimated time: {int(minutes)} minutes"
            except Exception as e:
                logger.error(f"Failed to parse end time: {e}")
        
        # Send maintenance message
        logger.info(f"User {user.id} blocked by maintenance mode")
        
        if isinstance(event, Message):
            await event.answer(message)
        elif isinstance(event, CallbackQuery):
            await event.answer(message, show_alert=True)
        elif isinstance(event, InlineQuery):
            await event.answer(
                results=[],
                switch_pm_text="Bot is under maintenance",
                switch_pm_parameter="maintenance"
            )
        
        return None