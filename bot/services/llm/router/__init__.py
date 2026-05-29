"""LLM Router - модуль маршрутизации групповых сообщений через LangGraph."""

from .state import (
    RouterState,
    INLINE_CHOICE_PREFIX,
    INLINE_CHOICE_CONFIRM,
    INLINE_CHOICE_CHANGE,
    INLINE_CHOICE_DELETE,
    INLINE_CHOICE_IGNORE,
    INLINE_CHOICE_MANUAL,
    GROUP_CHOICE_PREFIX,
)
from .graph import build_llm_router_graph
from .waiters import (
    await_inline_choice,
    resolve_inline_choice,
    await_group_choice,
    resolve_group_choice,
    await_text_input,
    resolve_text_input,
    has_pending_text_input,
)

__all__ = [
    "RouterState",
    "build_llm_router_graph",
    # Экспорт для callback-моста и узла ожидания
    "await_inline_choice",
    "resolve_inline_choice",
    # Экспорт для выбора групп
    "await_group_choice",
    "resolve_group_choice",
    # Экспорт для текстового ввода
    "await_text_input",
    "resolve_text_input",
    "has_pending_text_input",
    # Константы
    "INLINE_CHOICE_PREFIX",
    "INLINE_CHOICE_CONFIRM",
    "INLINE_CHOICE_CHANGE",
    "INLINE_CHOICE_DELETE",
    "INLINE_CHOICE_IGNORE",
    "INLINE_CHOICE_MANUAL",
    "GROUP_CHOICE_PREFIX",
]
