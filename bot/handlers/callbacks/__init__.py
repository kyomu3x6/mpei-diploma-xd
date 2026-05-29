"""Callback query handlers."""

from aiogram import Router

# Создаём главный роутер
router = Router(name="callbacks")

# Импортируем подроутеры (они автоматически зарегистрируются через include_router)
from . import actions
from . import tasks
from . import others_tasks
from . import menu
from . import clarify
from . import bridge
from . import chat_select
# executor_flow регистрируется в handlers/__init__.py перед messages
# чтобы FSM handler комментария имел приоритет

# Включаем подроутеры
router.include_router(actions.router)
router.include_router(tasks.router)
router.include_router(others_tasks.router)
router.include_router(menu.router)
router.include_router(clarify.router)
router.include_router(chat_select.router)
# executor_flow.router убран - регистрируется отдельно в handlers/__init__.py
router.include_router(bridge.router)  # bridge должен быть последним (catch-all)

__all__ = ["router"]

