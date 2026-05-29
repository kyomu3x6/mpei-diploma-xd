"""Обработчики задач (TasksCallback)."""

from aiogram import Router, F
from aiogram.types import CallbackQuery
from sqlalchemy import select

from bot.keyboards.callback_data import TasksCallback
from bot.keyboards.inline import (
    get_tasks_keyboard,
    get_executor_actions_keyboard,
    get_task_detail_readonly_keyboard,
    get_task_waiting_keyboard,
    get_my_tasks_keyboard,
    get_my_task_actions_keyboard,
    get_my_task_detail_readonly_keyboard,
    get_self_task_executor_keyboard,
    get_self_task_manager_keyboard,
)
from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.utils.helpers import escape_html, format_group_link
from bot.services.infra.locale_loader import get_text
from bot.services.tasks.task_queries import (
    fetch_user_tasks_strict,
    fetch_manager_tasks_strict,
    get_task_list_header,
)
from database.engine import get_session
from database.models import Task, Group

from .helpers import _enrich_tasks_with_group, get_chat_name, is_self_assigned_task

router = Router(name="tasks")


@router.callback_query(TasksCallback.filter(F.action == "select"))
async def handle_task_select(callback: CallbackQuery, callback_data: TasksCallback):
    """Просмотр задачи исполнителем."""
    task_id = callback_data.task_id
    if not task_id:
        await safe_call(callback.answer)
        return
    # Загружаем задачу и проверяем, что текущий пользователь является исполнителем
    username = (callback.from_user.username or "").strip() if callback.from_user else ""
    owner_user_id = callback.from_user.id if callback.from_user else None
    # Достаточно иметь owner_user_id; username опционален
    if not owner_user_id:
        await safe_call(
            callback.answer,
            get_text("callbacks.no_user"),
            show_alert=True,
        )
        return
    chat_id = callback.message.chat.id if callback.message and callback.message.chat else None
    is_private_chat = chat_id is not None and chat_id == owner_user_id
    
    async with get_session() as session:
        row = await session.execute(
            select(Task)
            .join(Group, Task.chat_id == Group.tg_chat_id, isouter=True)
            .where(Task.task_id == task_id)
        )
        task_obj = row.scalars().first()
        if not task_obj:
            await safe_call(callback.answer, get_text("callbacks.task_not_found"), show_alert=True)
            return
        
        # Загружаем дополнительные данные для отображения
        row = await session.execute(
            select(
                Task.task,
                Task.to_,
                Task.to_user_id,
                Task.assignees,
                Task.from_,
                Task.expiration,
                Task.priority,
                Task.status,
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
        
        # Проверка является ли пользователь адресатом (assignees + legacy fallback)
        from bot.services.llm.router.helpers import is_user_assignee
        
        is_assignee = is_user_assignee(
            assignees=rec.get("assignees"),
            user_id=owner_user_id,
            username=username,
            legacy_to=rec.get("to_"),
            legacy_to_user_id=rec.get("to_user_id"),
        )

        if not is_assignee:
            await safe_call(
                callback.answer,
                get_text("callbacks.not_task_assignee"),
                show_alert=True,
            )
            return
        
        # Проверяем, является ли задача поставленной самому себе
        is_self_task = is_self_assigned_task(task_obj)

    # Сформировать краткую информацию без None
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
    if rec.get("from_"):
        info_lines.append(
            get_text("tasks.task_details_from").format(from_=escape_html(rec["from_"]))
        )
    if rec.get("expiration"):
        info_lines.append(
            get_text("tasks.task_details_deadline").format(
                date=rec["expiration"].replace(tzinfo=None).strftime("%d.%m")
            )
        )
    if rec.get("priority") and rec["priority"] != "средний":
        info_lines.append(
            get_text("tasks.task_details_priority").format(priority=escape_html(rec["priority"]))
        )
    
    # Сохраняем контекст фильтра и сортировки для возврата к списку
    current_filter = callback_data.filter or "current"
    current_sort_dir = callback_data.sort_dir or "desc"
    current_page = callback_data.page or 1
    selected_chat_id = callback_data.selected_chat_id
    
    # Проверяем статус задачи для выбора правильной клавиатуры
    is_completed = task_status == "done"
    is_waiting = task_status in ("done_waiting", "deadline_waiting", "cancel_waiting")
    
    if is_completed:
        # Для завершённых задач - только просмотр
        base_text = get_text("tasks.task_view_completed_title")
        if info_lines:
            base_text = base_text + "\n" + "\n".join(info_lines)
        
        await safe_call(
            callback.message.edit_text,
            base_text,
            reply_markup=get_task_detail_readonly_keyboard(
                owner_user_id,
                filter=current_filter,
                sort_dir=current_sort_dir,
                page=current_page,
                selected_chat_id=selected_chat_id,
            ),
            parse_mode="HTML",
        )
    elif is_waiting:
        # Для задач в статусах ожидания - только кнопка "Назад"
        base_text = get_text("tasks.task_details_prefix")
        if info_lines:
            base_text = base_text + "\n" + "\n".join(info_lines)
        
        await safe_call(
            callback.message.edit_text,
            base_text,
            reply_markup=get_task_waiting_keyboard(
                owner_user_id,
                filter=current_filter,
                sort_dir=current_sort_dir,
                page=current_page,
                selected_chat_id=selected_chat_id,
                is_manager=False,
            ),
            parse_mode="HTML",
        )
    else:
        # Для активных задач - действия по завершению
        # Выбираем заголовок и клавиатуру в зависимости от того, задача себе или нет
        if is_self_task:
            base_text = get_text("tasks.self_task_title")
            keyboard = get_self_task_executor_keyboard(
                task_id,
                owner_user_id,
                filter=current_filter,
                sort_dir=current_sort_dir,
                page=current_page,
                selected_chat_id=selected_chat_id,
            )
        else:
            base_text = get_text("tasks.task_confirm_close_title")
            keyboard = get_executor_actions_keyboard(
                task_id, 
                owner_user_id,
                filter=current_filter,
                sort_dir=current_sort_dir,
                page=current_page,
                selected_chat_id=selected_chat_id,
            )
        
        if info_lines:
            base_text = base_text + "\n" + "\n".join(info_lines)

        await safe_call(
            callback.message.edit_text,
            base_text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
    
    await safe_call(callback.answer)


@router.callback_query(TasksCallback.filter(F.action == "list"))
async def handle_task_list_back(callback: CallbackQuery, callback_data: TasksCallback):
    """Возврат к списку задач исполнителя."""
    chat_id = callback.message.chat.id
    username = (callback.from_user.username or "").strip() if callback.from_user else ""
    # Если пришёл ожидаемый владелец — ограничиваем нажатие кнопки "Назад"
    try:
        expected_owner = callback_data.owner_user_id
    except Exception:
        expected_owner = None
    if expected_owner is not None:
        if not callback.from_user or expected_owner != callback.from_user.id:
            await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
            return
    
    # Fallback: используем user_id, если username пустой или невалидный
    assignee_user_id = callback.from_user.id if callback.from_user else None
    username_valid = username and (username.startswith("@") or username)
    
    if not username_valid and not assignee_user_id:
        await safe_call(
            callback.message.edit_text,
            get_text("callbacks.no_username_cannot_show_tasks"),
        )
        await safe_call(callback.answer)
        return

    page = callback_data.page or 1
    current_filter = callback_data.filter or "current"
    current_sort_dir = (callback_data.sort_dir or "desc").lower()
    selected_chat_id = callback_data.selected_chat_id
    is_private_chat = (chat_id == expected_owner)
    
    # Режим "все чаты" (selected_chat_id=-1)
    if is_private_chat and selected_chat_id == -1:
        from bot.services.tasks.task_queries import fetch_all_user_tasks_strict
        tasks = await fetch_all_user_tasks_strict(
            user_id=expected_owner,
            assignee_username=username,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
        )
        header = get_text("tasks.list_assignee_header_all_chats")
    else:
        # Если в личном чате - используем selected_chat_id для фильтрации
        effective_chat_id = selected_chat_id if (is_private_chat and selected_chat_id) else chat_id

        tasks = await fetch_user_tasks_strict(
            chat_id=effective_chat_id,
            user_id=expected_owner,
            assignee_username=username,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
            assignee_user_id=assignee_user_id,
        )
        # Получаем header с учётом типа чата (личный/групповой)
        header = await get_task_list_header(expected_owner, effective_chat_id, "assignee")
        # Добавляем название чата если выбран конкретный чат в личке
        if is_private_chat and selected_chat_id:
            chat_name = await get_chat_name(selected_chat_id)
            if chat_name:
                header = f"{header}\n📍 {chat_name}"
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=expected_owner,
            page=page,
            filter=current_filter,
            sort_dir=current_sort_dir,
            selected_chat_id=selected_chat_id,
            is_private_chat=is_private_chat,
        ),
        parse_mode="HTML",
    )
    await safe_call(callback.answer)


@router.callback_query(TasksCallback.filter(F.action == "page"))
async def handle_task_page(callback: CallbackQuery, callback_data: TasksCallback):
    """
    Пагинация задач текущего пользователя (исполнитель, /tasks).
    """
    chat_id = callback.message.chat.id
    username = (callback.from_user.username or "").strip() if callback.from_user else ""
    expected_owner = callback_data.owner_user_id
    if expected_owner is not None:
        if not callback.from_user or expected_owner != callback.from_user.id:
            await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
            return
    
    # Fallback: используем user_id, если username пустой или невалидный
    assignee_user_id = callback.from_user.id if callback.from_user else None
    username_valid = username and (username.startswith("@") or username)
    
    if not username_valid and not assignee_user_id:
        await safe_call(
            callback.message.edit_text,
            get_text("callbacks.no_username_cannot_show_tasks"),
        )
        await safe_call(callback.answer)
        return

    page = callback_data.page or 1
    current_filter = callback_data.filter or "current"
    current_sort_dir = (callback_data.sort_dir or "desc").lower()
    selected_chat_id = callback_data.selected_chat_id
    is_private_chat = (chat_id == expected_owner)
    
    # Режим "все чаты" (selected_chat_id=-1)
    if is_private_chat and selected_chat_id == -1:
        from bot.services.tasks.task_queries import fetch_all_user_tasks_strict
        tasks = await fetch_all_user_tasks_strict(
            user_id=expected_owner,
            assignee_username=username,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
        )
        header = get_text("tasks.list_assignee_header_all_chats")
    else:
        # Если в личном чате - используем selected_chat_id для фильтрации
        effective_chat_id = selected_chat_id if (is_private_chat and selected_chat_id) else chat_id

        tasks = await fetch_user_tasks_strict(
            chat_id=effective_chat_id,
            user_id=expected_owner,
            assignee_username=username,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
            assignee_user_id=assignee_user_id,
        )
        # Получаем header с учётом типа чата (личный/групповой)
        header = await get_task_list_header(expected_owner, effective_chat_id, "assignee")
        # Добавляем название чата если выбран конкретный чат в личке
        if is_private_chat and selected_chat_id:
            chat_name = await get_chat_name(selected_chat_id)
            if chat_name:
                header = f"{header}\n📍 {chat_name}"
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=expected_owner,
            page=page,
            filter=current_filter,
            sort_dir=current_sort_dir,
            selected_chat_id=selected_chat_id,
            is_private_chat=is_private_chat,
        ),
        parse_mode="HTML",
    )
    await safe_call(callback.answer)


@router.callback_query(TasksCallback.filter(F.action == "filter"))
async def handle_task_filter(callback: CallbackQuery, callback_data: TasksCallback):
    """
    Смена фильтра в списке задач текущего пользователя (исполнитель, /tasks).
    Пока filter не влияет на выборку из БД, только на внешний вид и будущую пагинацию.
    """
    chat_id = callback.message.chat.id
    username = (callback.from_user.username or "").strip() if callback.from_user else ""
    expected_owner = callback_data.owner_user_id
    if expected_owner is not None:
        if not callback.from_user or expected_owner != callback.from_user.id:
            await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
            return
    
    # Fallback: используем user_id, если username пустой или невалидный
    assignee_user_id = callback.from_user.id if callback.from_user else None
    username_valid = username and (username.startswith("@") or username)
    
    if not username_valid and not assignee_user_id:
        await safe_call(
            callback.message.edit_text,
            get_text("callbacks.no_username_cannot_show_tasks"),
        )
        await safe_call(callback.answer)
        return

    current_filter = callback_data.filter or "current"
    page = 1
    current_sort_dir = (callback_data.sort_dir or "desc").lower()
    selected_chat_id = callback_data.selected_chat_id
    is_private_chat = (chat_id == expected_owner)
    
    # Режим "все чаты" (selected_chat_id=-1)
    if is_private_chat and selected_chat_id == -1:
        from bot.services.tasks.task_queries import fetch_all_user_tasks_strict
        tasks = await fetch_all_user_tasks_strict(
            user_id=expected_owner,
            assignee_username=username,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
        )
        header = get_text("tasks.list_assignee_header_all_chats")
    else:
        # Если в личном чате - используем selected_chat_id для фильтрации
        effective_chat_id = selected_chat_id if (is_private_chat and selected_chat_id) else chat_id

        tasks = await fetch_user_tasks_strict(
            chat_id=effective_chat_id,
            user_id=expected_owner,
            assignee_username=username,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
            assignee_user_id=assignee_user_id,
        )
        # Получаем header с учётом типа чата (личный/групповой)
        header = await get_task_list_header(expected_owner, effective_chat_id, "assignee")
        # Добавляем название чата если выбран конкретный чат в личке
        if is_private_chat and selected_chat_id:
            chat_name = await get_chat_name(selected_chat_id)
            if chat_name:
                header = f"{header}\n📍 {chat_name}"
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=expected_owner,
            page=page,
            filter=current_filter,
            sort_dir=current_sort_dir,
            selected_chat_id=selected_chat_id,
            is_private_chat=is_private_chat,
        ),
        parse_mode="HTML",
    )
    await safe_call(callback.answer)


@router.callback_query(TasksCallback.filter(F.action == "my_select"))
async def handle_my_task_select(callback: CallbackQuery, callback_data: TasksCallback):
    """Просмотр задачи менеджером (поставленной им)."""
    task_id = callback_data.task_id
    if not task_id:
        await safe_call(callback.answer)
        return
    owner_user_id = callback.from_user.id if callback.from_user else None
    if not owner_user_id:
        await safe_call(callback.answer, get_text("callbacks.no_user"), show_alert=True)
        return
    
    chat_id = callback.message.chat.id if callback.message and callback.message.chat else None
    is_private_chat = chat_id is not None and chat_id == owner_user_id
    
    async with get_session() as session:
        # Загружаем объект задачи для проверки is_self_assigned_task
        row_obj = await session.execute(
            select(Task)
            .where(Task.task_id == task_id)
        )
        task_obj = row_obj.scalars().first()
        if not task_obj:
            await safe_call(callback.answer, get_text("callbacks.task_not_found"), show_alert=True)
            return
        if task_obj.user != owner_user_id:
            await safe_call(callback.answer, get_text("callbacks.not_task_owner"), show_alert=True)
            return
        
        # Проверяем, является ли задача поставленной самому себе
        is_self_task = is_self_assigned_task(task_obj)
        
        # Загружаем дополнительные данные для отображения
        row = await session.execute(
            select(
                Task.task,
                Task.user,
                Task.to_,
                Task.assignees,
                Task.from_,
                Task.expiration,
                Task.priority,
                Task.status,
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
    
    # Сохраняем контекст фильтра и сортировки для возврата к списку
    current_filter = callback_data.filter or "current"
    current_sort_dir = callback_data.sort_dir or "desc"
    current_page = callback_data.page or 1
    selected_chat_id = callback_data.selected_chat_id
    
    # Проверяем статус задачи для выбора правильной клавиатуры
    is_completed = task_status == "done"
    is_waiting = task_status in ("done_waiting", "deadline_waiting", "cancel_waiting")
    
    if is_completed:
        # Для завершённых задач - только просмотр
        base_text = get_text("tasks.task_view_completed_title")
        if info_lines:
            base_text = base_text + "\n" + "\n".join(info_lines)
        
        await safe_call(
            callback.message.edit_text,
            base_text,
            reply_markup=get_my_task_detail_readonly_keyboard(
                owner_user_id,
                filter=current_filter,
                sort_dir=current_sort_dir,
                page=current_page,
                selected_chat_id=selected_chat_id,
            ),
            parse_mode="HTML",
        )
    elif is_waiting:
        # Для задач в статусах ожидания - только кнопка "Назад"
        base_text = get_text("tasks.task_details_prefix")
        if info_lines:
            base_text = base_text + "\n" + "\n".join(info_lines)
        
        await safe_call(
            callback.message.edit_text,
            base_text,
            reply_markup=get_task_waiting_keyboard(
                owner_user_id,
                filter=current_filter,
                sort_dir=current_sort_dir,
                page=current_page,
                selected_chat_id=selected_chat_id,
                is_manager=True,
            ),
            parse_mode="HTML",
        )
    else:
        # Для активных задач - действия управления
        # Выбираем клавиатуру в зависимости от того, задача себе или нет
        if is_self_task:
            base_text = get_text("tasks.self_task_title")
            keyboard = get_self_task_manager_keyboard(
                task_id,
                owner_user_id,
                filter=current_filter,
                sort_dir=current_sort_dir,
                page=current_page,
                selected_chat_id=selected_chat_id,
            )
        else:
            base_text = get_text("tasks.task_details_prefix")
            keyboard = get_my_task_actions_keyboard(
                task_id, 
                owner_user_id,
                filter=current_filter,
                sort_dir=current_sort_dir,
                page=current_page,
                selected_chat_id=selected_chat_id,
            )
        
        if info_lines:
            base_text = base_text + "\n" + "\n".join(info_lines)

        await safe_call(
            callback.message.edit_text,
            base_text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
    
    await safe_call(callback.answer)


@router.callback_query(TasksCallback.filter(F.action == "my_list"))
async def handle_my_task_list_back(callback: CallbackQuery, callback_data: TasksCallback):
    """Возврат к списку задач менеджера."""
    expected_owner = getattr(callback_data, "owner_user_id", None)
    if expected_owner is not None:
        if not callback.from_user or expected_owner != callback.from_user.id:
            await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
            return
    user_id = callback.from_user.id if callback.from_user else None
    chat_id = callback.message.chat.id if callback.message.chat else None
    if not user_id:
        await safe_call(callback.answer)
        return

    page = callback_data.page or 1
    current_filter = callback_data.filter or "current"
    current_sort_dir = (callback_data.sort_dir or "desc").lower()
    selected_chat_id = callback_data.selected_chat_id
    is_private_chat = (chat_id == user_id)
    
    # Режим "все чаты" (selected_chat_id=-1)
    if is_private_chat and selected_chat_id == -1:
        from bot.services.tasks.task_queries import fetch_all_manager_tasks_strict
        tasks = await fetch_all_manager_tasks_strict(
            user_id=user_id,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
        )
        header = get_text("tasks.list_manager_header_all_chats")
    else:
        # Если в личном чате - используем selected_chat_id для фильтрации
        effective_chat_id = selected_chat_id if (is_private_chat and selected_chat_id) else chat_id

        tasks = await fetch_manager_tasks_strict(
            chat_id=effective_chat_id,
            user_id=user_id,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
        )
        # Получаем header с учётом типа чата (личный/групповой)
        header = await get_task_list_header(user_id, effective_chat_id, "manager")
        # Добавляем название чата если выбран конкретный чат в личке
        if is_private_chat and selected_chat_id:
            chat_name = await get_chat_name(selected_chat_id)
            if chat_name:
                header = f"{header}\n📍 {chat_name}"
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_my_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=user_id,
            page=page,
            filter=current_filter,
            sort_dir=current_sort_dir,
            selected_chat_id=selected_chat_id,
            is_private_chat=is_private_chat,
        ),
        parse_mode="HTML",
    )
    await safe_call(callback.answer)


@router.callback_query(TasksCallback.filter(F.action == "my_page"))
async def handle_my_task_page(callback: CallbackQuery, callback_data: TasksCallback):
    """
    Пагинация задач, поставленных текущим пользователем (/mytasks).
    """
    expected_owner = getattr(callback_data, "owner_user_id", None)
    if expected_owner is not None:
        if not callback.from_user or expected_owner != callback.from_user.id:
            await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
            return
    user_id = callback.from_user.id if callback.from_user else None
    chat_id = callback.message.chat.id if callback.message.chat else None
    if not user_id:
        await safe_call(callback.answer)
        return

    page = callback_data.page or 1
    current_filter = callback_data.filter or "current"
    current_sort_dir = (callback_data.sort_dir or "desc").lower()
    selected_chat_id = callback_data.selected_chat_id
    is_private_chat = (chat_id == user_id)
    
    # Режим "все чаты" (selected_chat_id=-1)
    if is_private_chat and selected_chat_id == -1:
        from bot.services.tasks.task_queries import fetch_all_manager_tasks_strict
        tasks = await fetch_all_manager_tasks_strict(
            user_id=user_id,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
        )
        header = get_text("tasks.list_manager_header_all_chats")
    else:
        # Если в личном чате - используем selected_chat_id для фильтрации
        effective_chat_id = selected_chat_id if (is_private_chat and selected_chat_id) else chat_id

        tasks = await fetch_manager_tasks_strict(
            chat_id=effective_chat_id,
            user_id=user_id,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
        )
        # Получаем header с учётом типа чата (личный/групповой)
        header = await get_task_list_header(user_id, effective_chat_id, "manager")
        # Добавляем название чата если выбран конкретный чат в личке
        if is_private_chat and selected_chat_id:
            chat_name = await get_chat_name(selected_chat_id)
            if chat_name:
                header = f"{header}\n📍 {chat_name}"
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_my_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=user_id,
            page=page,
            filter=current_filter,
            sort_dir=current_sort_dir,
            selected_chat_id=selected_chat_id,
            is_private_chat=is_private_chat,
        ),
        parse_mode="HTML",
    )
    await safe_call(callback.answer)


@router.callback_query(TasksCallback.filter(F.action == "my_filter"))
async def handle_my_task_filter(callback: CallbackQuery, callback_data: TasksCallback):
    """
    Смена фильтра в списке задач, поставленных текущим пользователем (/mytasks).
    Пока filter не влияет на выборку из БД, только на внешний вид и будущую пагинацию.
    """
    expected_owner = getattr(callback_data, "owner_user_id", None)
    if expected_owner is not None:
        if not callback.from_user or expected_owner != callback.from_user.id:
            await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
            return
    user_id = callback.from_user.id if callback.from_user else None
    chat_id = callback.message.chat.id if callback.message.chat else None
    if not user_id:
        await safe_call(callback.answer)
        return

    current_filter = callback_data.filter or "current"
    page = 1
    current_sort_dir = (callback_data.sort_dir or "desc").lower()
    selected_chat_id = callback_data.selected_chat_id
    is_private_chat = (chat_id == user_id)
    
    # Режим "все чаты" (selected_chat_id=-1)
    if is_private_chat and selected_chat_id == -1:
        from bot.services.tasks.task_queries import fetch_all_manager_tasks_strict
        tasks = await fetch_all_manager_tasks_strict(
            user_id=user_id,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
        )
        header = get_text("tasks.list_manager_header_all_chats")
    else:
        # Если в личном чате - используем selected_chat_id для фильтрации
        effective_chat_id = selected_chat_id if (is_private_chat and selected_chat_id) else chat_id

        tasks = await fetch_manager_tasks_strict(
            chat_id=effective_chat_id,
            user_id=user_id,
            task_filter=current_filter,
            sort_dir=current_sort_dir,
        )
        # Получаем header с учётом типа чата (личный/групповой)
        header = await get_task_list_header(user_id, effective_chat_id, "manager")
        # Добавляем название чата если выбран конкретный чат в личке
        if is_private_chat and selected_chat_id:
            chat_name = await get_chat_name(selected_chat_id)
            if chat_name:
                header = f"{header}\n📍 {chat_name}"
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_my_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=user_id,
            page=page,
            filter=current_filter,
            sort_dir=current_sort_dir,
            selected_chat_id=selected_chat_id,
            is_private_chat=is_private_chat,
        ),
        parse_mode="HTML",
    )
    await safe_call(callback.answer)


@router.callback_query(TasksCallback.filter(F.action == "noop"))
async def handle_tasks_noop(callback: CallbackQuery, callback_data: TasksCallback):
    """
    Техническая "неактивная" кнопка (например, номер страницы).
    Ничего не делает и не показывает сообщений.
    """
    await safe_call(callback.answer)

