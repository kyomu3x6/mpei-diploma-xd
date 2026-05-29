"""Обработчики действий (ActionCallback)."""

from aiogram import Router, F
from aiogram.types import CallbackQuery
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
import asyncio
from sqlalchemy import select, update, func
from datetime import datetime

from bot.keyboards.callback_data import ActionCallback, ConfirmCallback, SuggestDeadlineCallback
from bot.keyboards.inline import (
    get_help_keyboard,
    get_actually_add_to_chat_keyboard,
    get_add_to_chat_keyboard,
    get_my_tasks_keyboard,
    get_tasks_keyboard,
)
from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.utils.helpers import format_duration, escape_html, truncate_task_text
from bot.keyboards.inline import get_comment_prompt_keyboard
from .executor_flow_states import ExecutorFlowStates
from .executor_flow import validate_executor_access, comment_timeout_handler
from bot.services.infra.locale_loader import get_text
from bot.services.tasks.task_queries import (
    fetch_manager_tasks_strict,
    fetch_all_manager_tasks_strict,
    fetch_user_tasks_strict,
    fetch_all_user_tasks_strict,
    set_task_status_changing_for_user,
    get_task_list_header,
)
from bot.services.messaging.group_history import append_group_message
from bot.services.messaging.messages_store import answer_and_record
from bot.services.analytics.metrics import record_task_event
from database.engine import get_session
from database.models import Task, Group, User_group

from .helpers import (
    _enrich_tasks_with_group,
    _parse_task_and_owner,
    _set_task_status,
    _notify_task_author_on_close,
    _send_close_notification_to_group,
    _notify_task_executor_on_done,
    _notify_task_executor_on_cancel,
    get_chat_name,
    get_task_completion_delay_line_for_message,
    is_self_assigned_task,
)

router = Router(name="actions")


@router.callback_query(ActionCallback.filter(F.action == "add_to_team_chat"), F.message.chat.type == ChatType.PRIVATE)
async def handle_add_to_team_chat(callback: CallbackQuery, callback_data: ActionCallback):
    """Message3: гайд по подключению бота в командный чат (только в приватном чате)."""
    text = get_text("callbacks.add_to_team_chat_guide")
    # Добавляем реальную кнопку deep-link для добавления в чат
    try:
        me = await safe_call(callback.bot.get_me)
        bot_username = me.username or ""
    except Exception:
        bot_username = ""

    if bot_username:
        await safe_call(
            callback.message.answer,
            text,
            reply_markup=get_actually_add_to_chat_keyboard(bot_username),
        )
    else:
        await safe_call(callback.message.answer, text)
    await safe_call(callback.answer)


@router.callback_query(ActionCallback.filter(F.action == "help_author" or F.action == "ask_question"), F.message.chat.type == ChatType.PRIVATE)
async def handle_help_author(callback: CallbackQuery, callback_data: ActionCallback):
    """Message2: помощь — ссылка на автора (только приват)."""
    try:
        me = await safe_call(callback.bot.get_me)
        bot_username = me.username or ""
    except Exception:
        bot_username = ""

    text = get_text("help.author_contact")
    await safe_call(callback.message.answer, text, reply_markup=get_help_keyboard(bot_username))
    await safe_call(callback.answer)


@router.callback_query(ActionCallback.filter(F.action == "examples"), F.message.chat.type == ChatType.PRIVATE)
async def handle_examples(callback: CallbackQuery, callback_data: ActionCallback):
    """Отправляет 5 сообщений-примеров с интервалом 15с. На последнем — доп.кнопка вопроса."""
    try:
        me = await safe_call(callback.bot.get_me)
        bot_username = me.username or ""
    except Exception:
        bot_username = ""
    
    # Важно: ответить на callback сразу, иначе по таймауту Telegram вернёт ошибку
    try:
        await safe_call(callback.answer)
    except Exception:
        # Игнорируем, если уже отвечали или query устарел
        pass

    examples = []
    for idx in range(1, 6):
        title_key = f"commands.examples.scenario_{idx}_title"
        body_key = f"commands.examples.scenario_{idx}_body"
        title = get_text(title_key)
        body = get_text(body_key)
        examples.append(f"{title}\n{body}")

    # Отправляем 5 сообщений; на каждом кнопка "добавить в чат"; на последнем — и "у меня есть вопрос"
    for idx, text in enumerate(examples, start=1):
        is_last = idx == len(examples)
        await safe_call(callback.message.answer, text, reply_markup=get_add_to_chat_keyboard(bot_username, with_question=is_last))
        if not is_last:
            await asyncio.sleep(7)
    # Не отвечаем повторно на callback, чтобы избежать ошибок "query is too old"


@router.callback_query(ActionCallback.filter(F.action == "my_task_done"))
async def handle_my_task_done(callback: CallbackQuery, callback_data: ActionCallback):
    """Обработчик «Сдать» у задачи менеджера: сразу закрывает задачу (done), уведомляет исполнителя."""
    raw = callback_data.value or ""
    task_id, owner_user_id, selected_chat_id = _parse_task_and_owner(raw)
    if not task_id or owner_user_id is None:
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return
    if not callback.from_user or owner_user_id != callback.from_user.id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return

    await safe_call(callback.answer)

    task_data = None
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        if task.user != callback.from_user.id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        if task.status != "done":
            task_data = {
                "task_text": task.task,
                "to_user_id": task.to_user_id,
                "from_": task.from_,
                "to_": task.to_,
                "chat_id": task.chat_id,
                "priority": task.priority,
                "expiration": task.expiration,
            }

    if not task_data:
        await safe_call(callback.message.answer, get_text("callbacks.task_already_done"), parse_mode="HTML")
        return

    await _set_task_status(task_id, "done")

    is_self_assigned = is_self_assigned_task(task)
    if not is_self_assigned:
        executor_user_id = task_data["to_user_id"]
        if not executor_user_id and task_data["to_"] and task_data.get("chat_id"):
            try:
                async with get_session() as session:
                    result = await session.execute(
                        select(User_group.tg_user_id)
                        .where(User_group.chat_id == task_data["chat_id"])
                        .where(func.lower(User_group.username) == (task_data["to_"].lstrip("@").lower()))
                        .limit(1)
                    )
                    user_row = result.scalars().first()
                    if user_row:
                        executor_user_id = user_row
            except Exception as e:
                logger.warning(f"Failed to get user_id from users_group: {e}")
        if executor_user_id:
            group_name = None
            group_invite_link = None
            if task_data["chat_id"]:
                try:
                    async with get_session() as session:
                        group_res = await session.execute(
                            select(Group).where(Group.tg_chat_id == task_data["chat_id"]).limit(1)
                        )
                        group = group_res.scalars().first()
                        if group:
                            group_name = group.tg_group_name or str(task_data["chat_id"])
                            group_invite_link = group.invite_link
                        else:
                            group_name = str(task_data["chat_id"])
                except Exception as e:
                    logger.warning(f"Failed to get group name: {e}")
                    group_name = str(task_data["chat_id"])
            status_suffix = ""
            if task_data.get("expiration"):
                try:
                    now = datetime.now().astimezone()
                    deadline = task_data["expiration"].astimezone()
                    if now <= deadline:
                        status_suffix = get_text("tasks.task_closed_ontime_suffix")
                    else:
                        delay_seconds = int((now - deadline).total_seconds())
                        status_suffix = get_text("tasks.task_closed_late_suffix").format(
                            delay=format_duration(delay_seconds)
                        )
                except Exception:
                    pass
            author_username = callback.from_user.username or "" if callback.from_user else ""
            author_mention = escape_html(f"@{author_username}") if author_username else get_text("callbacks.no_user")
            asyncio.create_task(_notify_task_executor_on_done(
                bot=callback.bot,
                executor_user_id=executor_user_id,
                author_mention=author_mention,
                task_text=escape_html(task_data["task_text"]),
                status_suffix=status_suffix,
                is_high_priority=task_data.get("priority") in ("высокий", "high"),
                group_name=group_name,
                group_invite_link=group_invite_link,
            ))

    chat_id = callback.message.chat.id if callback.message.chat else None
    user_id = callback.from_user.id
    is_private_chat = (chat_id == user_id)
    # В личке: режим «все чаты» (-1) → выбранный чат → иначе чат закрытой задачи → иначе текущий чат. В группе — чат задачи.
    if is_private_chat and selected_chat_id == -1:
        tasks = await fetch_all_manager_tasks_strict(
            user_id=user_id,
            task_filter="current",
            sort_dir="desc",
        )
        header = get_text("tasks.list_manager_header_all_chats")
        selected_for_keyboard = -1
    else:
        if is_private_chat:
            effective_chat_id = selected_chat_id or task_data.get("chat_id") or chat_id
            selected_for_keyboard = selected_chat_id or (effective_chat_id if effective_chat_id != chat_id else None)
        else:
            effective_chat_id = task_data.get("chat_id") or chat_id
            selected_for_keyboard = selected_chat_id

        tasks = await fetch_manager_tasks_strict(
            chat_id=effective_chat_id,
            user_id=user_id,
            task_filter="current",
            sort_dir="desc",
        )
        header = await get_task_list_header(user_id, effective_chat_id, "manager")
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_my_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=user_id,
            page=1,
            filter="current",
            sort_dir="desc",
            selected_chat_id=selected_for_keyboard,
            is_private_chat=is_private_chat,
        ),
        parse_mode="HTML",
    )
    delay_line = get_task_completion_delay_line_for_message(task_data.get("expiration"))
    await safe_call(
        callback.message.answer,
        get_text("tasks.task_closed_success").format(
            task=escape_html(truncate_task_text(task_data["task_text"])),
            delay_line=delay_line,
        ),
        parse_mode="HTML",
    )


@router.callback_query(ActionCallback.filter(F.action == "my_task_ignored"))
async def handle_my_task_ignored(callback: CallbackQuery, callback_data: ActionCallback):
    """Обработчик отмены задачи менеджером."""
    raw = callback_data.value or ""
    task_id, owner_user_id, selected_chat_id = _parse_task_and_owner(raw)
    if not task_id or owner_user_id is None:
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return
    if not callback.from_user or owner_user_id != callback.from_user.id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    # Отвечаем на callback сразу, чтобы убрать "часики" у пользователя
    await safe_call(callback.answer)
    
    # Сохраняем данные задачи до изменения статуса
    task_data = None
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        if task.user != callback.from_user.id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        # Сохраняем данные для уведомления
        task_data = {
            "task_text": task.task,
            "to_user_id": task.to_user_id,
            "from_": task.from_,
            "to_": task.to_,
            "chat_id": task.chat_id,
            "priority": task.priority,
        }
    
    await _set_task_status(task_id, "ignored")
    
    # Отправляем уведомление исполнителю, если он отличается от автора
    if task_data:
        # Проверяем, не является ли задача самому себе
        is_self_assigned = is_self_assigned_task(task)
        
        if not is_self_assigned:
            # Определяем ID исполнителя
            executor_user_id = task_data["to_user_id"]
            
            # Если to_user_id не заполнен, ищем по username в users_group
            if not executor_user_id and task_data["to_"]:
                username = task_data["to_"]  # username уже в формате "@username"
                try:
                    async with get_session() as session_user:
                        result = await session_user.execute(
                            select(User_group.tg_user_id)
                            .where(func.lower(User_group.username) == username.lower())
                            .limit(1)
                        )
                        user_row = result.scalars().first()
                        if user_row:
                            executor_user_id = user_row
                except Exception as e:
                    logger.warning(f"Failed to get user_id from users_group for username={username}: {e}")
            
            # Если нашли executor_user_id — отправляем уведомление
            if executor_user_id:
                # Получаем имя группы и invite-ссылку
                group_name = None
                group_invite_link = None
                task_group_chat_id = task_data["chat_id"]
                
                if task_group_chat_id:
                    try:
                        async with get_session() as session_group:
                            group_res = await session_group.execute(
                                select(Group).where(Group.tg_chat_id == task_group_chat_id).limit(1)
                            )
                            group = group_res.scalars().first()
                            if group:
                                group_name = group.tg_group_name or str(task_group_chat_id)
                                group_invite_link = group.invite_link
                            else:
                                group_name = str(task_group_chat_id)
                    except Exception as e:
                        logger.warning(f"Failed to get group name for chat_id={task_group_chat_id}: {e}")
                        group_name = str(task_group_chat_id)
                
                # Формируем упоминание автора
                author_username = callback.from_user.username or ""
                author_mention = escape_html(f"@{author_username}") if author_username else get_text("callbacks.no_user")
                
                is_high_priority = task_data["priority"] in ("высокий", "high")
                
                # Отправляем уведомление исполнителю об отмене в фоне
                asyncio.create_task(_notify_task_executor_on_cancel(
                    bot=callback.bot,
                    executor_user_id=executor_user_id,
                    author_mention=author_mention,
                    task_text=escape_html(task_data["task_text"]),
                    is_high_priority=is_high_priority,
                    group_name=group_name,
                    group_invite_link=group_invite_link,
                ))
    
    chat_id = callback.message.chat.id if callback.message.chat else None
    user_id = callback.from_user.id
    is_private_chat = (chat_id == user_id)
    # В личке: режим «все чаты» (-1) → выбранный чат → иначе чат отменённой задачи → иначе текущий чат. В группе — чат задачи.
    if is_private_chat and selected_chat_id == -1:
        tasks = await fetch_all_manager_tasks_strict(
            user_id=user_id,
            task_filter="current",
            sort_dir="desc",
        )
        header = get_text("tasks.list_manager_header_all_chats")
        selected_for_keyboard = -1
    else:
        if is_private_chat:
            effective_chat_id = selected_chat_id or (task_data.get("chat_id") if task_data else None) or chat_id
            selected_for_keyboard = selected_chat_id or (effective_chat_id if effective_chat_id != chat_id else None)
        else:
            effective_chat_id = task_data["chat_id"] if task_data and task_data.get("chat_id") else chat_id
            selected_for_keyboard = selected_chat_id

        tasks = await fetch_manager_tasks_strict(
            chat_id=effective_chat_id,
            user_id=user_id,
            task_filter="current",
            sort_dir="desc",
        )
        header = await get_task_list_header(user_id, effective_chat_id, "manager")

    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_my_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=user_id,
            page=1,
            filter="current",
            sort_dir="desc",
            selected_chat_id=selected_for_keyboard,
            is_private_chat=is_private_chat,
        ),
        parse_mode="HTML",
    )
    # Сохраняем сообщение об отмене в историю
    await answer_and_record(
        callback.message,
        get_text("tasks.task_ignored_success").format(task=escape_html(truncate_task_text(task_data["task_text"]))),
        parse_mode="HTML",
    )


@router.callback_query(ActionCallback.filter(F.action == "my_task_changing"))
async def handle_my_task_pending(callback: CallbackQuery, callback_data: ActionCallback):
    """Обработчик запроса изменения задачи менеджером."""
    raw = callback_data.value or ""
    task_id, owner_user_id, selected_chat_id = _parse_task_and_owner(raw)
    if not task_id or owner_user_id is None:
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return
    if not callback.from_user or owner_user_id != callback.from_user.id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        if not task:
            await safe_call(callback.answer, get_text("callbacks.task_not_found"), show_alert=True)
            return
        if task.user != callback.from_user.id:
            await safe_call(callback.answer, get_text("callbacks.not_task_owner"), show_alert=True)
            return
    # Глобально перевести другие changing:{user_id} в active и установить changing:{user_id} для текущей задачи
    await set_task_status_changing_for_user(task_id, callback.from_user.id)
    
    chat_id = callback.message.chat.id if callback.message.chat else None
    user_id = callback.from_user.id
    is_private_chat = (chat_id == user_id)
    if is_private_chat and selected_chat_id == -1:
        tasks = await fetch_all_manager_tasks_strict(
            user_id=user_id,
            task_filter="current",
            sort_dir="desc",
        )
        header = get_text("tasks.list_manager_header_all_chats")
        selected_for_keyboard = -1
    else:
        # Если в личном чате - используем selected_chat_id для фильтрации
        effective_chat_id = selected_chat_id if (is_private_chat and selected_chat_id) else chat_id
        tasks = await fetch_manager_tasks_strict(
            chat_id=effective_chat_id,
            user_id=user_id,
            task_filter="current",
            sort_dir="desc",
        )
        # Получаем header с учётом типа чата (личный/групповой)
        header = await get_task_list_header(user_id, effective_chat_id, "manager")
        selected_for_keyboard = selected_chat_id
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_my_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=user_id,
            page=1,
            filter="current",
            sort_dir="desc",
            selected_chat_id=selected_for_keyboard,
            is_private_chat=is_private_chat,
        ),
        parse_mode="HTML",
    )
    text = get_text("tasks.task_change_request").format(task=escape_html(truncate_task_text(task.task)))
    await answer_and_record(callback.message, text, parse_mode="HTML")
    me = await safe_call(callback.message.bot.get_me)
    try:
        # Поддержка caption для медиа-сообщений (на всякий случай)
        if callback.message.chat and (callback.message.text or callback.message.caption):
            await append_group_message(
                int(callback.message.chat.id),
                text,
                getattr(callback.message, "date", None),
                int(me.id),
                me.username or None,
            )
    except Exception:
        pass
    await safe_call(callback.answer)


@router.callback_query(ConfirmCallback.filter(F.action == "complete_task"))
async def handle_complete_task(callback: CallbackQuery, callback_data: ConfirmCallback, state: FSMContext):
    """Обработчик завершения задачи через умное завершение.
    
    При подтверждении запускает FSM механизм сдачи задачи (аналогично обычной кнопке сдачи).
    """
    raw = callback_data.data or ""
    try:
        task_id = int(raw)
    except Exception:
        task_id = 0

    if not task_id:
        await safe_call(callback.answer, get_text("callbacks.invalid_task"), show_alert=True)
        return

    # Проверяем задачу и доступ ДО ответа на callback (для обеих кнопок - подтверждение и отмена)
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.answer, get_text("callbacks.task_not_found"), show_alert=True)
            return
        
        if task.status not in ("active", "completion_waiting"):
            await safe_call(callback.answer, get_text("executor_flow.task_not_active"), show_alert=True)
            return
        
        is_author = callback.from_user and task.user == callback.from_user.id
        if not is_author:
            # Проверяем, что пользователь является исполнителем задачи (умная сдача только для исполнителя)
            username = (callback.from_user.username or "").strip() if callback.from_user else ""
            if not callback.from_user or not validate_executor_access(task, callback.from_user.id, username):
                await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
                return

    if callback_data.confirmed:
        await safe_call(callback.answer)

        # Автор подтвердил «сдать» (естественный язык) — сразу закрываем задачу, уведомляем только исполнителя
        if is_author:
            await _set_task_status(task_id, "done")
            task_text = getattr(task, "task", "") or ""
            is_self_assigned = is_self_assigned_task(task)
            if not is_self_assigned and (task.to_user_id or task.to_):
                executor_user_id = task.to_user_id
                if not executor_user_id and task.to_ and task.chat_id:
                    try:
                        async with get_session() as session:
                            r = await session.execute(
                                select(User_group.tg_user_id)
                                .where(User_group.chat_id == task.chat_id)
                                .where(func.lower(User_group.username) == (task.to_.lstrip("@").lower()))
                                .limit(1)
                            )
                            u = r.scalars().first()
                            if u:
                                executor_user_id = u
                    except Exception:
                        pass
                if executor_user_id:
                    group_name = str(task.chat_id) if task.chat_id else None
                    group_invite_link = None
                    if task.chat_id:
                        try:
                            async with get_session() as session:
                                gr = await session.execute(select(Group).where(Group.tg_chat_id == task.chat_id).limit(1))
                                g = gr.scalars().first()
                                if g:
                                    group_name = g.tg_group_name or str(task.chat_id)
                                    group_invite_link = g.invite_link
                        except Exception:
                            pass
                    author_mention = escape_html(f"@{callback.from_user.username}") if (callback.from_user and callback.from_user.username) else get_text("callbacks.no_user")
                    status_suffix = ""
                    if getattr(task, "expiration", None):
                        now = datetime.now().astimezone()
                        try:
                            deadline = task.expiration.astimezone()
                            if now > deadline:
                                delay_seconds = int((now - deadline).total_seconds())
                                status_suffix = get_text("tasks.task_closed_late_suffix").format(
                                    delay=format_duration(delay_seconds)
                                )
                            else:
                                status_suffix = get_text("tasks.task_closed_ontime_suffix")
                        except Exception:
                            pass
                    asyncio.create_task(_notify_task_executor_on_done(
                        bot=callback.bot,
                        executor_user_id=executor_user_id,
                        author_mention=author_mention,
                        task_text=escape_html(task_text),
                        status_suffix=status_suffix,
                        is_high_priority=getattr(task, "priority", None) in ("высокий", "high"),
                        group_name=group_name,
                        group_invite_link=group_invite_link,
                    ))
            delay_line = get_task_completion_delay_line_for_message(getattr(task, "expiration", None))
            try:
                await callback.message.edit_text(
                    get_text("tasks.task_closed_success").format(
                        task=escape_html(truncate_task_text(task_text)),
                        delay_line=delay_line,
                    ),
                    reply_markup=None,
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return

        # Исполнитель подтвердил — возвращаем задачу в active, промпт комментария и FSM сдачи
        await _set_task_status(task_id, "active")
        text = get_text("executor_flow.submit_comment_prompt").format(task=escape_html(task.task))
        await safe_call(
            callback.message.edit_text,
            text,
            reply_markup=get_comment_prompt_keyboard(task_id, callback.from_user.id if callback.from_user else 0, "submit"),
            parse_mode="HTML",
        )
        
        # Устанавливаем FSM state
        # Умная сдача в чате: после подтверждения исполнителем редактируем это же сообщение
        # в уведомление автору (принять/на доработку), а не отправляем в личку автору
        is_group_chat = callback.message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
        await state.set_state(ExecutorFlowStates.waiting_comment)
        await state.update_data(
            task_id=task_id,
            flow_type="submit",
            executor_user_id=callback.from_user.id if callback.from_user else 0,
            executor_username=callback.from_user.username or "" if callback.from_user else "",
            selected_chat_id=None,  # Для complete_task selected_chat_id не используется
            prompt_message_id=callback.message.message_id,  # ID сообщения для редактирования
            filter="current",
            sort_dir="desc",
            page=1,
            smart_completion_chat_id=callback.message.chat.id if is_group_chat else None,
            smart_completion_message_id=callback.message.message_id if is_group_chat else None,
        )
        
        # Запускаем таймер 10 минут
        asyncio.create_task(
            comment_timeout_handler(
                bot=callback.bot,
                chat_id=callback.message.chat.id,
                task_id=task_id,
                user_id=callback.from_user.id if callback.from_user else 0,
                flow_type="submit",
                state=state,
                selected_chat_id=None,
                message_id=callback.message.message_id,
                executor_username=callback.from_user.username or "" if callback.from_user else "",
            )
        )
    else:
        # Отмена — возвращаем задачу в active и обновляем сообщение
        await _set_task_status(task_id, "active")
        await safe_call(callback.answer)
        try:
            if callback.message:
                await callback.message.edit_text(
                    get_text("llm_router.complete_task_cancelled") or "❌ Отменено",
                    reply_markup=None
                )
        except Exception:
            pass


@router.callback_query(ConfirmCallback.filter(F.action == "task_close"))
async def handle_task_close(callback: CallbackQuery, callback_data: ConfirmCallback):
    """Обработчик закрытия задачи исполнителем."""
    # data ожидается в формате "<task_id>|<owner_user_id>|<selected_chat_id>" (':' нельзя использовать в aiogram CallbackData)
    raw = callback_data.data or ""
    try:
        parts = raw.split("|")
        task_id = int(parts[0]) if len(parts) > 0 else 0
        owner_user_id = int(parts[1]) if len(parts) > 1 and parts[1] else None
        selected_chat_id = int(parts[2]) if len(parts) > 2 and parts[2] else None
    except Exception:
        task_id = 0
        owner_user_id = None
        selected_chat_id = None
    username = (callback.from_user.username or "").strip() if callback.from_user else ""

    if not task_id:
        await safe_call(callback.answer, get_text("callbacks.invalid_task"), show_alert=True)
        return

    # 1) Быстрая проверка соответствия ожидаемого владельца и нажавшего пользователя
    if owner_user_id is None or not callback.from_user or owner_user_id != callback.from_user.id:
        await safe_call(callback.answer, get_text("callbacks.close_not_your_task"), show_alert=True)
        return
    
    # Отвечаем на callback сразу, чтобы убрать "часики" у пользователя
    await safe_call(callback.answer)

    # 2) Проверяем в БД, что текущий пользователь является адресатом задачи
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()

        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return

        # Проверка является ли пользователь адресатом (assignees + legacy fallback)
        from bot.services.llm.router.helpers import is_user_assignee
        
        is_assignee = is_user_assignee(
            assignees=task.assignees,
            user_id=callback.from_user.id if callback.from_user else 0,
            username=username,
            legacy_to=task.to_,
            legacy_to_user_id=task.to_user_id,
        )

        if not is_assignee:
            await safe_call(
                callback.message.answer,
                get_text("callbacks.not_task_assignee"),
                parse_mode="HTML",
            )
            return
        
        # Проверяем, не сдана ли задача уже
        if task.status == "done":
            await safe_call(callback.message.answer, get_text("callbacks.task_already_done"), parse_mode="HTML")
            return

        if callback_data.confirmed:
            # Обновляем статус задачи в БД
            await session.execute(
                update(Task).where(Task.task_id == task_id).values(
                    status="done",
                    updated_at=datetime.now().astimezone()
                )
            )
            try:
                await record_task_event(
                    session,
                    event_type="status_changed",
                    task_id=task_id,
                    user_id=callback.from_user.id if callback.from_user else None,
                    chat_id=callback.message.chat.id if callback.message else None,
                    status="done",
                    priority=getattr(task, "priority", None),
                    expiration=getattr(task, "expiration", None),
                    to_=getattr(task, "to_", None),
                    task_text=getattr(task, "task", None),
                    source="callbacks",
                    payload={"action": "close"},
                    created_at=datetime.now().astimezone(),
                )
            except Exception:
                pass

    if callback_data.confirmed:
        # Определяем тип чата, где происходит закрытие
        current_chat_type = callback.message.chat.type if callback.message.chat else None
        is_private_chat = current_chat_type == ChatType.PRIVATE

        # Данные для уведомлений
        user_mention = escape_html(f"@{username}")
        task_text = escape_html(task.task)
        task_deadline = task.expiration
        task_author_user_id = task.user  # ID автора задачи (кто поставил)
        task_group_chat_id = task.chat_id  # ID группы, где создана задача
        is_high_priority = task.priority in ("высокий", "high")

        # Получаем имя группы и invite-ссылку для DM уведомлений
        group_name = None
        group_invite_link = None
        if task_group_chat_id:
            try:
                async with get_session() as session_group:
                    group_res = await session_group.execute(
                        select(Group).where(Group.tg_chat_id == task_group_chat_id).limit(1)
                    )
                    group = group_res.scalars().first()
                    if group:
                        group_name = group.tg_group_name or str(task_group_chat_id)
                        group_invite_link = group.invite_link
                    else:
                        group_name = str(task_group_chat_id)
            except Exception as e:
                logger.warning(f"Failed to get group name for chat_id={task_group_chat_id}: {e}")
                group_name = str(task_group_chat_id)

        # Вычисляем суффикс статуса (вовремя/с опозданием)
        status_suffix = ""
        if task_deadline:
            try:
                now = datetime.now().astimezone()
                deadline = task_deadline.astimezone()
                if now <= deadline:
                    status_suffix = get_text("tasks.task_closed_ontime_suffix")
                else:
                    delay_seconds = int((now - deadline).total_seconds())
                    status_suffix = get_text("tasks.task_closed_late_suffix").format(
                        delay=format_duration(delay_seconds)
                    )
            except Exception:
                pass

        # Проверяем, является ли автор и исполнитель одним человеком
        is_self_assigned = is_self_assigned_task(task)

        # Логика уведомлений:
        # - Закрытие в группе → только автору в DM
        # - Закрытие в личке → в группу + автору в DM
        # - Если задача самому себе → особая логика
        if is_private_chat:
            if is_self_assigned:
                # Задача самому себе, закрытие в личке
                if task_author_user_id != task_group_chat_id and task_group_chat_id:
                    # Задача была создана в группе → уведомляем группу в фоне
                    asyncio.create_task(_send_close_notification_to_group(
                        bot=callback.bot,
                        group_chat_id=task_group_chat_id,
                        executor_mention=user_mention,
                        task_text=task_text,
                        status_suffix=status_suffix,
                        is_high_priority=is_high_priority,
                    ))
                # Если task.user == task.chat_id — задача в личке самому себе, ничего не отправляем
            else:
                # Обычный кейс: автор и исполнитель разные
                # Закрытие в личке: отправляем в группу и автору в DM в фоне
                if task_group_chat_id:
                    asyncio.create_task(_send_close_notification_to_group(
                        bot=callback.bot,
                        group_chat_id=task_group_chat_id,
                        executor_mention=user_mention,
                        task_text=task_text,
                        status_suffix=status_suffix,
                        is_high_priority=is_high_priority,
                    ))
                if task_author_user_id:
                    asyncio.create_task(_notify_task_author_on_close(
                        bot=callback.bot,
                        author_user_id=task_author_user_id,
                        executor_mention=user_mention,
                        task_text=task_text,
                        status_suffix=status_suffix,
                        is_high_priority=is_high_priority,
                        group_name=group_name,
                        group_invite_link=group_invite_link,
                    ))
        else:
            # Закрытие в группе: только автору в DM (если автор != исполнитель) в фоне
            if task_author_user_id and not is_self_assigned:
                asyncio.create_task(_notify_task_author_on_close(
                    bot=callback.bot,
                    author_user_id=task_author_user_id,
                    executor_mention=user_mention,
                    task_text=task_text,
                    status_suffix=status_suffix,
                    is_high_priority=is_high_priority,
                    group_name=group_name,
                    group_invite_link=group_invite_link,
                ))

        chat_id = callback.message.chat.id
        assignee_user_id = callback.from_user.id if callback.from_user else None
        is_private_for_list = (chat_id == owner_user_id)
        # В личке: режим «все чаты» (-1) → выбранный чат → иначе чат закрытой задачи → иначе текущий чат.
        if is_private_for_list and selected_chat_id == -1:
            tasks = await fetch_all_user_tasks_strict(
                user_id=owner_user_id,
                assignee_username=username,
                task_filter="current",
                sort_dir="desc",
            )
            header = get_text("tasks.list_assignee_header_all_chats")
            selected_for_keyboard = -1
        else:
            if is_private_for_list:
                effective_chat_id = selected_chat_id or task_group_chat_id or chat_id
                selected_for_keyboard = selected_chat_id or (effective_chat_id if effective_chat_id != chat_id else None)
            else:
                effective_chat_id = chat_id
                selected_for_keyboard = selected_chat_id

            tasks = await fetch_user_tasks_strict(
                chat_id=effective_chat_id,
                user_id=owner_user_id,
                assignee_username=username,
                task_filter="current",
                sort_dir="desc",
                assignee_user_id=assignee_user_id,
            )
            header = await get_task_list_header(owner_user_id, effective_chat_id, "assignee")

        filters_legend = get_text("tasks.list_filters_legend")
        await safe_call(
            callback.message.edit_text,
            f"{header}\n\n{filters_legend}",
            reply_markup=get_tasks_keyboard(
                _enrich_tasks_with_group(tasks),
                owner_user_id=owner_user_id,
                page=1,
                filter="current",
                sort_dir="desc",
                selected_chat_id=selected_for_keyboard,
                is_private_chat=is_private_for_list,
            ),
            parse_mode="HTML",
        )
        delay_line = get_task_completion_delay_line_for_message(task_deadline)
        await safe_call(
            callback.message.answer,
            get_text("tasks.task_closed_success").format(
                task=truncate_task_text(task_text),
                delay_line=delay_line,
            ),
            parse_mode="HTML",
        )
    else:
        # Возврат к списку (без закрытия)
        chat_id = callback.message.chat.id
        assignee_user_id = callback.from_user.id if callback.from_user else None
        is_private_for_list = (chat_id == owner_user_id)
        if is_private_for_list and selected_chat_id == -1:
            tasks = await fetch_all_user_tasks_strict(
                user_id=owner_user_id,
                assignee_username=username,
                task_filter="current",
                sort_dir="desc",
            )
            header = get_text("tasks.list_assignee_header_all_chats")
            selected_for_keyboard = -1
        else:
            if is_private_for_list:
                # task ещё в контексте — используем task.chat_id
                task_chat_id = getattr(task, "chat_id", None) if task else None
                effective_chat_id = selected_chat_id or task_chat_id or chat_id
                selected_for_keyboard = selected_chat_id or (effective_chat_id if effective_chat_id != chat_id else None)
            else:
                effective_chat_id = chat_id
                selected_for_keyboard = selected_chat_id

            tasks = await fetch_user_tasks_strict(
                chat_id=effective_chat_id,
                user_id=owner_user_id,
                assignee_username=username,
                task_filter="current",
                sort_dir="desc",
                assignee_user_id=assignee_user_id,
            )
            header = await get_task_list_header(owner_user_id, effective_chat_id, "assignee")

        filters_legend = get_text("tasks.list_filters_legend")
        await safe_call(
            callback.message.edit_text,
            f"{header}\n\n{filters_legend}",
            reply_markup=get_tasks_keyboard(
                _enrich_tasks_with_group(tasks),
                owner_user_id=owner_user_id,
                page=1,
                filter="current",
                sort_dir="desc",
                selected_chat_id=selected_for_keyboard,
                is_private_chat=is_private_for_list,
            ),
            parse_mode="HTML",
        )
        await safe_call(callback.answer)


# =============================================================================
# ОБРАБОТЧИКИ ДЛЯ ЗАДАЧ, ПОСТАВЛЕННЫХ САМОМУ СЕБЕ (SELF-TASK)
# =============================================================================


@router.callback_query(ActionCallback.filter(F.action == "self_task_done"))
async def handle_self_task_done(callback: CallbackQuery, callback_data: ActionCallback):
    """Обработчик закрытия задачи, поставленной себе (для /tasks).
    
    Упрощённая версия без executor flow - сразу переводит в done.
    """
    raw = callback_data.value or ""
    task_id, owner_user_id, selected_chat_id = _parse_task_and_owner(raw)
    if not task_id or owner_user_id is None:
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return
    if not callback.from_user or owner_user_id != callback.from_user.id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу для получения текста и дедлайна
    task_text = ""
    task_expiration = None
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        if task.status == "done":
            await safe_call(callback.message.answer, get_text("callbacks.task_already_done"), parse_mode="HTML")
            return
        task_text = task.task or ""
        task_expiration = getattr(task, "expiration", None)
    
    # Переводим задачу в done
    await _set_task_status(task_id, "done")
    
    # Возвращаем к списку задач
    chat_id = callback.message.chat.id
    username = (callback.from_user.username or "").strip()
    assignee_user_id = callback.from_user.id
    is_private_for_list = (chat_id == owner_user_id)
    if is_private_for_list and selected_chat_id == -1:
        tasks = await fetch_all_user_tasks_strict(
            user_id=owner_user_id,
            assignee_username=username,
            task_filter="current",
            sort_dir="desc",
        )
        header = get_text("tasks.list_assignee_header_all_chats")
        selected_for_keyboard = -1
    else:
        effective_chat_id = selected_chat_id if (is_private_for_list and selected_chat_id) else chat_id
        tasks = await fetch_user_tasks_strict(
            chat_id=effective_chat_id,
            user_id=owner_user_id,
            assignee_username=username,
            task_filter="current",
            sort_dir="desc",
            assignee_user_id=assignee_user_id,
        )
        header = await get_task_list_header(owner_user_id, effective_chat_id, "assignee")
        # Добавляем название чата если выбран конкретный чат в личке
        if is_private_for_list and selected_chat_id and selected_chat_id != -1:
            chat_name = await get_chat_name(selected_chat_id)
            if chat_name:
                header = f"{header}\n📍 {chat_name}"
        selected_for_keyboard = selected_chat_id
    
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=owner_user_id,
            page=1,
            filter="current",
            sort_dir="desc",
            selected_chat_id=selected_for_keyboard,
            is_private_chat=is_private_for_list,
        ),
        parse_mode="HTML",
    )
    
    delay_line = get_task_completion_delay_line_for_message(task_expiration)
    await safe_call(
        callback.message.answer,
        get_text("tasks.self_task_done_success").format(
            task=truncate_task_text(task_text),
            delay_line=delay_line,
        ),
        parse_mode="HTML",
    )


@router.callback_query(ActionCallback.filter(F.action == "self_my_task_done"))
async def handle_self_my_task_done(callback: CallbackQuery, callback_data: ActionCallback):
    """Обработчик закрытия задачи, поставленной себе (для /mytasks).
    
    Упрощённая версия без executor flow - сразу переводит в done.
    """
    raw = callback_data.value or ""
    task_id, owner_user_id, selected_chat_id = _parse_task_and_owner(raw)
    if not task_id or owner_user_id is None:
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return
    if not callback.from_user or owner_user_id != callback.from_user.id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу для получения текста и дедлайна
    task_text = ""
    task_expiration = None
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        if task.user != callback.from_user.id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        if task.status == "done":
            await safe_call(callback.message.answer, get_text("callbacks.task_already_done"), parse_mode="HTML")
            return
        task_text = task.task or ""
        task_expiration = getattr(task, "expiration", None)
    
    # Переводим задачу в done
    await _set_task_status(task_id, "done")
    
    # Возвращаем к списку поставленных задач
    chat_id = callback.message.chat.id
    is_private_for_list = (chat_id == owner_user_id)
    if is_private_for_list and selected_chat_id == -1:
        tasks = await fetch_all_manager_tasks_strict(
            user_id=owner_user_id,
            task_filter="current",
            sort_dir="desc",
        )
        header = get_text("tasks.list_manager_header_all_chats")
        selected_for_keyboard = -1
    else:
        effective_chat_id = selected_chat_id if (is_private_for_list and selected_chat_id) else chat_id
        tasks = await fetch_manager_tasks_strict(
            chat_id=effective_chat_id,
            user_id=owner_user_id,
            task_filter="current",
            sort_dir="desc",
        )
        header = await get_task_list_header(owner_user_id, effective_chat_id, "manager")
        # Добавляем название чата если выбран конкретный чат в личке
        if is_private_for_list and selected_chat_id and selected_chat_id != -1:
            chat_name = await get_chat_name(selected_chat_id)
            if chat_name:
                header = f"{header}\n📍 {chat_name}"
        selected_for_keyboard = selected_chat_id
    
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_my_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=owner_user_id,
            page=1,
            filter="current",
            sort_dir="desc",
            selected_chat_id=selected_for_keyboard,
            is_private_chat=is_private_for_list,
        ),
        parse_mode="HTML",
    )
    
    delay_line = get_task_completion_delay_line_for_message(task_expiration)
    await safe_call(
        callback.message.answer,
        get_text("tasks.self_task_done_success").format(
            task=truncate_task_text(task_text),
            delay_line=delay_line,
        ),
        parse_mode="HTML",
    )


@router.callback_query(ActionCallback.filter(F.action == "self_my_task_ignored"))
async def handle_self_my_task_ignored(callback: CallbackQuery, callback_data: ActionCallback):
    """Обработчик отмены задачи, поставленной себе (для /mytasks).
    
    Упрощённая версия - сразу переводит в ignored без уведомлений.
    """
    raw = callback_data.value or ""
    task_id, owner_user_id, selected_chat_id = _parse_task_and_owner(raw)
    if not task_id or owner_user_id is None:
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return
    if not callback.from_user or owner_user_id != callback.from_user.id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу для получения текста
    task_text = ""
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        if task.user != callback.from_user.id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        task_text = task.task or ""
    
    # Переводим задачу в ignored
    await _set_task_status(task_id, "ignored")
    
    # Возвращаем к списку поставленных задач
    chat_id = callback.message.chat.id
    is_private_for_list = (chat_id == owner_user_id)
    if is_private_for_list and selected_chat_id == -1:
        tasks = await fetch_all_manager_tasks_strict(
            user_id=owner_user_id,
            task_filter="current",
            sort_dir="desc",
        )
        header = get_text("tasks.list_manager_header_all_chats")
        selected_for_keyboard = -1
    else:
        effective_chat_id = selected_chat_id if (is_private_for_list and selected_chat_id) else chat_id
        tasks = await fetch_manager_tasks_strict(
            chat_id=effective_chat_id,
            user_id=owner_user_id,
            task_filter="current",
            sort_dir="desc",
        )
        header = await get_task_list_header(owner_user_id, effective_chat_id, "manager")
        # Добавляем название чата если выбран конкретный чат в личке
        if is_private_for_list and selected_chat_id and selected_chat_id != -1:
            chat_name = await get_chat_name(selected_chat_id)
            if chat_name:
                header = f"{header}\n📍 {chat_name}"
        selected_for_keyboard = selected_chat_id
    
    filters_legend = get_text("tasks.list_filters_legend")
    await safe_call(
        callback.message.edit_text,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_my_tasks_keyboard(
            _enrich_tasks_with_group(tasks),
            owner_user_id=owner_user_id,
            page=1,
            filter="current",
            sort_dir="desc",
            selected_chat_id=selected_for_keyboard,
            is_private_chat=is_private_for_list,
        ),
        parse_mode="HTML",
    )
    
    # Уведомляем об успешной отмене
    await safe_call(
        callback.message.answer,
        get_text("tasks.self_task_cancelled_success").format(
            task=truncate_task_text(task_text)
        ),
        parse_mode="HTML",
    )


@router.callback_query(ActionCallback.filter(F.action == "self_my_task_changing"))
async def handle_self_my_task_changing(callback: CallbackQuery, callback_data: ActionCallback):
    """Обработчик изменения задачи, поставленной себе (для /mytasks).
    
    Переводит задачу в статус changing:{user_id} и запрашивает изменения.
    """
    raw = callback_data.value or ""
    task_id, owner_user_id, selected_chat_id = _parse_task_and_owner(raw)
    if not task_id or owner_user_id is None:
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return
    if not callback.from_user or owner_user_id != callback.from_user.id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу
    task_text = ""
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        if task.user != callback.from_user.id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        task_text = task.task or ""
    
    # Переводим задачу в changing:{user_id}
    await set_task_status_changing_for_user(task_id, callback.from_user.id)
    
    # Запрашиваем изменения
    await safe_call(
        callback.message.edit_text,
        get_text("tasks.task_change_request").format(task=escape_html(task_text)),
        parse_mode="HTML",
    )


@router.callback_query(SuggestDeadlineCallback.filter())
async def handle_suggested_deadline(callback: CallbackQuery, callback_data: SuggestDeadlineCallback):
    """Обработчик принятия/отклонения предложенного дедлайна после создания задачи."""
    task_id = callback_data.task_id
    deadline_iso = (callback_data.deadline_iso or "").strip()
    action = (callback_data.action or "").strip().lower()

    if not task_id or action not in ("accept", "decline"):
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return

    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        if not task:
            await safe_call(callback.answer, get_text("callbacks.task_not_found"), show_alert=True)
            return
        if task.user != (callback.from_user.id if callback.from_user else None):
            await safe_call(callback.answer, get_text("callbacks.not_task_owner"), show_alert=True)
            return

    await safe_call(callback.answer)

    if action == "accept":
        try:
            # deadline_iso в формате YYYY-MM-DDTHHMM
            dt = datetime.strptime(deadline_iso, "%Y-%m-%dT%H%M")
            dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
            if dt <= datetime.now().astimezone():
                text = get_text("llm_router.suggested_deadline_declined") or "Дедлайн отклонён"
            else:
                async with get_session() as session:
                    task = await session.get(Task, task_id)
                    if task is not None:
                        task.expiration = dt
                text = get_text("llm_router.suggested_deadline_accepted") or "✅ Дедлайн принят"
        except (ValueError, TypeError):
            text = get_text("llm_router.suggested_deadline_declined") or "Дедлайн отклонён"
    else:
        text = get_text("llm_router.suggested_deadline_declined") or "Дедлайн отклонён"

    try:
        await callback.message.edit_text(text, reply_markup=None)
    except Exception:
        pass

