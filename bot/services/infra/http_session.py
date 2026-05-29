from typing import Optional

import aiohttp
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram import Bot

from config import Config
from bot.utils.logger import logger


def _build_client_timeout(
    total_s: Optional[float],
    connect_s: Optional[float],
    read_s: Optional[float],
) -> aiohttp.ClientTimeout:
    if total_s is not None and connect_s is None and read_s is None:
        return aiohttp.ClientTimeout(total=total_s)
    return aiohttp.ClientTimeout(total=total_s, connect=connect_s, sock_read=read_s)


def build_telegram_session(config: Config) -> AiohttpSession:
    logger.info(
        "http_session: building session total=%s connect=%s read=%s",
        config.bot.tg_timeout_total_s,
        config.bot.tg_timeout_connect_s,
        config.bot.tg_timeout_read_s,
    )
    _timeout = _build_client_timeout(
        total_s=config.bot.tg_timeout_total_s,
        connect_s=config.bot.tg_timeout_connect_s,
        read_s=config.bot.tg_timeout_read_s,
    )

    connector_limit = 100
    _connector = aiohttp.TCPConnector(limit=connector_limit, enable_cleanup_closed=True)
    logger.info("http_session: tcp_connector limit=%s", connector_limit)

    return AiohttpSession(timeout=10)


async def recreate_bot_session(bot: Bot, config: Config) -> None:
    try:
        old = getattr(bot, "session", None)
        if old:
            try:
                logger.info("http_session: closing old bot session before recreation")
                await old.close()
            except Exception:
                pass
        new_session = build_telegram_session(config)
        bot.session = new_session
        logger.info("http_session: bot session recreated successfully")
    except Exception:
        raise
