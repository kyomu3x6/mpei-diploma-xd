"""Обработчики выбора чата для списков задач в личном чате."""

from aiogram import Router, F
from aiogram.types import CallbackQuery

from bot.keyboards.callback_data import ChatSelectCallback
from bot.keyboards.inline import (
    get_chat_select_keyboard,
    get_tasks_keyboard,
    get_my_tasks_keyboard,
)
from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.services.infra.locale_loader import get_text
from bot.services.tasks.task_queries import (
    get_user_groups_with_names,
    fetch_user_tasks_strict,
    fetch_manager_tasks_strict,
)
from bot.handlers.callbacks.helpers import _enrich_tasks_with_group, get_chat_name

router = Router(name="chat_select")


@router.callback_query(ChatSelectCallback.filter(F.action == "page"))
async def handle_chat_select_page(callback: CallbackQuery, callback_data: ChatSelectCallback):
    """Пагинация списка чатов."""
    owner_user_id = callback_data.owner_user_id
    if not callback.from_user or callback.from_user.id != owner_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    chats = await get_user_groups_with_names(owner_user_id)
    page = callback_data.page or 1
    list_type = callback_data.list_type
    
    header = get_text("tasks.chat_select_header")
    
    await safe_call(
        callback.message.edit_text,
        header,
        reply_markup=get_chat_select_keyboard(
            chats=chats,
            list_type=list_type,
            owner_user_id=owner_user_id,
            page=page,
            assignee_username=callback_data.assignee_username,
            assignee_user_id=callback_data.assignee_user_id,
        ),
    )
    await safe_call(callback.answer)


@router.callback_query(ChatSelectCallback.filter(F.action == "select"))
async def handle_chat_select(callback: CallbackQuery, callback_data: ChatSelectCallback):
    """Выбор чата → показ задач."""
    owner_user_id = callback_data.owner_user_id
    if not callback.from_user or callback.from_user.id != owner_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    selected_chat_id = callback_data.chat_id
    if not selected_chat_id:
        await safe_call(callback.answer)
        return
    
    list_type = callback_data.list_type
    
    # Получаем название чата для отображения
    chat_name = await get_chat_name(selected_chat_id)
    chat_name_line = f"\n📍 {chat_name}" if chat_name else ""
    
    # Получаем задачи для выбранного чата
    if list_type == "tasks":
        username = (callback.from_user.username or "").strip() if callback.from_user else ""
        tasks = await fetch_user_tasks_strict(
            chat_id=selected_chat_id,
            user_id=owner_user_id,
            assignee_username=username,
            task_filter="current",
            sort_dir="desc",
            assignee_user_id=owner_user_id,
        )
        
        header = get_text("tasks.list_assignee_header_chat")
        filters_legend = get_text("tasks.list_filters_legend")
        
        await safe_call(
            callback.message.edit_text,
            f"{header}{chat_name_line}\n\n{filters_legend}",
            reply_markup=get_tasks_keyboard(
                _enrich_tasks_with_group(tasks),
                owner_user_id=owner_user_id,
                page=1,
                filter="current",
                selected_chat_id=selected_chat_id,
                is_private_chat=True,
            ),
            parse_mode="HTML",
        )
    
    elif list_type == "mytasks":
        tasks = await fetch_manager_tasks_strict(
            chat_id=selected_chat_id,
            user_id=owner_user_id,
            task_filter="current",
            sort_dir="desc",
        )
        
        header = get_text("tasks.list_manager_header_chat")
        filters_legend = get_text("tasks.list_filters_legend")
        
        await safe_call(
            callback.message.edit_text,
            f"{header}{chat_name_line}\n\n{filters_legend}",
            reply_markup=get_my_tasks_keyboard(
                _enrich_tasks_with_group(tasks),
                owner_user_id=owner_user_id,
                page=1,
                filter="current",
                selected_chat_id=selected_chat_id,
                is_private_chat=True,
            ),
            parse_mode="HTML",
        )
    
    await safe_call(callback.answer)


@router.callback_query(ChatSelectCallback.filter(F.action == "select_all"))
async def handle_chat_select_all(callback: CallbackQuery, callback_data: ChatSelectCallback):
    """Выбор "Все чаты" → показ задач из всех чатов."""
    owner_user_id = callback_data.owner_user_id
    if not callback.from_user or callback.from_user.id != owner_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    list_type = callback_data.list_type
    
    # Импортируем функции для получения всех задач
    from bot.services.tasks.task_queries import (
        fetch_all_user_tasks_strict,
        fetch_all_manager_tasks_strict,
    )
    
    # Получаем задачи из всех чатов
    if list_type == "tasks":
        username = (callback.from_user.username or "").strip() if callback.from_user else ""
        tasks = await fetch_all_user_tasks_strict(
            user_id=owner_user_id,
            assignee_username=username,
            task_filter="current",
            sort_dir="desc",
        )
        
        header = get_text("tasks.list_assignee_header_all_chats")
        filters_legend = get_text("tasks.list_filters_legend")
        
        await safe_call(
            callback.message.edit_text,
            f"{header}\n\n{filters_legend}",
            reply_markup=get_tasks_keyboard(
                _enrich_tasks_with_group(tasks),
                owner_user_id=owner_user_id,
                page=1,
                filter="current",
                selected_chat_id=-1,  # -1 означает "все чаты"
                is_private_chat=True,
            ),
            parse_mode="HTML",
        )
    
    elif list_type == "mytasks":
        tasks = await fetch_all_manager_tasks_strict(
            user_id=owner_user_id,
            task_filter="current",
            sort_dir="desc",
        )
        
        header = get_text("tasks.list_manager_header_all_chats")
        filters_legend = get_text("tasks.list_filters_legend")
        
        await safe_call(
            callback.message.edit_text,
            f"{header}\n\n{filters_legend}",
            reply_markup=get_my_tasks_keyboard(
                _enrich_tasks_with_group(tasks),
                owner_user_id=owner_user_id,
                page=1,
                filter="current",
                selected_chat_id=-1,  # -1 означает "все чаты"
                is_private_chat=True,
            ),
            parse_mode="HTML",
        )
    
    await safe_call(callback.answer)


@router.callback_query(ChatSelectCallback.filter(F.action == "back"))
async def handle_chat_select_back(callback: CallbackQuery, callback_data: ChatSelectCallback):
    """Возврат к выбору чата из списка задач."""
    owner_user_id = callback_data.owner_user_id
    if not callback.from_user or callback.from_user.id != owner_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    chats = await get_user_groups_with_names(owner_user_id)
    list_type = callback_data.list_type
    
    header = get_text("tasks.chat_select_header")
    
    await safe_call(
        callback.message.edit_text,
        header,
        reply_markup=get_chat_select_keyboard(
            chats=chats,
            list_type=list_type,
            owner_user_id=owner_user_id,
            page=1,
        ),
    )
    await safe_call(callback.answer)


@router.callback_query(ChatSelectCallback.filter(F.action == "noop"))
async def handle_chat_select_noop(callback: CallbackQuery, callback_data: ChatSelectCallback):
    """Неактивная кнопка."""
    await safe_call(callback.answer)

