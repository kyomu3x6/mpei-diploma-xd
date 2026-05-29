"""Bot commands setup module."""

from aiogram import Bot
from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeDefault, BotCommandScopeChat, BotCommandScopeAllGroupChats, BotCommandScopeChatAdministrators
from aiogram.exceptions import TelegramBadRequest

from config import config
from bot.utils.logger import logger
from bot.utils.retry import safe_call


async def set_default_commands(bot: Bot) -> None:
    """Set default bot commands."""
    commands_chat = [
        BotCommand(command="start", description="Start the bot"),
        BotCommand(command="help", description="Есть вопрос"),
        BotCommand(command="examples", description="Примеры"),
        BotCommand(command="tasks", description="Свои задачи"),
        BotCommand(command="mytasks", description="Поставленные задачи"),
        # BotCommand(command="registry", description="Зарегестрироваться в этом чате"),

    ]
    
    commands_group = [
        # BotCommand(command="start", description="Start the bot"),
        # BotCommand(command="hello", description="Поздороваться"),
        BotCommand(command="help", description="Есть вопрос"),
        BotCommand(command="tasks", description="Свои задачи"),
        BotCommand(command="mytasks", description="Поставленные задачи"),
        BotCommand(command="registry", description="Зарегестрироваться в этом чате"),
        # BotCommand(command="cancelvoice", description="Отменить отправку голосового сообщения"),

    ]
    await safe_call(
        bot.set_my_commands,
        commands_chat,
        scope=BotCommandScopeAllPrivateChats(),
        retries=2,
        base_delay=0.5,
        max_delay=3.0,
    )
    await safe_call(
        bot.set_my_commands,
        commands_group,
        scope=BotCommandScopeAllGroupChats(),
        retries=2,
        base_delay=0.5,
        max_delay=3.0,
    )
    logger.info("Default commands set")


# async def set_admin_commands(bot: Bot) -> None:
#     """Set admin commands for admin users."""
    # admin_commands = [
    #     BotCommand(command="start", description="Start the bot"),
    #     BotCommand(command="help", description="Get help"),
    #     BotCommand(command="settings", description="Bot settings"),
    #     BotCommand(command="stats", description="Your statistics"),
    #     BotCommand(command="cancel", description="Cancel current operation"),
    #     # Admin commands
    #     BotCommand(command="admin", description="Admin panel"),
    #     BotCommand(command="stats_admin", description="Bot statistics"),
    #     BotCommand(command="broadcast", description="Send broadcast"),
    #     BotCommand(command="users", description="User list"),
    #     BotCommand(command="user_info", description="User information"),
    #     BotCommand(command="ban", description="Ban user"),
    #     BotCommand(command="unban", description="Unban user"),
    # ]
    #
    # Set admin commands for each admin
    # for admin_id in config.bot.admin_ids:
    #     try:
    # await bot.set_my_commands(
    #     admin_commands,
    #     scope=BotCommandScopeChatAdministrators(chat_id=config.bot.group_id)
    # )
    # logger.info(f"Admin commands set for user {admin_id}")
    # except Exception as e:
    #     logger.error(f"Failed to set admin commands for {admin_id}: {e}")
    # raw = (config.bot.group_id or "").strip()
    # if not raw:
    #     logger.warning("GROUP_ID is not set; skipping admin commands.")
    #     return
    #
    # # Try to parse numeric chat id; fall back to string (e.g., @username)
    # try:
    #     chat_id = int(raw)
    # except ValueError:
    #     chat_id = raw  # allow @username
    #
    # try:
    #     await bot.set_my_commands(
    #         admin_commands,
    #         scope=BotCommandScopeChatAdministrators(chat_id=chat_id)
    #     )
    #     logger.info(f"Admin commands set for chat {raw}")
    # except TelegramBadRequest as e:
    #     logger.error(f"Failed to set admin commands for chat '{raw}': {e}")

async def setup_bot_commands(bot: Bot) -> None:
    """Setup all bot commands."""
    await set_default_commands(bot)
    # await set_admin_commands(bot)
