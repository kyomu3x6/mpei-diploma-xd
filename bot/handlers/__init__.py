"""Handlers package initialization."""

from aiogram import Router

from bot.handlers import commands, messages, callbacks, errors, admin, maintenance
from bot.handlers.callbacks import executor_flow


def setup_routers() -> Router:
    """
    Setup and include all routers.
    
    Returns:
        Main router with all sub-routers included
    """
    router = Router()
    
    # Include all sub-routers
    router.include_router(commands.router)
    router.include_router(admin.router)
    # executor_flow должен быть ПЕРЕД messages, чтобы FSM handler комментария
    # имел приоритет над универсальными message handlers
    router.include_router(executor_flow.router)
    router.include_router(messages.router)
    router.include_router(callbacks.router)
    router.include_router(maintenance.router)
    router.include_router(errors.router)
    
    return router
