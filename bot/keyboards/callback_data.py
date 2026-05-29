"""Callback data factories."""

from typing import Optional
from aiogram.filters.callback_data import CallbackData


class MenuCallback(CallbackData, prefix="menu"):
    """Menu navigation callback data."""

    action: str
    page: Optional[int] = None
    item_id: Optional[int] = None


class ActionCallback(CallbackData, prefix="action"):
    """Generic action callback data."""

    action: str
    value: Optional[str] = None


class PaginationCallback(CallbackData, prefix="page"):
    """Pagination callback data."""

    page: int
    total: int
    action: Optional[str] = None


class ConfirmCallback(CallbackData, prefix="confirm"):
    """Confirmation callback data."""

    action: str
    confirmed: bool
    data: Optional[str] = None


class SuggestDeadlineCallback(CallbackData, prefix="suggdl"):
    """Callback для принятия/отклонения предложенного дедлайна после создания задачи.

    deadline_iso: дата в формате YYYY-MM-DDTHHMM (без двоеточий в времени).
    """

    task_id: int
    deadline_iso: str
    action: str  # "accept" | "decline"


class UserCallback(CallbackData, prefix="user"):
    """User-related callback data."""

    action: str
    user_id: int
    data: Optional[str] = None


class SettingsCallback(CallbackData, prefix="settings"):
    """Settings callback data."""

    category: str
    action: str
    value: Optional[str] = None


class TasksCallback(CallbackData, prefix="tasks"):
    """Tasks callback data"""
    action: str
    task_id: Optional[int] = None
    owner_user_id: Optional[int] = None
    page: Optional[int] = None
    filter: Optional[str] = None
    sort_dir: Optional[str] = None
    selected_chat_id: Optional[int] = None


class OthersTasksCallback(CallbackData, prefix="otasks"):
    """Callback data для просмотра задач другого пользователя (только просмотр).

    initiator_user_id — кто инициировал просмотр (ему одному доступны кнопки).
    assignee_username — чей список задач показываем (без @).
    assignee_user_id — telegram user_id пользователя (для пользователей без username).
    """
    action: str
    task_id: Optional[int] = None
    initiator_user_id: int
    assignee_username: str
    assignee_user_id: Optional[int] = None
    page: Optional[int] = None
    filter: Optional[str] = None
    sort_dir: Optional[str] = None
    selected_chat_id: Optional[int] = None


class ChatSelectCallback(CallbackData, prefix="chatsel"):
    """Callback data для выбора чата при просмотре задач в личном чате.
    
    list_type — тип списка: tasks, mytasks, others_tasks
    owner_user_id — кто вызвал команду
    """
    action: str
    list_type: str
    owner_user_id: int
    chat_id: Optional[int] = None
    page: Optional[int] = None
    assignee_username: Optional[str] = None
    assignee_user_id: Optional[int] = None


class ExecutorFlowCallback(CallbackData, prefix="exflow"):
    """Callback data для флоу исполнитель → автор задачи.
    
    action — действие: submit, reschedule, cancel
    task_id — ID задачи
    owner_user_id — ID автора задачи
    selected_chat_id — ID выбранного чата (опционально)
    """
    action: str
    task_id: int
    owner_user_id: int
    selected_chat_id: Optional[int] = None


class AuthorResponseCallback(CallbackData, prefix="authresp"):
    """Callback data для ответа автора на запрос исполнителя.
    
    action — действие: confirm, rework, accept, reject, suggest, change_deadline, change_executor, cancel_confirm
    task_id — ID задачи
    author_user_id — ID автора задачи
    executor_user_id — ID исполнителя (опционально)
    """
    action: str
    task_id: int
    author_user_id: int
    executor_user_id: Optional[int] = None


class DeadlinePickerCallback(CallbackData, prefix="dlpick"):
    """Callback data для выбора дедлайна.
    
    action — действие: 1h, 1d, 3d, 1w
    task_id — ID задачи
    user_id — ID пользователя
    flow_type — тип флоу: reschedule, suggest
    selected_chat_id — ID выбранного чата (опционально)
    """
    action: str
    task_id: int
    user_id: int
    flow_type: str
    selected_chat_id: Optional[int] = None


class ExecutorSelectCallback(CallbackData, prefix="exsel"):
    """Callback data для выбора нового исполнителя.
    
    action — действие: select
    task_id — ID задачи
    author_user_id — ID автора задачи
    new_executor_user_id — ID нового исполнителя
    new_executor_username — username нового исполнителя (опционально)
    """
    action: str
    task_id: int
    author_user_id: int
    new_executor_user_id: int
    new_executor_username: Optional[str] = None


class MeetingItemCallback(CallbackData, prefix="meetitem"):
    """Callback data для accept/reject action item из встречи."""

    action: str  # accept | reject
    job_id: int
    item_id: int


