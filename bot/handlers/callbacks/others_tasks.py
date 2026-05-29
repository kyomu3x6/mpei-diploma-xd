"""Обработчики задач других пользователей (OthersTasksCallback)."""

from aiogram import Router, F
from aiogram.types import CallbackQuery
from sqlalchemy import select

from bot.keyboards.callback_data import OthersTasksCallback
from bot.keyboards.inline import (
    get_others_tasks_keyboard,
    get_others_task_detail_keyboard,
    get_task_waiting_keyboard,
)
from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.utils.helpers import escape_html, format_group_link
from bot.services.infra.locale_loader import get_text
from bot.services.tasks.task_queries import (
    fetch_user_tasks_strict,
    find_user_id_by_username,
    get_user_chat_ids,
)
from database.engine import get_session
from database.models import Task, Group

router = Router(name="others_tasks")


@router.callback_query(OthersTasksCallback.filter(F.action == "select"))
async def handle_other_task_select(callback: CallbackQuery, callback_data: OthersTasksCallback):
    """Просмотр деталей задачи другого пользователя."""
    task_id = callback_data.task_id
    if not task_id:
        await safe_call(callback.answer)
        return
    initiator_user_id = callback_data.initiator_user_id
    if not callback.from_user or callback.from_user.id != initiator_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    chat_id = callback.message.chat.id if callback.message and callback.message.chat else None
    is_private_chat = chat_id is not None and chat_id == initiator_user_id
    
    async with get_session() as session:
        row = await session.execute(
            select(
                Task.task,
                Task.to_,
                Task.assignees,
                Task.from_,
                Task.expiration,
                Task.priority,
                Task.chat_id.label("task_chat_id"),
                Group.tg_group_name.label("group_name"),
                Group.invite_link.label("group_invite_link"),
            )
            .join(Group, Task.chat_id == Group.tg_chat_id, isouter=True)
            .where(Task.task_id == task_id)
        )
        rec = row.mappings().first()
        if not rec:
            await safe_call(callback.answer, get_text("callbacks.task_not_found"), show_alert=True)
            return
        
        # Проверка приватности: в личке показываем только задачи из общих групп
        if is_private_chat:
            task_chat_id = rec.get("task_chat_id")
            if task_chat_id:
                viewer_chats = await get_user_chat_ids(initiator_user_id)
                if task_chat_id not in viewer_chats:
                    await safe_call(callback.answer, get_text("callbacks.task_not_found"), show_alert=True)
                    return
    info_lines = []
    
    # Проверяем статус задачи и добавляем комментарий, если задача в одном из статусов ожидания
    task_status = rec.get("status", "active")
    if task_status == "done_waiting":
        info_lines.append(get_text("tasks.status_done_waiting"))
    elif task_status == "deadline_waiting":
        info_lines.append(get_text("tasks.status_deadline_waiting"))
    elif task_status == "cancel_waiting":
        info_lines.append(get_text("tasks.status_cancel_waiting"))
    
    if rec.get("group_name"):
        formatted_group = format_group_link(
            rec["group_name"], 
            rec.get("group_invite_link"), 
            is_private=is_private_chat
        )
        info_lines.append(
            get_text("tasks.task_details_group").format(group_name=formatted_group)
        )
    if rec.get("task"):
        info_lines.append(
            get_text("tasks.task_details_task").format(task=escape_html(rec["task"]))
        )
    # Отображение адресатов (с fallback на legacy)
    from bot.services.llm.router.helpers import format_assignees_display
    assignees_display = format_assignees_display(rec.get("assignees"))
    if not assignees_display and rec.get("to_"):
        assignees_display = escape_html(rec["to_"])
    if assignees_display:
        info_lines.append(
            get_text("tasks.task_details_to").format(to_=assignees_display)
        )
    if rec.get("from_"):
        info_lines.append(
            get_text("tasks.task_details_from").format(from_=escape_html(rec["from_"]))
        )
    if rec.get("expiration"):
        try:
            info_lines.append(
                get_text("tasks.task_details_deadline").format(
                    date=rec["expiration"].replace(tzinfo=None).strftime("%d.%m")
                )
            )
        except Exception:
            pass
    if rec.get("priority") and rec["priority"] != "средний":
        info_lines.append(
            get_text("tasks.task_details_priority").format(priority=escape_html(rec["priority"]))
        )
    
    base_text = get_text("tasks.task_details_prefix")
    if info_lines:
        base_text = base_text + "\n" + "\n".join(info_lines)
    
    # Проверяем статус задачи для выбора правильной клавиатуры
    is_waiting = task_status in ("done_waiting", "deadline_waiting", "cancel_waiting")
    
    if is_waiting:
        # Для задач в статусах ожидания - только кнопка "Назад"
        # Для чужих задач не храним контекст фильтра, используем defaults
        await safe_call(
            callback.message.edit_text,
            base_text,
            reply_markup=get_task_waiting_keyboard(
                owner_user_id=initiator_user_id,
                filter="current",
                sort_dir="desc",
                page=1,
                selected_chat_id=None,
                is_manager=False,
            ),
            parse_mode="HTML",
        )
    else:
        # Для других статусов - стандартная клавиатура
        await safe_call(
            callback.message.edit_text,
            base_text,
            reply_markup=get_others_task_detail_keyboard(
                initiator_user_id=initiator_user_id,
                assignee_username=callback_data.assignee_username,
                assignee_user_id=callback_data.assignee_user_id,
            ),
            parse_mode="HTML",
        )
    await safe_call(callback.answer)


@router.callback_query(OthersTasksCallback.filter(F.action == "list"))
async def handle_other_task_list_back(callback: CallbackQuery, callback_data: OthersTasksCallback):
    """Возврат к списку задач другого пользователя."""
    initiator_user_id = callback_data.initiator_user_id
    if not callback.from_user or callback.from_user.id != initiator_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    chat_id = callback.message.chat.id if callback.message and callback.message.chat else None
    if chat_id is None:
        await safe_call(callback.answer)
        return
    assignee_username = (callback_data.assignee_username or "").strip().lstrip("@")
    assignee_user_id = callback_data.assignee_user_id
    
    # Проверяем что есть хотя бы один идентификатор
    if not assignee_username and not assignee_user_id:
        await safe_call(callback.answer)
        return
    
    # Fallback: если нет assignee_user_id в callback_data, ищем по username
    if not assignee_user_id and assignee_username:
        assignee_user_id = await find_user_id_by_username(assignee_username, chat_id=chat_id)
    
    # Сохраняем текущие page/filter/sort_dir при возврате к списку
    page = callback_data.page or 1
    current_filter = callback_data.filter or "current"
    current_sort_dir = (callback_data.sort_dir or "desc").lower()

    # Определяем, вызвано ли в личке (для фильтрации приватности)
    is_private_chat = (chat_id == initiator_user_id)
    viewer_user_id = initiator_user_id if is_private_chat else None
    
    tasks = await fetch_user_tasks_strict(
        chat_id=chat_id,
        user_id=initiator_user_id,
        assignee_username=assignee_username,
        task_filter=current_filter,
        sort_dir=current_sort_dir,
        assignee_user_id=assignee_user_id,
        viewer_user_id=viewer_user_id,
    )
    
    # Формируем отображаемое имя (приоритет: username > nickname через user_id)
    if assignee_username:
        display_name = f"@{assignee_username}"
    elif assignee_user_id:
        display_name = f'<a href="tg://user?id={assignee_user_id}">User {assignee_user_id}</a>'
    else:
        display_name = "пользователь"
    
    header = get_text("tasks.list_other_user_header").format(username=display_name)
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_others_tasks_keyboard(
            tasks=tasks,
            initiator_user_id=initiator_user_id,
            assignee_username=assignee_username,
            assignee_user_id=assignee_user_id,
            page=page,
            filter=current_filter,
            sort_dir=current_sort_dir,
        ),
        parse_mode="HTML",
    )
    await safe_call(callback.answer)


@router.callback_query(OthersTasksCallback.filter(F.action == "page"))
async def handle_other_task_page(callback: CallbackQuery, callback_data: OthersTasksCallback):
    """
    Пагинация списка задач другого пользователя.
    Пока выборка задач не зависит от фильтра: filter влияет только на UI.
    """
    initiator_user_id = callback_data.initiator_user_id
    if not callback.from_user or callback.from_user.id != initiator_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    chat_id = callback.message.chat.id if callback.message and callback.message.chat else None
    if chat_id is None:
        await safe_call(callback.answer)
        return
    assignee_username = (callback_data.assignee_username or "").strip().lstrip("@")
    assignee_user_id = callback_data.assignee_user_id
    
    # Проверяем что есть хотя бы один идентификатор
    if not assignee_username and not assignee_user_id:
        await safe_call(callback.answer)
        return
    
    # Fallback: если нет assignee_user_id в callback_data, ищем по username
    if not assignee_user_id and assignee_username:
        assignee_user_id = await find_user_id_by_username(assignee_username, chat_id=chat_id)

    page = callback_data.page or 1
    current_filter = callback_data.filter or "current"
    current_sort_dir = (callback_data.sort_dir or "desc").lower()

    # Определяем, вызвано ли в личке (для фильтрации приватности)
    is_private_chat = (chat_id == initiator_user_id)
    viewer_user_id = initiator_user_id if is_private_chat else None

    tasks = await fetch_user_tasks_strict(
        chat_id=chat_id,
        user_id=initiator_user_id,
        assignee_username=assignee_username,
        task_filter=current_filter,
        sort_dir=current_sort_dir,
        assignee_user_id=assignee_user_id,
        viewer_user_id=viewer_user_id,
    )
    
    # Формируем отображаемое имя (приоритет: username > nickname через user_id)
    if assignee_username:
        display_name = f"@{assignee_username}"
    elif assignee_user_id:
        display_name = f'<a href="tg://user?id={assignee_user_id}">User {assignee_user_id}</a>'
    else:
        display_name = "пользователь"
    
    header = get_text("tasks.list_other_user_header").format(username=display_name)
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_others_tasks_keyboard(
            tasks=tasks,
            initiator_user_id=initiator_user_id,
            assignee_username=assignee_username,
            assignee_user_id=assignee_user_id,
            page=page,
            filter=current_filter,
            sort_dir=current_sort_dir,
        ),
        parse_mode="HTML",
    )
    await safe_call(callback.answer)


@router.callback_query(OthersTasksCallback.filter(F.action == "filter"))
async def handle_other_task_filter(callback: CallbackQuery, callback_data: OthersTasksCallback):
    """
    Смена фильтра в списке задач другого пользователя.
    Пока filter не влияет на выборку из БД, только на внешний вид и будущую пагинацию.
    """
    initiator_user_id = callback_data.initiator_user_id
    if not callback.from_user or callback.from_user.id != initiator_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    chat_id = callback.message.chat.id if callback.message and callback.message.chat else None
    if chat_id is None:
        await safe_call(callback.answer)
        return
    assignee_username = (callback_data.assignee_username or "").strip().lstrip("@")
    assignee_user_id = callback_data.assignee_user_id
    
    # Проверяем что есть хотя бы один идентификатор
    if not assignee_username and not assignee_user_id:
        await safe_call(callback.answer)
        return
    
    # Fallback: если нет assignee_user_id в callback_data, ищем по username
    if not assignee_user_id and assignee_username:
        assignee_user_id = await find_user_id_by_username(assignee_username, chat_id=chat_id)

    current_filter = callback_data.filter or "current"
    page = 1
    current_sort_dir = (callback_data.sort_dir or "desc").lower()

    # Определяем, вызвано ли в личке (для фильтрации приватности)
    is_private_chat = (chat_id == initiator_user_id)
    viewer_user_id = initiator_user_id if is_private_chat else None

    tasks = await fetch_user_tasks_strict(
        chat_id=chat_id,
        user_id=initiator_user_id,
        assignee_username=assignee_username,
        task_filter=current_filter,
        sort_dir=current_sort_dir,
        assignee_user_id=assignee_user_id,
        viewer_user_id=viewer_user_id,
    )
    
    # Формируем отображаемое имя (приоритет: username > nickname через user_id)
    if assignee_username:
        display_name = f"@{assignee_username}"
    elif assignee_user_id:
        display_name = f'<a href="tg://user?id={assignee_user_id}">User {assignee_user_id}</a>'
    else:
        display_name = "пользователь"
    
    header = get_text("tasks.list_other_user_header").format(username=display_name)
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_others_tasks_keyboard(
            tasks=tasks,
            initiator_user_id=initiator_user_id,
            assignee_username=assignee_username,
            assignee_user_id=assignee_user_id,
            page=page,
            filter=current_filter,
            sort_dir=current_sort_dir,
        ),
        parse_mode="HTML",
    )
    await safe_call(callback.answer)


@router.callback_query(OthersTasksCallback.filter(F.action == "noop"))
async def handle_others_tasks_noop(callback: CallbackQuery, callback_data: OthersTasksCallback):
    """
    Техническая "неактивная" кнопка (например, номер страницы) для чужих задач.
    """
    await safe_call(callback.answer)

