"""Middlewares package initialization."""

from aiogram import Dispatcher

from bot.middlewares.throttling import ThrottlingMiddleware
from bot.middlewares.database import DatabaseMiddleware
from bot.middlewares.logging import LoggingMiddleware
from bot.middlewares.maintenance import MaintenanceMiddleware
from bot.middlewares.request_queue import RequestQueueMiddleware
from bot.middlewares.network_recovery import NetworkRecoveryMiddleware

from bot.services.runtime import registry


def setup_middlewares(dp: Dispatcher) -> None:
    """
    Setup all middlewares.
    
    Args:
        dp: Dispatcher instance
    """
    # Maintenance middleware should be first to block requests early
    dp.message.middleware(MaintenanceMiddleware())
    dp.callback_query.middleware(MaintenanceMiddleware())
    
    # Then logging
    dp.message.middleware(LoggingMiddleware())
    dp.callback_query.middleware(LoggingMiddleware())

    # Network recovery (refresh Bot session on network errors)
    dp.message.middleware(NetworkRecoveryMiddleware())
    dp.callback_query.middleware(NetworkRecoveryMiddleware())

    # Request queue (store all incoming updates)
    request_queue_mw = RequestQueueMiddleware()
    registry.REQUEST_QUEUE = request_queue_mw.queue
    dp.message.middleware(request_queue_mw)
    dp.callback_query.middleware(request_queue_mw)
    
    # Database session
    dp.message.middleware(DatabaseMiddleware())
    dp.callback_query.middleware(DatabaseMiddleware())

    # Throttling last
    dp.message.middleware(ThrottlingMiddleware())
    dp.callback_query.middleware(ThrottlingMiddleware())
