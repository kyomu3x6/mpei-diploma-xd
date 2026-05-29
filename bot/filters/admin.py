"""Admin filter module."""

from typing import Union

from aiogram.filters import BaseFilter
from aiogram.types import Message, CallbackQuery

from config import config


class AdminFilter(BaseFilter):
    """Filter to check if user is admin."""
    
    async def __call__(
        self,
        event: Union[Message, CallbackQuery]
    ) -> bool:
        """
        Check if user is admin.
        
        Args:
            event: Message or CallbackQuery event
            
        Returns:
            True if user is admin, False otherwise
        """
        user_id = event.from_user.id
        return user_id in config.bot.admin_ids