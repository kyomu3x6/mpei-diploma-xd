"""Определение состояния графа маршрутизации и константы."""

from __future__ import annotations

from typing import Any, Dict, Literal, Optional, TypedDict
from aiogram.types import Message


# ===== Inline choice (кнопки) — константы =====
INLINE_CHOICE_PREFIX = "choice"
INLINE_CHOICE_CONFIRM = "confirm"
INLINE_CHOICE_CHANGE = "change"
INLINE_CHOICE_DELETE = "delete"
INLINE_CHOICE_IGNORE = "ignore"
INLINE_CHOICE_MANUAL = "manual"
GROUP_CHOICE_PREFIX = "group"


class RouterState(TypedDict, total=False):
    """Состояние для графа маршрутизации групповых сообщений.

    - text: нормализованный текст сообщения (с учётом reply-префикса)
    - message: исходный объект Message
    - action: результат решения роутера: create_task|clarification_task|list_tasks|help|ignore
    - context: произвольный контейнер для расширений
    - trace: история взаимодействий с LLM для текущей задачи
    """

    text: str
    message: Message
    original: Message
    original_pending: Optional[Dict[str, Any]]
    action: Optional[Literal[
        "create_task",
        "clarification_task",
        "change_task",
        "complete_task",
        "accept_task",
        "list_tasks",
        "list_others_tasks",
        "list_mytasks",
        "help",
        "cancel_task",
        "ignore",
    ]]
    forced_action: Optional[Literal[
        "create_task",
    ]]
    context: Dict[str, Any]
    changing_state: Optional[Literal[
        "changing",
        "none",
    ]]
    trace: Optional[Dict[str, Any]]
    changing_state: Optional[Literal[
        "changing",
        "none",
    ]]
    pending_state: Optional[Literal[
        "pending_simple",
        "pending_clarification_or_empty",
        "changing_simple",
        "not_pending_or_changing",
    ]]
    pending_task: Optional[Dict[str, Any]]
    changing_task: Optional[Dict[str, Any]]
    complete_clarification_reply: Optional[bool]  # Маркер для ответа на clarification для complete_task
    complete_clarification_trigger_text: Optional[str]  # Исходное сообщение пользователя, вызвавшее уточнение (аналогично pending_task для create_task)
    validation_result: Optional[Dict[str, Any]]
    clarification_result: Optional[Dict[str, Any]]
    change_validation_result: Optional[Dict[str, Any]]
    change_clarification_result: Optional[Dict[str, Any]]
    changing_result: Optional[Dict[str, Any]]
    complete_validation_result: Optional[Dict[str, Any]]
    accept_validation_result: Optional[Dict[str, Any]]
    clar_token_acquired: bool
    changing_token_acquired: bool
    # Признаки голосового ввода (пробрасываются из handlers)
    from_voice: bool
    voice_duration: Optional[int]
    # Результат выбора из inline-клавиатуры (три состояния)
    inline_choice: Optional[Literal[
        "confirm",
        "change",
        "delete",
        "ignore",
    ]]
    # Результат подтверждения изменения задачи (два состояния)
    change_confirmation: Optional[Literal[
        "confirm",
        "ignore",
    ]]
    # Признак "жёсткого" обращения к боту (по умолчанию "false")
    hard_handler_state: Optional[Literal[
        "true",
        "false",
    ]]
    # Идентификаторы и статусы задач, созданных/обновлённых ранее в графе
    created_task_id: Optional[int]
    created_task_status: Optional[str]
    updated_task_id: Optional[int]
    updated_task_status: Optional[str]
    # ID сообщения «Подтверждено» — для reply-предложения дедлайна
    confirm_message_id: Optional[int]
    target_chat_id: Optional[int]
    target_task_id: Optional[int]
    # Объяснение решения роутера (LLM)
    router_reasoning: Optional[str]
    # Временное сообщение о том, что бот «думает» (для LLM-валидаций)
    thinking_message: Optional[Message]
    # Флаг отмены валидации пользователем
    validation_cancelled: Optional[bool]
    # ID сессии для группировки LLM-логов одного прохода графа
    llm_session_id: Optional[str]
    # Контекст для helper-агента
    helper_context: Optional[Dict[str, Any]]
    # Результат оценки загруженности исполнителя (workload defender)
    workload_assessment: Optional[Dict[str, Any]]
    # Результат перераспределения (предложенный дедлайн/исполнитель)
    workload_suggestion: Optional[Dict[str, Any]]
    # Выбор пользователя по предложению перераспределения ("accept" | "decline")
    workload_choice: Optional[str]

