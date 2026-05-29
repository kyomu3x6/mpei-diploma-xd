"""Maintenance utilities module."""

from datetime import datetime, timedelta
from typing import Optional, Dict, Any

from aiogram.fsm.storage.base import BaseStorage, StorageKey

from config import config
from bot.utils.logger import logger


async def is_maintenance_active(
    storage: Optional[BaseStorage] = None,
    bot_id: Optional[int] = None,
    user_id: Optional[int] = None
) -> bool:
    """
    Check if maintenance mode is active.
    
    Args:
        storage: FSM storage instance
        bot_id: Bot ID for storage key
        user_id: User ID for storage key
        
    Returns:
        True if maintenance is active, False otherwise
    """
    # Check config-based maintenance
    if config.maintenance.enabled:
        return True
    
    # Check dynamic maintenance from storage
    if storage and bot_id and user_id:
        try:
            key = StorageKey(bot_id=bot_id, chat_id=user_id, user_id=user_id)
            data = await storage.get_data(key=key)
            maintenance_info = data.get("maintenance_mode", {})
            
            if maintenance_info.get("enabled", False):
                # Check if maintenance has expired
                end_time = maintenance_info.get("end_time")
                if end_time:
                    end_dt = datetime.fromisoformat(end_time)
                    if datetime.now() > end_dt:
                        # Maintenance has expired, disable it
                        await disable_maintenance(storage, bot_id, user_id)
                        return False
                return True
        except Exception as e:
            logger.error(f"Failed to check maintenance status: {e}")
    
    return False


async def get_maintenance_info(
    storage: Optional[BaseStorage] = None,
    bot_id: Optional[int] = None,
    user_id: Optional[int] = None
) -> Dict[str, Any]:
    """
    Get maintenance information.
    
    Args:
        storage: FSM storage instance
        bot_id: Bot ID for storage key
        user_id: User ID for storage key
        
    Returns:
        Dictionary with maintenance information
    """
    info = {
        "enabled": False,
        "message": config.maintenance.message,
        "end_time": config.maintenance.estimated_end_time,
        "allow_admins": config.maintenance.allow_admins
    }
    
    # Check config-based maintenance
    if config.maintenance.enabled:
        info["enabled"] = True
        info["source"] = "config"
        return info
    
    # Check dynamic maintenance
    if storage and bot_id and user_id:
        try:
            key = StorageKey(bot_id=bot_id, chat_id=user_id, user_id=user_id)
            data = await storage.get_data(key=key)
            maintenance_data = data.get("maintenance_mode", {})
            
            if maintenance_data.get("enabled", False):
                info.update(maintenance_data)
                info["source"] = "dynamic"
        except Exception as e:
            logger.error(f"Failed to get maintenance info: {e}")
    
    return info


async def enable_maintenance(
    storage: BaseStorage,
    bot_id: int,
    user_id: int,
    message: str,
    duration_minutes: Optional[int] = None,
    admin_id: Optional[int] = None
) -> bool:
    """
    Enable maintenance mode.
    
    Args:
        storage: FSM storage instance
        bot_id: Bot ID for storage key
        user_id: User ID for storage key
        message: Maintenance message
        duration_minutes: Duration in minutes (optional)
        admin_id: ID of admin who enabled maintenance
        
    Returns:
        True if successful, False otherwise
    """
    try:
        key = StorageKey(bot_id=bot_id, chat_id=user_id, user_id=user_id)
        data = await storage.get_data(key=key)
        
        maintenance_info = {
            "enabled": True,
            "message": message,
            "started_at": datetime.now().isoformat(),
            "started_by": admin_id
        }
        
        if duration_minutes:
            end_time = datetime.now() + timedelta(minutes=duration_minutes)
            maintenance_info["end_time"] = end_time.isoformat()
        
        data["maintenance_mode"] = maintenance_info
        await storage.set_data(key=key, data=data)
        
        logger.info(f"Maintenance enabled by admin {admin_id} for {duration_minutes or 'unlimited'} minutes")
        return True
        
    except Exception as e:
        logger.error(f"Failed to enable maintenance: {e}")
        return False


async def disable_maintenance(
    storage: BaseStorage,
    bot_id: int,
    user_id: int
) -> bool:
    """
    Disable maintenance mode.
    
    Args:
        storage: FSM storage instance
        bot_id: Bot ID for storage key
        user_id: User ID for storage key
        
    Returns:
        True if successful, False otherwise
    """
    try:
        key = StorageKey(bot_id=bot_id, chat_id=user_id, user_id=user_id)
        data = await storage.get_data(key=key)
        
        if "maintenance_mode" in data:
            del data["maintenance_mode"]
            await storage.set_data(key=key, data=data)
        
        logger.info("Maintenance mode disabled")
        return True
        
    except Exception as e:
        logger.error(f"Failed to disable maintenance: {e}")
        return False


def format_maintenance_time(end_time: Optional[str]) -> str:
    """
    Format maintenance end time for display.
    
    Args:
        end_time: ISO format datetime string
        
    Returns:
        Formatted time string
    """
    if not end_time:
        return "No time limit"
    
    try:
        end_dt = datetime.fromisoformat(end_time)
        now = datetime.now()
        
        if end_dt <= now:
            return "Expired"
        
        duration = end_dt - now
        days = duration.days
        hours = duration.seconds // 3600
        minutes = (duration.seconds % 3600) // 60
        
        parts = []
        if days > 0:
            parts.append(f"{days}d")
        if hours > 0:
            parts.append(f"{hours}h")
        if minutes > 0 or not parts:
            parts.append(f"{minutes}m")
        
        return " ".join(parts)
        
    except Exception:
        return "Invalid time"