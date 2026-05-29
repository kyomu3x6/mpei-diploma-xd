"""Bot package initialization."""

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage

from config import config
from bot.utils.logger import logger
from bot.services.infra.http_session import build_telegram_session


def create_bot() -> Bot:
    """Create and configure bot instance."""
    # Build dedicated aiohttp session with configured timeouts
    session = build_telegram_session(config)
    return Bot(
        token=config.bot.token,
        session=session,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML,
            link_preview_is_disabled=True,
            protect_content=False,
        )
    )


def create_dispatcher() -> Dispatcher:
    """Create and configure dispatcher instance."""
    # Choose storage based on configuration
    if config.bot.use_redis:
        try:
            from redis.asyncio import Redis
            redis = Redis.from_url(config.redis.redis_url)
            storage = RedisStorage(redis=redis)
            logger.info("Using Redis storage for FSM")
        except Exception as e:
            logger.warning(f"Failed to connect to Redis: {e}. Using memory storage")
            storage = MemoryStorage()
    else:
        storage = MemoryStorage()
        logger.info("Using memory storage for FSM")
    
    return Dispatcher(storage=storage)