"""Inline keyboard markups."""

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from typing import List, Literal, Optional, Tuple

from database.models import Task

from bot.keyboards.callback_data import MenuCallback, ActionCallback, ConfirmCallback, MeetingItemCallback
from bot.keyboards.callback_data import TasksCallback, OthersTasksCallback, ChatSelectCallback
from bot.keyboards.callback_data import ExecutorFlowCallback, AuthorResponseCallback, DeadlinePickerCallback, ExecutorSelectCallback
from bot.services.infra.locale_loader import get_button_text


def get_start_keyboard() -> InlineKeyboardMarkup:
    """Get start inline keyboard."""
    builder = InlineKeyboardBuilder()

    # Для стартового меню пока оставляем базовые английские подписи (под локализацию при необходимости)
    builder.button(text="👤 Profile", callback_data=MenuCallback(action="profile"))
    builder.button(text="⚙️ Settings", callback_data=MenuCallback(action="settings"))
    builder.button(text="❓ Help", callback_data=MenuCallback(action="help"))
    builder.button(text="📊 Statistics", callback_data=MenuCallback(action="stats"))

    # Adjust layout - 2 buttons per row
    builder.adjust(2)

    return builder.as_markup()


def get_meeting_action_item_keyboard(*, job_id: int, item_id: int) -> InlineKeyboardMarkup:
    """Кнопки подтверждения задачи из встречи."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text=get_button_text("meetings.item_accept", default="✅ Принять"),
        callback_data=MeetingItemCallback(action="accept", job_id=job_id, item_id=item_id).pack(),
    )
    builder.button(
        text=get_button_text("meetings.item_reject", default="❌ Отклонить"),
        callback_data=MeetingItemCallback(action="reject", job_id=job_id, item_id=item_id).pack(),
    )
    builder.adjust(2)
    return builder.as_markup()



def get_clarify_prev_keyboard(target_user_id: int) -> InlineKeyboardMarkup:
    """
    Клава для подтверждения уточнения
    """
    builder = InlineKeyboardBuilder()
    builder.button(
        text=get_button_text("tasks.clarify_yes", default="✅ Да"),
        callback_data=ConfirmCallback(
            action="clarify_prev", confirmed=True, data=str(target_user_id)
        ).pack(),
    )
    # builder.button(
    #     text="❌ Нет",
    #     callback_data=ConfirmCallback(
    #         action="clarify_prev", confirmed=False, data=str(target_user_id)
    #     ).pack(),
    # )

    builder.button(
        text=get_button_text("tasks.clarify_no", default="❌ Нет"),
        callback_data=ActionCallback(
            action="clarify_prev_ignore", value=str(target_user_id)
        ).pack(),
    )

    builder.button(
        text=get_button_text(
            "tasks.clarify_cancel_prev_task",
            default="🚫 Отменить создание прошлой задачи",
        ),  # Сбрасывает статус "clarify" и переводит в "message"
        callback_data=ActionCallback(
            action="clarify_prev_to_new_message", value=str(target_user_id)
        ).pack(),
    )

    builder.adjust(2, 1)
    return builder.as_markup()


TaskFilter = Literal["current", "overdue", "done", "urgent"]


TASKS_PAGE_SIZE = 5


def _get_filter_definitions() -> List[Tuple[TaskFilter, str]]:
    """
    Список доступных фильтров: (код, текст на кнопке).

    Сейчас для компактности используются только эмодзи:
      - current   → ⏳
      - overdue   → ⚠️
      - done      → ✅
      - urgent    → 🔥

    Пока все фильтры отдают одни и те же задачи (выборки в БД не различаются),
    но структура оставлена расширяемой.
    """
    return [
        ("current", get_button_text("tasks.filters_current", default="⚪")),
        ("overdue", get_button_text("tasks.filters_overdue", default="🔴")),
        ("done", get_button_text("tasks.filters_done", default="🟢")),
        ("urgent", get_button_text("tasks.filters_urgent", default="🟡")),
    ]


def _add_filters_row_for_tasks(
    builder: InlineKeyboardBuilder,
    *,
    current_filter: TaskFilter,
    owner_user_id: Optional[int],
    sort_dir: str = "desc",
    selected_chat_id: Optional[int] = None,
) -> None:
    buttons: List[InlineKeyboardButton] = []
    for code, label in _get_filter_definitions():
        is_active = code == current_filter
        # Для активного фильтра показываем направление сортировки
        if is_active:
            arrow = "⬇️" if sort_dir == "desc" else "⬆️"
            text = f"{label}{arrow}"
            # Клик по активному фильтру — инвертируем направление сортировки
            next_sort_dir = "asc" if sort_dir == "desc" else "desc"
        else:
            text = label
            # Клик по другому фильтру — сбрасываем направление по умолчанию (desc)
            next_sort_dir = "desc"
        buttons.append(
            InlineKeyboardButton(
                text=text,
                callback_data=TasksCallback(
                    action="filter",
                    owner_user_id=owner_user_id,
                    page=1,
                    filter=code,
                    sort_dir=next_sort_dir,
                    selected_chat_id=selected_chat_id,
                ).pack(),
            )
        )
    if buttons:
        builder.row(*buttons)


def _add_filters_row_for_my_tasks(
    builder: InlineKeyboardBuilder,
    *,
    current_filter: TaskFilter,
    owner_user_id: Optional[int],
    sort_dir: str = "desc",
    selected_chat_id: Optional[int] = None,
) -> None:
    buttons: List[InlineKeyboardButton] = []
    for code, label in _get_filter_definitions():
        is_active = code == current_filter
        if is_active:
            arrow = "⬇️" if sort_dir == "desc" else "⬆️"
            text = f"{label}{arrow}"
            next_sort_dir = "asc" if sort_dir == "desc" else "desc"
        else:
            text = label
            next_sort_dir = "desc"
        buttons.append(
            InlineKeyboardButton(
                text=text,
                callback_data=TasksCallback(
                    action="my_filter",
                    owner_user_id=owner_user_id,
                    page=1,
                    filter=code,
                    sort_dir=next_sort_dir,
                    selected_chat_id=selected_chat_id,
                ).pack(),
            )
        )
    if buttons:
        builder.row(*buttons)


def _add_filters_row_for_others_tasks(
    builder: InlineKeyboardBuilder,
    *,
    current_filter: TaskFilter,
    initiator_user_id: int,
    assignee_username: str,
    assignee_user_id: Optional[int] = None,
    sort_dir: str = "desc",
) -> None:
    buttons: List[InlineKeyboardButton] = []
    for code, label in _get_filter_definitions():
        is_active = code == current_filter
        if is_active:
            arrow = "⬇️" if sort_dir == "desc" else "⬆️"
            text = f"{label}{arrow}"
            next_sort_dir = "asc" if sort_dir == "desc" else "desc"
        else:
            text = label
            next_sort_dir = "desc"
        buttons.append(
            InlineKeyboardButton(
                text=text,
                callback_data=OthersTasksCallback(
                    action="filter",
                    initiator_user_id=initiator_user_id,
                    assignee_username=assignee_username,
                    assignee_user_id=assignee_user_id,
                    page=1,
                    filter=code,
                    sort_dir=next_sort_dir,
                ).pack(),
            )
        )
    if buttons:
        builder.row(*buttons)


def _paginate_tasks(tasks: List[Task], page: int) -> Tuple[List[Task], int]:
    """
    Возвращает слайс задач для страницы и общее число страниц.
    """
    total = len(tasks)
    if total == 0:
        return [], 1
    total_pages = (total + TASKS_PAGE_SIZE - 1) // TASKS_PAGE_SIZE
    if page < 1:
        page = 1
    if page > total_pages:
        page = total_pages
    start = (page - 1) * TASKS_PAGE_SIZE
    end = start + TASKS_PAGE_SIZE
    return tasks[start:end], total_pages


def _add_pagination_row_for_tasks(
    builder: InlineKeyboardBuilder,
    *,
    page: int,
    total_pages: int,
    owner_user_id: Optional[int],
    current_filter: TaskFilter,
    sort_dir: str,
    selected_chat_id: Optional[int] = None,
) -> None:
    if total_pages <= 1:
        return

    buttons: List[InlineKeyboardButton] = []
    if page > 1:
        buttons.append(
            InlineKeyboardButton(
                text=get_button_text("tasks.list_page_prev", default="⬅️"),
                callback_data=TasksCallback(
                    action="page",
                    owner_user_id=owner_user_id,
                    page=page - 1,
                    filter=current_filter,
                    sort_dir=sort_dir,
                    selected_chat_id=selected_chat_id,
                ).pack(),
            )
        )
    page_indicator_template = get_button_text(
        "tasks.list_page_indicator",
        default="{page}/{total_pages}",
    )
    buttons.append(
        InlineKeyboardButton(
            text=page_indicator_template.format(page=page, total_pages=total_pages),
            callback_data=TasksCallback(
                action="noop",
                owner_user_id=owner_user_id,
                page=page,
                filter=current_filter,
                sort_dir=sort_dir,
                selected_chat_id=selected_chat_id,
            ).pack(),
        )
    )
    if page < total_pages:
        buttons.append(
            InlineKeyboardButton(
                text=get_button_text("tasks.list_page_next", default="➡️"),
                callback_data=TasksCallback(
                    action="page",
                    owner_user_id=owner_user_id,
                    page=page + 1,
                    filter=current_filter,
                    sort_dir=sort_dir,
                    selected_chat_id=selected_chat_id,
                ).pack(),
            )
        )
    builder.row(*buttons)


def _add_pagination_row_for_my_tasks(
    builder: InlineKeyboardBuilder,
    *,
    page: int,
    total_pages: int,
    owner_user_id: Optional[int],
    current_filter: TaskFilter,
    sort_dir: str,
    selected_chat_id: Optional[int] = None,
) -> None:
    if total_pages <= 1:
        return

    buttons: List[InlineKeyboardButton] = []
    if page > 1:
        buttons.append(
            InlineKeyboardButton(
                text=get_button_text("tasks.list_page_prev", default="⬅️"),
                callback_data=TasksCallback(
                    action="my_page",
                    owner_user_id=owner_user_id,
                    page=page - 1,
                    filter=current_filter,
                    sort_dir=sort_dir,
                    selected_chat_id=selected_chat_id,
                ).pack(),
            )
        )
    page_indicator_template = get_button_text(
        "tasks.list_page_indicator",
        default="{page}/{total_pages}",
    )
    buttons.append(
        InlineKeyboardButton(
            text=page_indicator_template.format(page=page, total_pages=total_pages),
            callback_data=TasksCallback(
                action="noop",
                owner_user_id=owner_user_id,
                page=page,
                filter=current_filter,
                sort_dir=sort_dir,
                selected_chat_id=selected_chat_id,
            ).pack(),
        )
    )
    if page < total_pages:
        buttons.append(
            InlineKeyboardButton(
                text=get_button_text("tasks.list_page_next", default="➡️"),
                callback_data=TasksCallback(
                    action="my_page",
                    owner_user_id=owner_user_id,
                    page=page + 1,
                    filter=current_filter,
                    sort_dir=sort_dir,
                    selected_chat_id=selected_chat_id,
                ).pack(),
            )
        )
    builder.row(*buttons)


def _add_pagination_row_for_others_tasks(
    builder: InlineKeyboardBuilder,
    *,
    page: int,
    total_pages: int,
    initiator_user_id: int,
    assignee_username: str,
    assignee_user_id: Optional[int] = None,
    current_filter: TaskFilter,
    sort_dir: str,
) -> None:
    if total_pages <= 1:
        return

    buttons: List[InlineKeyboardButton] = []
    if page > 1:
        buttons.append(
            InlineKeyboardButton(
                text=get_button_text("tasks.list_page_prev", default="⬅️"),
                callback_data=OthersTasksCallback(
                    action="page",
                    initiator_user_id=initiator_user_id,
                    assignee_username=assignee_username,
                    assignee_user_id=assignee_user_id,
                    page=page - 1,
                    filter=current_filter,
                    sort_dir=sort_dir,
                ).pack(),
            )
        )
    page_indicator_template = get_button_text(
        "tasks.list_page_indicator",
        default="{page}/{total_pages}",
    )
    buttons.append(
        InlineKeyboardButton(
            text=page_indicator_template.format(page=page, total_pages=total_pages),
            callback_data=OthersTasksCallback(
                action="noop",
                initiator_user_id=initiator_user_id,
                assignee_username=assignee_username,
                assignee_user_id=assignee_user_id,
                page=page,
                filter=current_filter,
                sort_dir=sort_dir,
            ).pack(),
        )
    )
    if page < total_pages:
        buttons.append(
            InlineKeyboardButton(
                text=get_button_text("tasks.list_page_next", default="➡️"),
                callback_data=OthersTasksCallback(
                    action="page",
                    initiator_user_id=initiator_user_id,
                    assignee_username=assignee_username,
                    assignee_user_id=assignee_user_id,
                    page=page + 1,
                    filter=current_filter,
                    sort_dir=sort_dir,
                ).pack(),
            )
        )
    builder.row(*buttons)


def get_tasks_keyboard(
    tasks: List[Task],
    *,
    owner_user_id: Optional[int] = None,
    page: int = 1,
    filter: TaskFilter = "current",
    sort_dir: str = "desc",
    selected_chat_id: Optional[int] = None,
    is_private_chat: bool = False,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    current_filter: TaskFilter = filter or "current"  # type: ignore[assignment]
    current_sort_dir = sort_dir or "desc"

    # Верхняя строка с фильтрами — всегда показываем, даже если нет задач
    _add_filters_row_for_tasks(
        builder,
        current_filter=current_filter,
        owner_user_id=owner_user_id,
        sort_dir=current_sort_dir,
        selected_chat_id=selected_chat_id,
    )

    if not tasks:
        # Ряд с сообщением об отсутствии задач - контекстно-зависимое от фильтра
        if current_filter == "done":
            empty_text = get_button_text("tasks.list_empty_done", default="Нет завершённых задач")
        elif current_filter == "overdue":
            empty_text = get_button_text("tasks.list_empty_overdue", default="Нет просроченных задач")
        elif current_filter == "urgent":
            empty_text = get_button_text("tasks.list_empty_urgent", default="Нет срочных задач")
        else:
            empty_text = get_button_text("tasks.list_empty", default="Нет активных задач")
        
        builder.row(
            InlineKeyboardButton(
                text=empty_text,
                callback_data=TasksCallback(
                    action="noop",
                    owner_user_id=owner_user_id,
                    page=page,
                    filter=current_filter,
                    sort_dir=current_sort_dir,
                    selected_chat_id=selected_chat_id,
                ).pack(),
            )
        )
    else:
        # Пагинация по задачам
        page_tasks, total_pages = _paginate_tasks(tasks, page)
        for t in page_tasks:
            text = t.task[:48] + "…" if len(t.task) > 50 else t.task
            icon = ""
            try:
                if getattr(t, "priority", None):
                    pr = (t.priority or "").strip().lower()
                    if pr in ("высокий", "high"):
                        icon = "📕 "
                    elif pr in ("средний", "medium"):
                        icon = "📒 "
                    elif pr in ("низкий", "low"):
                        icon = "📗 "
            except Exception:
                pass
            # Добавляем эмодзи статуса
            status_icon = ""
            try:
                if getattr(t, "status", None):
                    status = t.status
                    if status == "done_waiting":
                        status_icon = "⏳ "
                    elif status == "deadline_waiting":
                        status_icon = "🔄 "
                    elif status == "cancel_waiting":
                        status_icon = "⛔ "
                    elif status == "completion_waiting":
                        status_icon = "✅ "
            except Exception:
                pass
            button = InlineKeyboardButton(
                text=f"{icon}• {status_icon}{text}",
                callback_data=TasksCallback(
                    action="select",
                    task_id=t.task_id,
                    owner_user_id=owner_user_id,
                    page=page,
                    filter=current_filter,
                    sort_dir=current_sort_dir,
                    selected_chat_id=selected_chat_id,
                ).pack(),
            )
            # Каждый ряд — отдельная задача
            builder.row(button)

        # Нижняя строка с пагинацией
        _add_pagination_row_for_tasks(
            builder,
            page=page,
            total_pages=total_pages,
            owner_user_id=owner_user_id,
            current_filter=current_filter,
            sort_dir=current_sort_dir,
            selected_chat_id=selected_chat_id,
        )
    
    # Кнопка "К чатам" для личного чата (только если был выбор чата или режим "все чаты")
    if is_private_chat and (selected_chat_id is not None or selected_chat_id == -1):
        builder.row(
            InlineKeyboardButton(
                text=get_button_text("tasks.back_to_chats", default="◀️ К выбору чата"),
                callback_data=ChatSelectCallback(
                    action="back",
                    list_type="tasks",
                    owner_user_id=owner_user_id or 0,
                ).pack(),
            )
        )
    
    return builder.as_markup()

def get_executor_actions_keyboard(
    task_id: int,
    owner_user_id: int,
    filter: str = "current",
    sort_dir: str = "desc",
    page: int = 1,
    selected_chat_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    """Клавиатура действий исполнителя с задачей."""
    builder = InlineKeyboardBuilder()
    
    # Первый ряд: Сдать, Перенести
    builder.button(
        text=get_button_text("executor_flow.submit", default="✅ Сдать"),
        callback_data=ExecutorFlowCallback(
            action="submit",
            task_id=task_id,
            owner_user_id=owner_user_id,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    builder.button(
        text=get_button_text("executor_flow.reschedule", default="📅 Перенести дедлайн"),
        callback_data=ExecutorFlowCallback(
            action="reschedule",
            task_id=task_id,
            owner_user_id=owner_user_id,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    
    # Второй ряд: Отмена, Назад
    builder.button(
        text=get_button_text("executor_flow.cancel", default="🚫 Отменить"),
        callback_data=ExecutorFlowCallback(
            action="cancel",
            task_id=task_id,
            owner_user_id=owner_user_id,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    builder.button(
        text=get_button_text("executor_flow.back", default="⬅️ Назад"),
        callback_data=TasksCallback(
            action="list",
            owner_user_id=owner_user_id,
            filter=filter,
            sort_dir=sort_dir,
            page=page,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    
    builder.adjust(2, 2)
    return builder.as_markup()


def get_overdue_reminder_keyboard(task_id: int, executor_user_id: int) -> InlineKeyboardMarkup:
    """
    Упрощённая клавиатура для напоминаний о просроченных задачах.
    
    Содержит кнопки:
    - Закрыл (без комментария)
    - Перенести дедлайн
    - Отменить (с комментарием)
    
    Args:
        task_id: ID задачи
        executor_user_id: Telegram user_id исполнителя (чтобы кнопки были "для вас")
        
    Returns:
        Клавиатура с кнопками действий
    """
    builder = InlineKeyboardBuilder()
    
    # Закрыл (submit без комментария)
    builder.button(
        text="✅ Закрыл",
        callback_data=ActionCallback(
            action="send_without_comment",
            value=f"{task_id}|{executor_user_id}|submit",
        ).pack(),
    )
    
    # Перенести дедлайн
    builder.button(
        text="📅 Перенести дедлайн",
        callback_data=ExecutorFlowCallback(
            action="reschedule",
            task_id=task_id,
            owner_user_id=executor_user_id,
            selected_chat_id=None,
        ).pack(),
    )
    
    # Отменить с комментарием
    builder.button(
        text="🚫 Отменить",
        callback_data=ExecutorFlowCallback(
            action="cancel",
            task_id=task_id,
            owner_user_id=executor_user_id,
            selected_chat_id=None,
        ).pack(),
    )
    
    builder.adjust(1)  # По одной кнопке в ряд
    return builder.as_markup()


def get_deadline_hour_reminder_keyboard(task_id: int, executor_user_id: int) -> InlineKeyboardMarkup:
    """
    Клавиатура для напоминания "за 1 час до дедлайна" исполнителю.

    Кнопки:
    - ✅ Закрыть сейчас (submit без комментария)
    - 💬 Написать комментарий (открывает submit-флоу)
    - 📅 Перенести дедлайн
    """
    builder = InlineKeyboardBuilder()

    # Закрыть сейчас = "send_without_comment" для submit
    builder.button(
        text="✅ Закрыть сейчас",
        callback_data=ActionCallback(
            action="send_without_comment",
            value=f"{task_id}|{executor_user_id}|submit",
        ).pack(),
    )

    # Написать комментарий = стандартный submit flow (покажет промпт комментария)
    builder.button(
        text="💬 Написать комментарий",
        callback_data=ExecutorFlowCallback(
            action="submit",
            task_id=task_id,
            owner_user_id=executor_user_id,
            selected_chat_id=None,
        ).pack(),
    )

    # Перенести дедлайн = стандартный reschedule flow
    builder.button(
        text="📅 Перенести дедлайн",
        callback_data=ExecutorFlowCallback(
            action="reschedule",
            task_id=task_id,
            owner_user_id=executor_user_id,
            selected_chat_id=None,
        ).pack(),
    )

    builder.adjust(1)
    return builder.as_markup()


def get_self_task_executor_keyboard(
    task_id: int,
    owner_user_id: int,
    filter: str = "current",
    sort_dir: str = "desc",
    page: int = 1,
    selected_chat_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    """Клавиатура для задачи, поставленной себе (для /tasks).
    
    Упрощённая версия без executor flow.
    Кнопки:
    - ✅ Сдать (сразу done)
    - ⬅️ Назад
    
    Args:
        task_id: ID задачи
        owner_user_id: ID владельца задачи
        filter: текущий фильтр списка
        sort_dir: направление сортировки
        page: текущая страница
        selected_chat_id: ID выбранного чата
    """
    builder = InlineKeyboardBuilder()
    
    # Формируем value с данными задачи
    value = f"{task_id}|{owner_user_id}|{selected_chat_id if selected_chat_id else ''}"
    
    # Первый ряд: Сдать
    builder.button(
        text=get_button_text("self_task.done", default="✅ Сдать"),
        callback_data=ActionCallback(
            action="self_task_done",
            value=value,
        ).pack(),
    )
    
    # Второй ряд: Назад
    builder.button(
        text=get_button_text("self_task.back", default="⬅️ Назад"),
        callback_data=TasksCallback(
            action="list",
            owner_user_id=owner_user_id,
            filter=filter,
            sort_dir=sort_dir,
            page=page,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    
    builder.adjust(1, 1)
    return builder.as_markup()


def get_task_detail_readonly_keyboard(
    owner_user_id: int,
    filter: str = "current",
    sort_dir: str = "desc",
    page: int = 1,
    selected_chat_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    """Read-only клавиатура для просмотра завершённых задач (для исполнителей)."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text=get_button_text("tasks.task_close_back", default="⬅️ Назад"),
        callback_data=TasksCallback(
            action="list", 
            owner_user_id=owner_user_id,
            filter=filter,
            sort_dir=sort_dir,
            page=page,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    builder.adjust(1)
    return builder.as_markup()


def get_task_waiting_keyboard(
    owner_user_id: int,
    filter: str = "current",
    sort_dir: str = "desc",
    page: int = 1,
    selected_chat_id: Optional[int] = None,
    is_manager: bool = False,
) -> InlineKeyboardMarkup:
    """Клавиатура для задач в статусах ожидания (done_waiting, deadline_waiting, cancel_waiting).
    
    Показывает только кнопку "Назад" для возврата к списку.
    
    Args:
        owner_user_id: ID владельца списка
        filter: Текущий фильтр
        sort_dir: Направление сортировки
        page: Текущая страница
        selected_chat_id: ID выбранного чата
        is_manager: True для /mytasks, False для /tasks
    """
    builder = InlineKeyboardBuilder()
    
    action = "my_list" if is_manager else "list"
    
    builder.button(
        text=get_button_text("tasks.task_close_back", default="⬅️ Назад"),
        callback_data=TasksCallback(
            action=action,
            owner_user_id=owner_user_id,
            filter=filter,
            sort_dir=sort_dir,
            page=page,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    builder.adjust(1)
    return builder.as_markup()

# def get_task_confirm_keyboard(task_id: int, owner_user_id: int) -> InlineKeyboardMarkup:
#     builder = InlineKeyboardBuilder()
#     # Прокидываем task_id и ожидаемого владельца (исполнителя) в data, как в clarify-кейсе
#     builder.button(
#         text="✅ Да",
#         callback_data=ConfirmCallback(
#             action="task_close", confirmed=True, data=f"{task_id}|{owner_user_id}"
#         ).pack(),
#     )
#     builder.button(text="⬅️ Назад", callback_data=TasksCallback(action="list", owner_user_id=owner_user_id).pack())
#     builder.adjust(2)
#     return builder.as_markup()


def get_start_cta_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    """Inline-клава для стартового сообщения в приватном чате."""
    builder = InlineKeyboardBuilder()
    # URL-кнопка для добавления в чат (сразу открывает выбор чата)
    url = f"https://t.me/{bot_username}?startgroup=true"
    builder.button(
        text=get_button_text(
            "start.cta_add_to_team_chat",
            default="➕ Добавить в командный чат",
        ),
        url=url,
    )
    # Кнопка помощи
    builder.button(
        text=get_button_text("start.cta_help", default="❓ Помощь"),
        callback_data=ActionCallback(action="help_author").pack(),
    )
    builder.adjust(1)
    return builder.as_markup()


def get_my_tasks_keyboard(
    tasks: List[Task],
    *,
    owner_user_id: Optional[int] = None,
    page: int = 1,
    filter: TaskFilter = "current",
    sort_dir: str = "desc",
    selected_chat_id: Optional[int] = None,
    is_private_chat: bool = False,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    current_filter: TaskFilter = filter or "current"  # type: ignore[assignment]
    current_sort_dir = sort_dir or "desc"

    _add_filters_row_for_my_tasks(
        builder,
        current_filter=current_filter,
        owner_user_id=owner_user_id,
        sort_dir=current_sort_dir,
        selected_chat_id=selected_chat_id,
    )

    if not tasks:
        # Ряд с сообщением об отсутствии задач - контекстно-зависимое от фильтра
        if current_filter == "done":
            empty_text = get_button_text("tasks.list_empty_done", default="Нет завершённых задач")
        elif current_filter == "overdue":
            empty_text = get_button_text("tasks.list_empty_overdue", default="Нет просроченных задач")
        elif current_filter == "urgent":
            empty_text = get_button_text("tasks.list_empty_urgent", default="Нет срочных задач")
        else:
            empty_text = get_button_text("tasks.list_empty", default="Нет активных задач")
        
        builder.row(
            InlineKeyboardButton(
                text=empty_text,
                callback_data=TasksCallback(
                    action="noop",
                    owner_user_id=owner_user_id,
                    page=page,
                    filter=current_filter,
                    sort_dir=current_sort_dir,
                    selected_chat_id=selected_chat_id,
                ).pack(),
            )
        )
    else:
        page_tasks, total_pages = _paginate_tasks(tasks, page)
        for t in page_tasks:
            text = t.task[:48] + "…" if len(t.task or "") > 50 else (t.task or "")
            icon = ""
            try:
                if getattr(t, "priority", None):
                    pr = (t.priority or "").strip().lower()
                    if pr in ("высокий", "high"):
                        icon = "📕 "
                    elif pr in ("средний", "medium"):
                        icon = "📒 "
                    elif pr in ("низкий", "low"):
                        icon = "📗 "
            except Exception:
                pass
            # Добавляем эмодзи статуса
            status_icon = ""
            try:
                if getattr(t, "status", None):
                    status = t.status
                    if status == "done_waiting":
                        status_icon = "⏳ "
                    elif status == "deadline_waiting":
                        status_icon = "🔄 "
                    elif status == "cancel_waiting":
                        status_icon = "⛔ "
                    elif status == "completion_waiting":
                        status_icon = "✅ "
            except Exception:
                pass
            button = InlineKeyboardButton(
                text=f"{icon}• {status_icon}{text}",
                callback_data=TasksCallback(
                    action="my_select",
                    task_id=t.task_id,
                    owner_user_id=owner_user_id,
                    page=page,
                    filter=current_filter,
                    sort_dir=current_sort_dir,
                    selected_chat_id=selected_chat_id,
                ).pack(),
            )
            builder.row(button)

        _add_pagination_row_for_my_tasks(
            builder,
            page=page,
            total_pages=total_pages,
            owner_user_id=owner_user_id,
            current_filter=current_filter,
            sort_dir=current_sort_dir,
            selected_chat_id=selected_chat_id,
        )
    
    # Кнопка "К чатам" для личного чата (только если был выбор чата или режим "все чаты")
    if is_private_chat and (selected_chat_id is not None or selected_chat_id == -1):
        builder.row(
            InlineKeyboardButton(
                text=get_button_text("tasks.back_to_chats", default="◀️ К выбору чата"),
                callback_data=ChatSelectCallback(
                    action="back",
                    list_type="mytasks",
                    owner_user_id=owner_user_id or 0,
                ).pack(),
            )
        )
    
    return builder.as_markup()


def get_my_task_actions_keyboard(
    task_id: int, 
    owner_user_id: int,
    filter: str = "current",
    sort_dir: str = "desc",
    page: int = 1,
    selected_chat_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    # Формируем value с учётом selected_chat_id
    value_base = f"{task_id}|{owner_user_id}|{selected_chat_id if selected_chat_id else ''}"
    
    builder.button(
        text=get_button_text("tasks.my_task_done", default="✅ Сдать"),
        callback_data=ActionCallback(
            action="my_task_done", value=value_base
        ).pack(),
    )
    builder.button(
        text=get_button_text("tasks.my_task_ignored", default="🚫 Отменить"),
        callback_data=ActionCallback(
            action="my_task_ignored", value=value_base
        ).pack(),
    )
    builder.button(
        text=get_button_text("tasks.my_task_change", default="✏️ Изменить"),
        callback_data=ActionCallback(
            action="my_task_changing", value=value_base
        ).pack(),
    )
    builder.button(
        text=get_button_text("tasks.my_task_back", default="⬅️ Назад"),
        callback_data=TasksCallback(
            action="my_list", 
            owner_user_id=owner_user_id,
            filter=filter,
            sort_dir=sort_dir,
            page=page,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    builder.adjust(2, 2)
    return builder.as_markup()


def get_self_task_manager_keyboard(
    task_id: int,
    owner_user_id: int,
    filter: str = "current",
    sort_dir: str = "desc",
    page: int = 1,
    selected_chat_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    """Клавиатура для задачи, поставленной себе (для /mytasks).
    
    Упрощённая версия без executor flow.
    Кнопки:
    - ✅ Сдать (сразу done)
    - 🚫 Отменить (сразу ignored)
    - ✏️ Изменить (сразу changing:{user_id})
    - ⬅️ Назад
    
    Args:
        task_id: ID задачи
        owner_user_id: ID владельца задачи
        filter: текущий фильтр списка
        sort_dir: направление сортировки
        page: текущая страница
        selected_chat_id: ID выбранного чата
    """
    builder = InlineKeyboardBuilder()
    
    # Формируем value с данными задачи
    value = f"{task_id}|{owner_user_id}|{selected_chat_id if selected_chat_id else ''}"
    
    # Первый ряд: Сдать, Отменить
    builder.button(
        text=get_button_text("self_task.done", default="✅ Сдать"),
        callback_data=ActionCallback(
            action="self_my_task_done",
            value=value,
        ).pack(),
    )
    builder.button(
        text=get_button_text("self_task.cancel", default="🚫 Отменить"),
        callback_data=ActionCallback(
            action="self_my_task_ignored",
            value=value,
        ).pack(),
    )
    
    # Второй ряд: Изменить, Назад
    builder.button(
        text=get_button_text("self_task.change", default="✏️ Изменить"),
        callback_data=ActionCallback(
            action="self_my_task_changing",
            value=value,
        ).pack(),
    )
    builder.button(
        text=get_button_text("self_task.back", default="⬅️ Назад"),
        callback_data=TasksCallback(
            action="my_list",
            owner_user_id=owner_user_id,
            filter=filter,
            sort_dir=sort_dir,
            page=page,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    
    builder.adjust(2, 2)
    return builder.as_markup()


def get_my_task_detail_readonly_keyboard(
    owner_user_id: int,
    filter: str = "current",
    sort_dir: str = "desc",
    page: int = 1,
    selected_chat_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    """Read-only клавиатура для просмотра завершённых задач (для менеджеров)."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text=get_button_text("tasks.my_task_back", default="⬅️ Назад"),
        callback_data=TasksCallback(
            action="my_list", 
            owner_user_id=owner_user_id,
            filter=filter,
            sort_dir=sort_dir,
            page=page,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    builder.adjust(1)
    return builder.as_markup()


def get_others_tasks_keyboard(
    tasks: List[Task],
    initiator_user_id: int,
    assignee_username: str,
    assignee_user_id: Optional[int] = None,
    *,
    page: int = 1,
    filter: TaskFilter = "current",
    sort_dir: str = "desc",
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    current_filter: TaskFilter = filter or "current"  # type: ignore[assignment]
    current_sort_dir = sort_dir or "desc"

    _add_filters_row_for_others_tasks(
        builder,
        current_filter=current_filter,
        initiator_user_id=initiator_user_id,
        assignee_username=assignee_username,
        assignee_user_id=assignee_user_id,
        sort_dir=current_sort_dir,
    )

    if not tasks:
        # Ряд с сообщением об отсутствии задач - контекстно-зависимое от фильтра
        if current_filter == "done":
            empty_text = get_button_text("tasks.list_empty_done", default="Нет завершённых задач")
        elif current_filter == "overdue":
            empty_text = get_button_text("tasks.list_empty_overdue", default="Нет просроченных задач")
        elif current_filter == "urgent":
            empty_text = get_button_text("tasks.list_empty_urgent", default="Нет срочных задач")
        else:
            empty_text = get_button_text("tasks.list_empty", default="Нет активных задач")
        
        builder.row(
            InlineKeyboardButton(
                text=empty_text,
                callback_data=OthersTasksCallback(
                    action="noop",
                    initiator_user_id=initiator_user_id,
                    assignee_username=assignee_username,
                    assignee_user_id=assignee_user_id,
                    page=page,
                    filter=current_filter,
                    sort_dir=current_sort_dir,
                ).pack(),
            )
        )
        return builder.as_markup()

    page_tasks, total_pages = _paginate_tasks(tasks, page)
    for t in page_tasks:
        text = t.task[:48] + "…" if len(t.task or "") > 50 else (t.task or "")
        icon = ""
        try:
            if getattr(t, "priority", None):
                pr = (t.priority or "").strip().lower()
                if pr in ("высокий", "high"):
                    icon = "📕 "
                elif pr in ("средний", "medium"):
                    icon = "📒 "
                elif pr in ("низкий", "low"):
                    icon = "📗 "
        except Exception:
            pass
        # Добавляем эмодзи статуса
        status_icon = ""
        try:
            if getattr(t, "status", None):
                status = t.status
                if status == "done_waiting":
                    status_icon = "⏳ "
                elif status == "deadline_waiting":
                    status_icon = "🔄 "
                elif status == "cancel_waiting":
                    status_icon = "⛔ "
                elif status == "completion_waiting":
                    status_icon = "✅ "
        except Exception:
            pass
        button = InlineKeyboardButton(
            text=f"{icon}• {status_icon}{text}",
            callback_data=OthersTasksCallback(
                action="select",
                task_id=t.task_id,
                initiator_user_id=initiator_user_id,
                assignee_username=assignee_username,
                assignee_user_id=assignee_user_id,
                page=page,
                filter=current_filter,
                sort_dir=current_sort_dir,
            ).pack(),
        )
        builder.row(button)

    _add_pagination_row_for_others_tasks(
        builder,
        page=page,
        total_pages=total_pages,
        initiator_user_id=initiator_user_id,
        assignee_username=assignee_username,
        assignee_user_id=assignee_user_id,
        current_filter=current_filter,
        sort_dir=current_sort_dir,
    )
    return builder.as_markup()


def get_others_task_detail_keyboard(
    initiator_user_id: int, 
    assignee_username: str,
    assignee_user_id: Optional[int] = None
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=get_button_text("tasks.others_task_back", default="⬅️ Назад"),
        callback_data=OthersTasksCallback(
            action="list",
            initiator_user_id=initiator_user_id,
            assignee_username=assignee_username,
            assignee_user_id=assignee_user_id,
        ).pack(),
    )
    builder.adjust(1)
    return builder.as_markup()


def get_add_to_chat_keyboard(bot_username: str, with_question: bool = False) -> InlineKeyboardMarkup:
    """Клава под примерами: добавить в чат; на последнем сообщении — ещё и вопрос."""
    builder = InlineKeyboardBuilder()
    # URL-кнопка для добавления в чат
    url = f"https://t.me/{bot_username}?startgroup=true"
    builder.button(
        text=get_button_text(
            "examples.add_to_team_chat",
            default="➕ Добавить в командный чат",
        ),
        url=url,
    )
    if with_question:
        builder.button(
            text=get_button_text(
                "examples.i_have_question",
                default="🤔 У меня есть вопрос",
            ),
            callback_data=ActionCallback(action="help_author").pack(),
        )
        builder.adjust(1, 1)
    else:
        builder.adjust(1)
    return builder.as_markup()


def get_actually_add_to_chat_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    """Кнопка, которая реально инициирует добавление бота в групповой чат через deep‑link.

    Открывает окно выбора чата в Telegram: t.me/<bot>?startgroup=true
    """
    builder = InlineKeyboardBuilder()
    url = f"https://t.me/{bot_username}?startgroup=true"
    builder.button(
        text=get_button_text(
            "start.cta_add_to_team_chat_help",
            default="➕ Добавить в командный чат",
        ),
        url=url,
    )
    builder.button(
        text=get_button_text("start.cta_help", default="❓ Помощь"),
        callback_data=ActionCallback(action="help_author").pack(),
    )

    builder.adjust(1)
    return builder.as_markup()


def get_help_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    """Клава для help-сообщения"""
    builder = InlineKeyboardBuilder()
    # URL-кнопка для добавления в чат
    url = f"https://t.me/{bot_username}?startgroup=true"
    builder.button(
        text=get_button_text(
            "start.cta_add_to_team_chat_help",
            default="➕ Добавить в командный чат",
        ),
        url=url,
    )
    builder.button(
        text=get_button_text("start.cta_examples", default="💡 Примеры"),
        callback_data=ActionCallback(action="examples").pack(),
    )
    builder.adjust(1)
    return builder.as_markup()


def get_broadcast_confirm_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура подтверждения бродкаста: сейчас / запланировать / отмена."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text=get_button_text("admin.broadcast_send_now", default="🚀 Отправить сейчас"),
        callback_data="broadcast_send_now",
    )
    builder.button(
        text=get_button_text("admin.broadcast_schedule", default="📅 Запланировать"),
        callback_data="broadcast_schedule",
    )
    builder.button(
        text=get_button_text("admin.broadcast_cancel", default="❌ Отмена"),
        callback_data="cancel_broadcast",
    )
    builder.adjust(2, 1)
    return builder.as_markup()


def get_admin_keyboard(confirm_broadcast: bool = False) -> InlineKeyboardMarkup:
    """Клава админ-панели.

    - Режим подтверждения рассылки: две кнопки с callback_data, ожидаемыми в admin.py
    - Обычный режим: 10 кнопок-заглушек для будущих метрик
    """
    builder = InlineKeyboardBuilder()

    if confirm_broadcast:
        # Совместимо с @bot/handlers/admin.py (ожидает простые строки)
        # Старый формат - теперь используется get_broadcast_confirm_keyboard()
        builder.button(
            text=get_button_text(
                "admin.broadcast_confirm_yes",
                default="✅ Отправить",
            ),
            callback_data="confirm_broadcast",
        )
        builder.button(
            text=get_button_text(
                "admin.broadcast_confirm_no",
                default="❌ Отмена",
            ),
            callback_data="cancel_broadcast",
        )
        builder.adjust(2)
        return builder.as_markup()

    placeholders = [
        (get_button_text("admin.metrics_placeholder_1", default="📊 Метрика 1"), "admin_stub_1"),
        (get_button_text("admin.metrics_placeholder_2", default="📊 Метрика 2"), "admin_stub_2"),
        (get_button_text("admin.metrics_placeholder_3", default="📊 Метрика 3"), "admin_stub_3"),
        (get_button_text("admin.metrics_placeholder_4", default="📊 Метрика 4"), "admin_stub_4"),
        (get_button_text("admin.metrics_placeholder_5", default="📊 Метрика 5"), "admin_stub_5"),
        # ("📊 Метрика 6", "admin_stub_6"),
        # ("📊 Метрика 7", "admin_stub_7"),
        # ("📊 Метрика 8", "admin_stub_8"),
        # ("📊 Метрика 9", "admin_stub_9"),
        # ("📊 Метрика 10", "admin_stub_10"),
    ]

    for text, action in placeholders:
        builder.button(text=text, callback_data=ActionCallback(action=action).pack())

    builder.adjust(2)
    return builder.as_markup()


def get_chat_select_keyboard(
    chats: List[tuple[int, str]],
    *,
    list_type: str,
    owner_user_id: int,
    page: int = 1,
    assignee_username: Optional[str] = None,
    assignee_user_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    """Клавиатура для выбора чата (используется в личном чате).
    
    Args:
        chats: список (chat_id, group_name)
        list_type: tasks, mytasks, others_tasks
        owner_user_id: кто вызвал команду
        page: текущая страница
        assignee_username: для others_tasks
        assignee_user_id: для others_tasks
    """
    builder = InlineKeyboardBuilder()
    
    if not chats:
        builder.row(
            InlineKeyboardButton(
                text=get_button_text("tasks.chat_select_empty", default="У вас нет групп"),
                callback_data=ChatSelectCallback(
                    action="noop",
                    list_type=list_type,
                    owner_user_id=owner_user_id,
                ).pack(),
            )
        )
        return builder.as_markup()
    
    # Кнопка "🌐 Все чаты" (первой, вне пагинации)
    builder.row(
        InlineKeyboardButton(
            text=get_button_text("tasks.all_chats", default="🌐 Все чаты"),
            callback_data=ChatSelectCallback(
                action="select_all",
                list_type=list_type,
                owner_user_id=owner_user_id,
                assignee_username=assignee_username,
                assignee_user_id=assignee_user_id,
            ).pack(),
        )
    )
    
    # Пагинация
    total = len(chats)
    total_pages = (total + TASKS_PAGE_SIZE - 1) // TASKS_PAGE_SIZE
    if page < 1:
        page = 1
    if page > total_pages:
        page = total_pages
    start = (page - 1) * TASKS_PAGE_SIZE
    end = start + TASKS_PAGE_SIZE
    page_chats = chats[start:end]
    
    # Кнопки чатов
    for chat_id, group_name in page_chats:
        button = InlineKeyboardButton(
            text=f"{group_name}",
            callback_data=ChatSelectCallback(
                action="select",
                list_type=list_type,
                owner_user_id=owner_user_id,
                chat_id=chat_id,
                assignee_username=assignee_username,
                assignee_user_id=assignee_user_id,
            ).pack(),
        )
        builder.row(button)
    
    # Пагинация
    if total_pages > 1:
        buttons: List[InlineKeyboardButton] = []
        if page > 1:
            buttons.append(
                InlineKeyboardButton(
                    text=get_button_text("tasks.list_page_prev", default="⬅️"),
                    callback_data=ChatSelectCallback(
                        action="page",
                        list_type=list_type,
                        owner_user_id=owner_user_id,
                        page=page - 1,
                        assignee_username=assignee_username,
                        assignee_user_id=assignee_user_id,
                    ).pack(),
                )
            )
        page_indicator_template = get_button_text(
            "tasks.list_page_indicator",
            default="{page}/{total_pages}",
        )
        buttons.append(
            InlineKeyboardButton(
                text=page_indicator_template.format(page=page, total_pages=total_pages),
                callback_data=ChatSelectCallback(
                    action="noop",
                    list_type=list_type,
                    owner_user_id=owner_user_id,
                    page=page,
                ).pack(),
            )
        )
        if page < total_pages:
            buttons.append(
                InlineKeyboardButton(
                    text=get_button_text("tasks.list_page_next", default="➡️"),
                    callback_data=ChatSelectCallback(
                        action="page",
                        list_type=list_type,
                        owner_user_id=owner_user_id,
                        page=page + 1,
                        assignee_username=assignee_username,
                        assignee_user_id=assignee_user_id,
                    ).pack(),
                )
            )
        builder.row(*buttons)
    
    return builder.as_markup()


def get_deadline_picker_keyboard(
    task_id: int,
    user_id: int,
    flow_type: str,
    selected_chat_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    """Клавиатура выбора дедлайна.
    
    Args:
        task_id: ID задачи
        user_id: ID пользователя (исполнитель или автор)
        flow_type: тип флоу (reschedule, suggest)
        selected_chat_id: ID выбранного чата (опционально)
    """
    builder = InlineKeyboardBuilder()
    
    # Первый ряд: +1 час, +1 день
    builder.button(
        text=get_button_text("deadline_picker.1h", default="+1 час"),
        callback_data=DeadlinePickerCallback(
            action="1h",
            task_id=task_id,
            user_id=user_id,
            flow_type=flow_type,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    builder.button(
        text=get_button_text("deadline_picker.1d", default="+1 день"),
        callback_data=DeadlinePickerCallback(
            action="1d",
            task_id=task_id,
            user_id=user_id,
            flow_type=flow_type,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    
    # Второй ряд: +3 дня, +1 неделя
    builder.button(
        text=get_button_text("deadline_picker.3d", default="+3 дня"),
        callback_data=DeadlinePickerCallback(
            action="3d",
            task_id=task_id,
            user_id=user_id,
            flow_type=flow_type,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    builder.button(
        text=get_button_text("deadline_picker.1w", default="+1 неделя"),
        callback_data=DeadlinePickerCallback(
            action="1w",
            task_id=task_id,
            user_id=user_id,
            flow_type=flow_type,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    
    # Третий ряд: Ввести своё, Назад
    builder.button(
        text=get_button_text("deadline_picker.custom", default="✏️ Ввести своё"),
        callback_data=DeadlinePickerCallback(
            action="custom",
            task_id=task_id,
            user_id=user_id,
            flow_type=flow_type,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    builder.button(
        text=get_button_text("executor_flow.back", default="⬅️ Назад"),
        callback_data=DeadlinePickerCallback(
            action="back",
            task_id=task_id,
            user_id=user_id,
            flow_type=flow_type,
            selected_chat_id=selected_chat_id,
        ).pack(),
    )
    
    builder.adjust(2, 2, 2)
    return builder.as_markup()


def get_author_submit_response_keyboard(
    task_id: int,
    author_user_id: int,
    executor_user_id: int,
) -> InlineKeyboardMarkup:
    """Клавиатура ответа автора на сдачу задачи."""
    builder = InlineKeyboardBuilder()
    
    builder.button(
        text=get_button_text("author_response.confirm", default="✅ Принять"),
        callback_data=AuthorResponseCallback(
            action="confirm",
            task_id=task_id,
            author_user_id=author_user_id,
            executor_user_id=executor_user_id,
        ).pack(),
    )
    builder.button(
        text=get_button_text("author_response.rework", default="✏️ Доработать"),
        callback_data=AuthorResponseCallback(
            action="rework",
            task_id=task_id,
            author_user_id=author_user_id,
            executor_user_id=executor_user_id,
        ).pack(),
    )
    
    builder.adjust(2)
    return builder.as_markup()


def get_author_reschedule_response_keyboard(
    task_id: int,
    author_user_id: int,
    executor_user_id: int,
) -> InlineKeyboardMarkup:
    """Клавиатура ответа автора на запрос переноса дедлайна."""
    builder = InlineKeyboardBuilder()
    
    builder.button(
        text=get_button_text("author_response.accept", default="✅ Принять"),
        callback_data=AuthorResponseCallback(
            action="accept",
            task_id=task_id,
            author_user_id=author_user_id,
            executor_user_id=executor_user_id,
        ).pack(),
    )
    builder.button(
        text=get_button_text("author_response.reject", default="❌ Отклонить"),
        callback_data=AuthorResponseCallback(
            action="reject",
            task_id=task_id,
            author_user_id=author_user_id,
            executor_user_id=executor_user_id,
        ).pack(),
    )
    builder.button(
        text=get_button_text("author_response.suggest_deadline", default="📅 Предложить дедлайн"),
        callback_data=AuthorResponseCallback(
            action="suggest",
            task_id=task_id,
            author_user_id=author_user_id,
            executor_user_id=executor_user_id,
        ).pack(),
    )
    
    builder.adjust(2, 1)
    return builder.as_markup()


def get_author_cancel_response_keyboard(
    task_id: int,
    author_user_id: int,
    executor_user_id: int,
) -> InlineKeyboardMarkup:
    """Клавиатура ответа автора на запрос отмены задачи."""
    builder = InlineKeyboardBuilder()
    
    builder.button(
        text=get_button_text("author_response.change_deadline", default="📅 Изменить дедлайн"),
        callback_data=AuthorResponseCallback(
            action="change_deadline",
            task_id=task_id,
            author_user_id=author_user_id,
            executor_user_id=executor_user_id,
        ).pack(),
    )
    builder.button(
        text=get_button_text("author_response.change_executor", default="👤 Сменить исполнителя"),
        callback_data=AuthorResponseCallback(
            action="change_executor",
            task_id=task_id,
            author_user_id=author_user_id,
            executor_user_id=executor_user_id,
        ).pack(),
    )
    builder.button(
        text=get_button_text("author_response.cancel_confirm", default="🚫 Отменить задачу"),
        callback_data=AuthorResponseCallback(
            action="cancel_confirm",
            task_id=task_id,
            author_user_id=author_user_id,
            executor_user_id=executor_user_id,
        ).pack(),
    )
    
    builder.adjust(2, 1)
    return builder.as_markup()


def get_executor_select_keyboard(
    task_id: int,
    author_user_id: int,
    executors: List[Tuple[int, str, Optional[str]]],
    executor_user_id: int,
    page: int = 1,
) -> InlineKeyboardMarkup:
    """Клавиатура выбора исполнителя.
    
    Args:
        task_id: ID задачи
        author_user_id: ID автора задачи
        executors: список (user_id, display_name, username)
        executor_user_id: ID текущего исполнителя
        page: текущая страница
    """
    builder = InlineKeyboardBuilder()
    
    if not executors:
        builder.row(
            InlineKeyboardButton(
                text=get_button_text("tasks.chat_select_empty", default="Нет исполнителей"),
                callback_data=ActionCallback(action="noop").pack(),
            )
        )
        return builder.as_markup()
    
    # Пагинация
    total = len(executors)
    total_pages = (total + TASKS_PAGE_SIZE - 1) // TASKS_PAGE_SIZE
    if page < 1:
        page = 1
    if page > total_pages:
        page = total_pages
    start = (page - 1) * TASKS_PAGE_SIZE
    end = start + TASKS_PAGE_SIZE
    page_executors = executors[start:end]
    
    # Кнопки исполнителей
    for user_id, display_name, username in page_executors:
        button = InlineKeyboardButton(
            text=f"👤 {display_name}",
            callback_data=ExecutorSelectCallback(
                action="select",
                task_id=task_id,
                author_user_id=author_user_id,
                new_executor_user_id=user_id,
                new_executor_username=username,
            ).pack(),
        )
        builder.row(button)
    
    # Пагинация
    if total_pages > 1:
        buttons: List[InlineKeyboardButton] = []
        if page > 1:
            buttons.append(
                InlineKeyboardButton(
                    text=get_button_text("tasks.list_page_prev", default="⬅️"),
                    callback_data=ActionCallback(
                        action="executor_select_page",
                        value=f"{task_id}|{author_user_id}|{page - 1}",
                    ).pack(),
                )
            )
        page_indicator_template = get_button_text(
            "tasks.list_page_indicator",
            default="{page}/{total_pages}",
        )
        buttons.append(
            InlineKeyboardButton(
                text=page_indicator_template.format(page=page, total_pages=total_pages),
                callback_data=ActionCallback(action="noop").pack(),
            )
        )
        if page < total_pages:
            buttons.append(
                InlineKeyboardButton(
                    text=get_button_text("tasks.list_page_next", default="➡️"),
                    callback_data=ActionCallback(
                        action="executor_select_page",
                        value=f"{task_id}|{author_user_id}|{page + 1}",
                    ).pack(),
                )
            )
        builder.row(*buttons)
    
    # Кнопка "Назад"
    builder.row(
        InlineKeyboardButton(
            text=get_button_text("executor_flow.back", default="⬅️ Назад"),
            callback_data=AuthorResponseCallback(
                action="back_from_executor_select",
                task_id=task_id,
                author_user_id=author_user_id,
                executor_user_id=executor_user_id,
            ).pack(),
        )
    )
    
    return builder.as_markup()


def get_comment_prompt_keyboard(
    task_id: int,
    user_id: int,
    flow_type: str,
) -> InlineKeyboardMarkup:
    """Клавиатура для возможности отправки без комментария.
    
    Args:
        task_id: ID задачи
        user_id: ID пользователя
        flow_type: тип флоу (submit, rework, reschedule, etc.)
    """
    builder = InlineKeyboardBuilder()
    
    builder.button(
        text=get_button_text("executor_flow.send_without_comment", default="📤 Отправить без комментария"),
        callback_data=ActionCallback(
            action="send_without_comment",
            value=f"{task_id}|{user_id}|{flow_type}",
        ).pack(),
    )
    
    builder.adjust(1)
    return builder.as_markup()


def get_back_to_chats_keyboard(owner_user_id: int) -> InlineKeyboardMarkup:
    """Клавиатура с кнопкой возврата к выбору чатов (для fallback случая).
    
    Args:
        owner_user_id: ID пользователя
    """
    builder = InlineKeyboardBuilder()
    
    builder.button(
        text=get_button_text("tasks.back_to_chats", default="◀️ К выбору чата"),
        callback_data=ChatSelectCallback(
            action="back",
            list_type="tasks",
            owner_user_id=owner_user_id,
        ).pack(),
    )
    
    builder.adjust(1)
    return builder.as_markup()