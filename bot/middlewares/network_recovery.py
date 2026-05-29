from typing import Any, Awaitable, Callable, Dict, Union

from aiogram import BaseMiddleware, Bot
from aiogram.types import Message, CallbackQuery
from aiogram.exceptions import TelegramNetworkError
from aiohttp import ClientConnectorError, ClientOSError, ServerDisconnectedError

from bot.utils.logger import logger
from bot.services.infra.http_session import recreate_bot_session
from config import config


NETWORK_ERRORS = (
    TelegramNetworkError,
    ClientConnectorError,
    ClientOSError,
    ServerDisconnectedError,
    TimeoutError,
)


class NetworkRecoveryMiddleware(BaseMiddleware):
    """
    Middleware that attempts to recreate bot's aiohttp session on network-level failures.
    It does not retry handler execution to avoid duplicate side effects; it only refreshes session.
    """

    async def __call__(
        self,
        handler: Callable[[Union[Message, CallbackQuery], Dict[str, Any]], Awaitable[Any]],
        event: Union[Message, CallbackQuery],
        data: Dict[str, Any]
    ) -> Any:
        try:
            return await handler(event, data)
        except NETWORK_ERRORS as e:
            # Try to recover the session and re-raise
            try:
                bot: Bot = data["bot"]  # aiogram injects bot into data
                logger.warning(
                    "network_recovery: network error caught err=%s type=%s. Recreating bot session...",
                    e,
                    type(e).__name__,
                )
                await recreate_bot_session(bot, config)
                logger.info("network_recovery: bot session has been recreated")
            except Exception as rec_e:
                logger.error("network_recovery: failed to recreate bot session: %s", rec_e)
            raise


