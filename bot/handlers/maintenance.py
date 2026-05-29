"""Maintenance mode handlers module."""

from datetime import datetime, timedelta

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import StorageKey

from config import config
from bot.filters.admin import AdminFilter
from bot.keyboards.inline import InlineKeyboardBuilder
# from bot.keyboards.reply import get_cancel_keyboard, get_main_keyboard
from bot.utils.logger import logger
from bot.services.infra.locale_loader import get_text

router = Router(name="maintenance")
router.message.filter(AdminFilter())
router.callback_query.filter(AdminFilter())


class MaintenanceStates(StatesGroup):
    """Maintenance configuration states."""
    setting_message = State()
    setting_duration = State()


@router.message(Command("maintenance"))
async def cmd_maintenance(message: Message, state: FSMContext):
    """Handle /maintenance command - show maintenance menu."""
    # Get current maintenance status
    storage = state.storage
    key = StorageKey(bot_id=message.bot.id, chat_id=message.chat.id, user_id=message.from_user.id)
    data = await storage.get_data(key=key)
    maintenance_info = data.get("maintenance_mode", {})
    
    is_active = config.maintenance.enabled or maintenance_info.get("enabled", False)
    
    status_text = "🔴 Active" if is_active else "🟢 Inactive"

    header = get_text("maintenance.menu_header")
    status_line = get_text("maintenance.menu_status_line").format(status_text=status_text)

    text = f"{header}\n{status_line}"
    
    if is_active:
        message_text = maintenance_info.get("message", config.maintenance.message)
        text += f"\nMessage: {message_text[:50]}..."
        
        end_time = maintenance_info.get("end_time", config.maintenance.estimated_end_time)
        if end_time:
            text += f"\nEnd time: {end_time}"
    
    # Create keyboard
    builder = InlineKeyboardBuilder()
    
    if is_active:
        builder.button(
            text="🟢 Disable Maintenance",
            callback_data="maintenance:disable",
        )
        builder.button(
            text="📝 Update Message",
            callback_data="maintenance:update_message",
        )
    else:
        builder.button(
            text="🔴 Enable Maintenance",
            callback_data="maintenance:enable",
        )
    
    builder.button(
        text="⚡ Quick Maintenance (30 min)",
        callback_data="maintenance:quick",
    )
    builder.button(
        text="📢 Notify Users",
        callback_data="maintenance:notify",
    )
    
    builder.adjust(1)
    
    await message.answer(text, reply_markup=builder.as_markup())


@router.callback_query(F.data == "maintenance:enable")
async def handle_enable_maintenance(callback: CallbackQuery, state: FSMContext):
    """Enable maintenance mode."""
    await callback.message.edit_text(
        get_text("maintenance.enable_prompt_message"),
        reply_markup=None,
    )
    
    await state.set_state(MaintenanceStates.setting_message)
    await callback.answer()


@router.message(MaintenanceStates.setting_message)
async def process_maintenance_message(message: Message, state: FSMContext):
    """Process maintenance message."""
    await state.update_data(maintenance_message=message.text)
    
    # Create duration keyboard
    builder = InlineKeyboardBuilder()
    
    durations = [
        ("30 minutes", "30m"),
        ("1 hour", "1h"),
        ("2 hours", "2h"),
        ("4 hours", "4h"),
        ("8 hours", "8h"),
        ("1 day", "1d"),
        ("No limit", "unlimited"),
    ]
    
    for text, value in durations:
        builder.button(text=text, callback_data=f"duration:{value}")
    
    builder.adjust(2)
    
    await message.answer(
        get_text("maintenance.duration_prompt"),
        reply_markup=builder.as_markup(),
    )
    
    await state.set_state(MaintenanceStates.setting_duration)


@router.callback_query(F.data.startswith("duration:"), MaintenanceStates.setting_duration)
async def handle_duration_selection(callback: CallbackQuery, state: FSMContext):
    """Handle duration selection."""
    duration = callback.data.split(":")[1]
    data = await state.get_data()
    
    # Calculate end time
    end_time = None
    if duration != "unlimited":
        now = datetime.now()
        if duration.endswith("m"):
            minutes = int(duration[:-1])
            end_dt = now + timedelta(minutes=minutes)
        elif duration.endswith("h"):
            hours = int(duration[:-1])
            end_dt = now + timedelta(hours=hours)
        elif duration.endswith("d"):
            days = int(duration[:-1])
            end_dt = now + timedelta(days=days)
        
        end_time = end_dt.isoformat()
    
    # Save maintenance info to storage
    storage = state.storage
    key = StorageKey(bot_id=callback.bot.id, chat_id=callback.message.chat.id, user_id=callback.from_user.id)
    
    maintenance_info = {
        "enabled": True,
        "message": data["maintenance_message"],
        "end_time": end_time,
        "started_at": datetime.now().isoformat(),
        "started_by": callback.from_user.id
    }
    
    current_data = await storage.get_data(key=key)
    current_data["maintenance_mode"] = maintenance_info
    await storage.set_data(key=key, data=current_data)
    
    # Update message
    duration_text = duration if duration != "unlimited" else "No time limit"
    summary_template = get_text("maintenance.enabled_summary")
    await callback.message.edit_text(
        summary_template.format(
            message=data["maintenance_message"],
            duration_text=duration_text,
        )
    )
    
    # Log action
    logger.info(f"Admin {callback.from_user.id} enabled maintenance mode for {duration}")
    
    await state.clear()
    await callback.answer("Maintenance mode enabled!")


@router.callback_query(F.data == "maintenance:disable")
async def handle_disable_maintenance(callback: CallbackQuery, state: FSMContext):
    """Disable maintenance mode."""
    # Clear maintenance info from storage
    storage = state.storage
    key = StorageKey(bot_id=callback.bot.id, chat_id=callback.message.chat.id, user_id=callback.from_user.id)
    
    current_data = await storage.get_data(key=key)
    if "maintenance_mode" in current_data:
        del current_data["maintenance_mode"]
        await storage.set_data(key=key, data=current_data)
    
    await callback.message.edit_text(
        get_text("maintenance.disabled_summary")
    )
    
    logger.info(f"Admin {callback.from_user.id} disabled maintenance mode")
    await callback.answer("Maintenance mode disabled!")


@router.callback_query(F.data == "maintenance:quick")
async def handle_quick_maintenance(callback: CallbackQuery, state: FSMContext):
    """Enable quick 30-minute maintenance."""
    # Save maintenance info
    storage = state.storage
    key = StorageKey(bot_id=callback.bot.id, chat_id=callback.message.chat.id, user_id=callback.from_user.id)
    
    end_time = (datetime.now() + timedelta(minutes=30)).isoformat()
    
    maintenance_info = {
        "enabled": True,
        "message": get_text("reminders.maintenance_quick_message"),
        "end_time": end_time,
        "started_at": datetime.now().isoformat(),
        "started_by": callback.from_user.id,
    }
    
    current_data = await storage.get_data(key=key)
    current_data["maintenance_mode"] = maintenance_info
    await storage.set_data(key=key, data=current_data)
    
    await callback.message.edit_text(
        get_text("maintenance.quick_enabled_summary")
    )
    
    logger.info(f"Admin {callback.from_user.id} enabled quick maintenance")
    await callback.answer("Quick maintenance enabled!")


@router.callback_query(F.data == "maintenance:notify")
async def handle_notify_users(callback: CallbackQuery):
    """Send maintenance notification to all users."""
    # This is a placeholder - in real implementation, you'd broadcast to all users
    await callback.answer(
        get_text("maintenance.notify_placeholder"),
        show_alert=True,
    )


@router.callback_query(F.data == "maintenance:update_message")
async def handle_update_message(callback: CallbackQuery, state: FSMContext):
    """Update maintenance message."""
    await callback.message.edit_text(
        get_text("maintenance.update_message_prompt"),
        reply_markup=None,
    )
    
    await state.set_state(MaintenanceStates.setting_message)
    await state.update_data(update_only=True)
    await callback.answer()


@router.message(Command("maintenance_status"))
async def cmd_maintenance_status(message: Message, state: FSMContext):
    """Show detailed maintenance status."""
    storage = state.storage
    key = StorageKey(bot_id=message.bot.id, chat_id=message.chat.id, user_id=message.from_user.id)
    data = await storage.get_data(key=key)
    maintenance_info = data.get("maintenance_mode", {})
    
    is_active = config.maintenance.enabled or maintenance_info.get("enabled", False)
    
    if not is_active:
        await message.answer(get_text("maintenance.status_not_active"))
        return

    # Build detailed status
    text = get_text("maintenance.status_header") + "\n\n"

    if config.maintenance.enabled:
        text += get_text("maintenance.status_config_block_header") + "\n"
        text += f"Message: {config.maintenance.message}\n"
        if config.maintenance.estimated_end_time:
            text += f"End time: {config.maintenance.estimated_end_time}\n"
        text += "\n"

    if maintenance_info.get("enabled"):
        text += get_text("maintenance.status_dynamic_block_header") + "\n"
        text += f"Message: {maintenance_info.get('message', 'N/A')}\n"
        text += f"Started: {maintenance_info.get('started_at', 'Unknown')}\n"
        text += f"Started by: User {maintenance_info.get('started_by', 'Unknown')}\n"

        if maintenance_info.get("end_time"):
            end_dt = datetime.fromisoformat(maintenance_info["end_time"])
            now = datetime.now()
            if end_dt > now:
                remaining = end_dt - now
                hours = remaining.total_seconds() // 3600
                minutes = (remaining.total_seconds() % 3600) // 60
                text += get_text("maintenance.status_time_remaining").format(
                    h=int(hours),
                    m=int(minutes),
                ) + "\n"
            else:
                text += get_text("maintenance.status_time_passed") + "\n"

    await message.answer(text)


# Auto-disable maintenance when time expires
async def check_maintenance_expiry(bot, storage):
    """Check and disable expired maintenance."""
    # This would be called periodically by a scheduler
    # For now, it's just a helper function
    pass
