"""Обработчики флоу исполнителя."""

import asyncio
from datetime import datetime, timedelta
from typing import Optional

from aiogram import Router, F
from aiogram.types import CallbackQuery, Message
from typing import Optional
from aiogram.fsm.context import FSMContext
from sqlalchemy import select, update, func

from bot.keyboards.callback_data import (
    ExecutorFlowCallback,
    DeadlinePickerCallback,
    ActionCallback,
    AuthorResponseCallback,
    ExecutorSelectCallback,
)
from bot.keyboards.inline import (
    get_comment_prompt_keyboard,
    get_deadline_picker_keyboard,
    get_tasks_keyboard,
    get_executor_select_keyboard,
    get_author_submit_response_keyboard,
    get_author_reschedule_response_keyboard,
    get_author_cancel_response_keyboard,
    get_executor_actions_keyboard,
    get_back_to_chats_keyboard,
)
from bot.utils.logger import logger
from bot.utils.retry import safe_call
from bot.utils.helpers import escape_html, format_deadline_offset
from bot.services.infra.locale_loader import get_text
from bot.services.tasks.task_queries import (
    fetch_user_tasks_strict,
    fetch_all_user_tasks_strict,
    get_task_list_header,
    get_user_mention,
)
from bot.services.analytics.metrics import record_task_event
from bot.services.llm.validator import parse_custom_deadline
from database.engine import get_session
from database.models import Task, User_group

from .executor_flow_states import ExecutorFlowStates
from .helpers import (
    _enrich_tasks_with_group,
    get_executors_for_chat,
    notify_executor,
    get_chat_name,
    get_task_completion_delay_line_for_message,
)


router = Router(name="executor_flow")


def get_deadline_offset_labels(lang: str = "ru") -> dict[str, str]:
    """Возвращает маппинг смещений дедлайна в человекочитаемый формат.
    
    Args:
        lang: код языка ("ru" или "en")
        
    Returns:
        Словарь с маппингом смещений
    """
    if lang == "en":
        return {
            "1h": "+1 hour",
            "1d": "+1 day",
            "3d": "+3 days",
            "1w": "+1 week",
        }
    # По умолчанию русский
    return {
        "1h": "+1 час",
        "1d": "+1 день",
        "3d": "+3 дня",
        "1w": "+1 неделя",
    }


def validate_executor_access(task: Task, user_id: int, username: str = "") -> bool:
    """Проверяет, что пользователь является исполнителем задачи.
    
    Args:
        task: объект задачи
        user_id: telegram user_id
        username: telegram username (без @)
        
    Returns:
        True если пользователь является исполнителем
    """
    from bot.services.llm.router.helpers import is_user_assignee
    
    return is_user_assignee(
        assignees=task.assignees,
        user_id=user_id,
        username=username,
        legacy_to=task.to_,
        legacy_to_user_id=task.to_user_id,
    )


def calculate_new_deadline(current: datetime, delta: str) -> datetime:
    """Вычисляет новый дедлайн на основе текущего и дельты.
    
    Args:
        current: текущий дедлайн
        delta: строка дельты: "1h", "1d", "3d", "1w"
        
    Returns:
        новый дедлайн
    """
    if delta == "1h":
        return current + timedelta(hours=1)
    elif delta == "1d":
        return current + timedelta(days=1)
    elif delta == "3d":
        return current + timedelta(days=3)
    elif delta == "1w":
        return current + timedelta(weeks=1)
    else:
        return current + timedelta(days=1)


async def send_author_notification(
    bot,
    task: Task,
    flow_type: str,
    comment: str,
    new_deadline: Optional[datetime] = None,
    edit_chat_id: Optional[int] = None,
    edit_message_id: Optional[int] = None,
) -> Optional[int]:
    """Отправляет уведомление автору задачи; при умной сдаче в чате также редактирует сообщение в группе.
    
    Если заданы edit_chat_id и edit_message_id и flow_type == "submit", редактирует сообщение в чате
    и отправляет то же уведомление автору в личку. Возвращает message_id сообщения в личке автору (для синхронизации).
    
    Returns:
        message_id сообщения, отправленного автору в личку, или None.
    """
    try:
        author_user_id = task.user
        executor_user_id = task.flow_initiator_user_id
        
        # Получаем упоминание исполнителя (поддержка assignees с fallback на legacy)
        from bot.services.llm.router.helpers import format_assignees_display
        executor_mention = format_assignees_display(getattr(task, 'assignees', None))
        if not executor_mention:
            executor_mention = task.to_ if task.to_ else await get_user_mention(executor_user_id or 0, task.chat_id)
        
        # Формируем текст уведомления
        if flow_type == "submit":
            # Вычисляем прогресс для множественных адресатов
            assignees = task.assignees or []
            completed_assignees = task.completed_assignees or []
            total_assignees = len(assignees) if assignees else 1
            # Текущий исполнитель ещё не добавлен в completed_assignees, поэтому +1
            completed_count = len(completed_assignees) + 1
            
            # Для задач с одним исполнителем используем старый формат
            if total_assignees == 1:
                # Получаем упоминание конкретного исполнителя
                executor_specific_mention = None
                if assignees:
                    assignee = assignees[0]
                    if assignee.get("username"):
                        executor_specific_mention = assignee.get("username")
                        if not executor_specific_mention.startswith("@"):
                            executor_specific_mention = f"@{executor_specific_mention}"
                    elif assignee.get("nickname"):
                        executor_specific_mention = assignee.get("nickname")
                    elif assignee.get("user_id"):
                        executor_specific_mention = await get_user_mention(assignee.get("user_id"), task.chat_id)
                
                # Fallback на legacy-поля или executor_user_id
                if not executor_specific_mention:
                    executor_specific_mention = task.to_ if task.to_ else await get_user_mention(executor_user_id or 0, task.chat_id)
                
                # Старый формат сообщения
                if comment:
                    template = get_text("executor_flow.author_submit_notification_with_comment")
                    text = template.format(
                        executor=executor_specific_mention,
                        task=escape_html(task.task),
                        comment=escape_html(comment),
                    )
                else:
                    template = get_text("executor_flow.author_submit_notification")
                    text = template.format(
                        executor=executor_specific_mention,
                        task=escape_html(task.task),
                    )
            else:
                # Для множественных адресатов используем новый формат со счётчиком
                # Получаем упоминание конкретного сдавшего исполнителя
                executor_specific_mention = None
                if assignees and executor_user_id:
                    for assignee in assignees:
                        if assignee.get("user_id") == executor_user_id:
                            if assignee.get("username"):
                                executor_specific_mention = assignee.get("username")
                                if not executor_specific_mention.startswith("@"):
                                    executor_specific_mention = f"@{executor_specific_mention}"
                            elif assignee.get("nickname"):
                                executor_specific_mention = assignee.get("nickname")
                            break
                
                # Fallback
                if not executor_specific_mention:
                    executor_specific_mention = await get_user_mention(executor_user_id or 0, task.chat_id)
                
                # Проверяем, это последний ли адресат
                if completed_count >= total_assignees:
                    # Все сдали
                    template = get_text("executor_flow.author_submit_notification_complete")
                    text = template.format(
                        total=total_assignees,
                        task=escape_html(task.task),
                    )
                else:
                    # Частичная сдача
                    if comment:
                        template = get_text("executor_flow.author_submit_notification_partial_with_comment")
                        text = template.format(
                            executor=executor_specific_mention,
                            completed=completed_count,
                            total=total_assignees,
                            task=escape_html(task.task),
                            comment=escape_html(comment),
                        )
                    else:
                        template = get_text("executor_flow.author_submit_notification_partial")
                        text = template.format(
                            executor=executor_specific_mention,
                            completed=completed_count,
                            total=total_assignees,
                            task=escape_html(task.task),
                        )
            # Добавляем информацию об опоздании при сдаче после дедлайна
            delay_line = get_task_completion_delay_line_for_message(getattr(task, "expiration", None))
            if delay_line:
                text = text + delay_line
            keyboard = get_author_submit_response_keyboard(task.task_id, author_user_id, executor_user_id or 0)
        elif flow_type == "reschedule":
            if new_deadline and comment:
                template = get_text("executor_flow.author_reschedule_notification_with_comment")
                text = template.format(
                    executor=executor_mention,
                    task=escape_html(task.task),
                    deadline=new_deadline.strftime("%d.%m %H:%M"),
                    comment=escape_html(comment),
                )
            elif new_deadline:
                template = get_text("executor_flow.author_reschedule_notification")
                text = template.format(
                    executor=executor_mention,
                    task=escape_html(task.task),
                    deadline=new_deadline.strftime("%d.%m %H:%M"),
                )
            else:
                return
            keyboard = get_author_reschedule_response_keyboard(task.task_id, author_user_id, executor_user_id or 0)
        elif flow_type == "cancel":
            if comment:
                template = get_text("executor_flow.author_cancel_notification_with_comment")
                text = template.format(
                    executor=executor_mention,
                    task=escape_html(task.task),
                    comment=escape_html(comment),
                )
            else:
                template = get_text("executor_flow.author_cancel_notification")
                text = template.format(
                    executor=executor_mention,
                    task=escape_html(task.task),
                )
            keyboard = get_author_cancel_response_keyboard(task.task_id, author_user_id, executor_user_id or 0)
        else:
            return
        
        # Умная сдача в чате: редактируем сообщение в группе и/или отправляем автору в личку
        dm_message_id = None
        if edit_chat_id is not None and edit_message_id is not None and flow_type == "submit":
            await safe_call(
                bot.edit_message_text,
                chat_id=edit_chat_id,
                message_id=edit_message_id,
                text=text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            logger.info(f"send_author_notification: edited message in chat {edit_chat_id}, flow_type={flow_type}")
            if edit_chat_id == author_user_id:
                return edit_message_id

        sent = await safe_call(
            bot.send_message,
            chat_id=author_user_id,
            text=text,
            parse_mode="HTML",
            reply_markup=keyboard,
        )
        if sent:
            dm_message_id = getattr(sent, "message_id", None)
        logger.info(f"send_author_notification: sent to author_user_id={author_user_id}, flow_type={flow_type}")

        # Сохраняем message_id уведомления для умного принятия (обновление сообщения в ЛС при принятии из чата)
        if sent and hasattr(sent, "message_id"):
            try:
                async with get_session() as session:
                    row = await session.execute(select(Task).where(Task.task_id == task.task_id))
                    current_task = row.scalars().first()
                    if current_task:
                        notification_data = {
                            "flow_type": flow_type,
                            "executor_user_id": executor_user_id or 0,
                            "author_notification_message_id": sent.message_id,
                            "author_notification_text": text,
                        }
                        pairs = list(current_task.trigger_and_answer or [])
                        pairs.append(notification_data)
                        await session.execute(
                            update(Task).where(Task.task_id == task.task_id).values(trigger_and_answer=pairs)
                        )
                        await session.commit()
                        logger.info(f"send_author_notification: saved message_id={sent.message_id} for task_id={task.task_id}")
            except Exception as e:
                logger.warning(f"send_author_notification: failed to save message_id: {e}")
        return dm_message_id
    except Exception as e:
        logger.warning(f"send_author_notification: failed to send to author {task.user}: {e}")
        return None


async def run_author_initiated_submit(
    bot,
    task_id: int,
    author_user_id: int,
    edit_chat_id: int,
    edit_message_id: int,
    is_group: bool,
) -> bool:
    """Флоу «автор нажал Сдать»: done_waiting + уведомление с Принять/На доработку.
    Используется из mytasks (кнопка) и из умной сдачи (автор подтвердил в чате).
    Returns True если успешно, False если задача не найдена/не активна/не автор."""
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        if not task or task.user != author_user_id or task.status != "active":
            return False

        executor_user_id = None
        if getattr(task, "assignees", None) and len(task.assignees) > 0:
            executor_user_id = task.assignees[0].get("user_id")
        if not executor_user_id:
            executor_user_id = task.to_user_id
        if not executor_user_id and getattr(task, "to_", None):
            to_ = (task.to_ or "").strip()
            if to_.startswith("@"):
                to_ = to_[1:]
            if to_:
                ug = await session.execute(
                    select(User_group.tg_user_id).where(
                        User_group.chat_id == task.chat_id,
                        func.lower(User_group.username) == to_.lower(),
                    ).limit(1)
                )
                u = ug.scalars().first()
                if u:
                    executor_user_id = u
        if not executor_user_id:
            executor_user_id = author_user_id

        await session.execute(
            update(Task)
            .where(Task.task_id == task_id)
            .values(
                status="done_waiting",
                flow_initiator_user_id=executor_user_id,
                executor_comment="",
            )
        )
        # Метрика: сдача через кнопку (author initiated submit)
        try:
            await record_task_event(
                session,
                event_type="executor_flow",
                task_id=task_id,
                user_id=author_user_id,
                chat_id=getattr(task, "chat_id", None),
                status="done_waiting",
                source="executor_flow",
                button_done=True,
                payload={"flow_type": "submit", "has_comment": False, "author_initiated": True},
                created_at=datetime.now().astimezone(),
            )
        except Exception:
            pass
        await session.commit()
        task.status = "done_waiting"
        task.flow_initiator_user_id = executor_user_id
        task.executor_comment = ""

    dm_message_id = await send_author_notification(
        bot, task, "submit", "", None,
        edit_chat_id=edit_chat_id, edit_message_id=edit_message_id,
    )

    if is_group and dm_message_id is not None:
        async with get_session() as session:
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    author_notification_group_chat_id=edit_chat_id,
                    author_notification_group_message_id=edit_message_id,
                    author_notification_dm_message_id=dm_message_id,
                )
            )
    return True


async def comment_timeout_handler(
    bot,
    chat_id: int,
    task_id: int,
    user_id: int,
    flow_type: str,
    state: FSMContext,
    filter: str = "current",
    sort_dir: str = "desc",
    page: int = 1,
    selected_chat_id: Optional[int] = None,
    message_id: Optional[int] = None,
    executor_username: str = "",
) -> None:
    """Обработчик таймаута ожидания комментария (10 минут).
    
    Args:
        bot: экземпляр бота
        chat_id: ID чата для отправки уведомления
        task_id: ID задачи
        user_id: ID пользователя
        flow_type: тип флоу
        state: FSM context
        filter: фильтр списка задач
        sort_dir: направление сортировки
        page: страница списка
        selected_chat_id: ID выбранного чата
        message_id: ID сообщения для редактирования
        executor_username: username исполнителя
    """
    await asyncio.sleep(600)  # 10 минут
    
    try:
        data = await state.get_data()
        if data.get("task_id") == task_id:
            # FSM всё ещё активен - отправляем без комментария
            await handle_send_without_comment_internal(
                bot=bot,
                chat_id=chat_id,
                task_id=task_id,
                user_id=user_id,
                flow_type=flow_type,
                state=state,
                filter=filter,
                sort_dir=sort_dir,
                page=page,
                selected_chat_id=selected_chat_id,
                message_id=message_id,
                executor_username=executor_username,
            )
            logger.info(f"comment_timeout_handler: auto-sent without comment for task_id={task_id}")
    except Exception as e:
        logger.warning(f"comment_timeout_handler: error for task_id={task_id}: {e}")


async def handle_send_without_comment_internal(
    bot,
    chat_id: int,
    task_id: int,
    user_id: int,
    flow_type: str,
    state: FSMContext,
    filter: str = "current",
    sort_dir: str = "desc",
    page: int = 1,
    selected_chat_id: Optional[int] = None,
    message_id: Optional[int] = None,
    executor_username: str = "",
) -> None:
    """Внутренняя функция отправки без комментария.
    
    Args:
        bot: экземпляр бота
        chat_id: ID чата
        task_id: ID задачи
        user_id: ID пользователя
        flow_type: тип флоу
        state: FSM context
        filter: фильтр списка задач
        sort_dir: направление сортировки
        page: страница списка
        selected_chat_id: ID выбранного чата
        message_id: ID сообщения для редактирования
        executor_username: username исполнителя
    """
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task or task.status != "active":
            if message_id:
                await safe_call(
                    bot.edit_message_text,
                    chat_id=chat_id,
                    message_id=message_id,
                    text=get_text("executor_flow.task_not_active"),
                    parse_mode="HTML",
                )
            else:
                await safe_call(
                    bot.send_message,
                    chat_id=chat_id,
                    text=get_text("executor_flow.task_not_active"),
                    parse_mode="HTML",
                )
            await state.clear()
            return
        
        # Определяем новый статус
        if flow_type == "submit":
            new_status = "done_waiting"
        elif flow_type == "reschedule":
            new_status = "deadline_waiting"
            data = await state.get_data()
            selected_deadline = data.get("selected_deadline")
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    status=new_status,
                    executor_comment="",
                    requested_deadline=selected_deadline,
                    flow_initiator_user_id=user_id,
                )
            )
        elif flow_type == "cancel":
            new_status = "cancel_waiting"
        else:
            await state.clear()
            return
        
        # Обновляем задачу
        if flow_type != "reschedule":
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    status=new_status,
                    executor_comment="",
                    flow_initiator_user_id=user_id,
                )
            )
        
        try:
            await record_task_event(
                session,
                event_type="executor_flow",
                task_id=task_id,
                user_id=user_id,
                # Важно: для групповых метрик фиксируем исходный чат задачи (group chat),
                # даже если кнопку нажали в ЛС.
                chat_id=getattr(task, "chat_id", None) or chat_id,
                status=new_status,
                source="executor_flow",
                button_done=True if flow_type == "submit" else None,
                payload={"flow_type": flow_type, "has_comment": False, "trigger_chat_id": chat_id},
                created_at=datetime.now().astimezone(),
            )
        except Exception:
            pass
    
    # Отправляем уведомление автору или редактируем сообщение в чате (умная сдача в чате)
    data = await state.get_data()
    selected_deadline = data.get("selected_deadline") if flow_type == "reschedule" else None
    edit_chat_id = data.get("smart_completion_chat_id")
    edit_message_id = data.get("smart_completion_message_id")
    
    if flow_type == "submit" and edit_chat_id is not None and edit_message_id is not None:
        dm_message_id = await send_author_notification(
            bot, task, flow_type, "", selected_deadline,
            edit_chat_id=edit_chat_id, edit_message_id=edit_message_id,
        )
        if dm_message_id is not None:
            async with get_session() as session:
                await session.execute(
                    update(Task)
                    .where(Task.task_id == task_id)
                    .values(
                        author_notification_group_chat_id=edit_chat_id,
                        author_notification_group_message_id=edit_message_id,
                        author_notification_dm_message_id=dm_message_id,
                    )
                )
        await state.clear()
        return
    
    asyncio.create_task(send_author_notification(bot, task, flow_type, "", selected_deadline))
    
    # Очищаем FSM
    await state.clear()
    
    # Обновляем список задач (редактируем существующее сообщение)
    is_private_chat = (chat_id == user_id)
    task_chat_id = getattr(task, "chat_id", None) if task else None

    # В личке: режим «все чаты» (-1) → выбранный чат → иначе чат сданной задачи → иначе текущий чат
    if is_private_chat and selected_chat_id == -1:
        tasks = await fetch_all_user_tasks_strict(
            user_id=user_id,
            assignee_username=executor_username,
            task_filter=filter,
            sort_dir=sort_dir,
        )
        header = get_text("tasks.list_assignee_header_all_chats")
        selected_for_keyboard = -1
    else:
        if is_private_chat:
            effective_chat_id = selected_chat_id or task_chat_id or chat_id
            selected_for_keyboard = selected_chat_id or (effective_chat_id if effective_chat_id != chat_id else None)
        else:
            effective_chat_id = chat_id
            selected_for_keyboard = selected_chat_id

        tasks = await fetch_user_tasks_strict(
            chat_id=effective_chat_id,
            user_id=user_id,
            assignee_username=executor_username,
            task_filter=filter,
            sort_dir=sort_dir,
            assignee_user_id=user_id,
        )
        header = await get_task_list_header(user_id, effective_chat_id, "assignee")
        if is_private_chat and selected_for_keyboard:
            chat_name = await get_chat_name(selected_for_keyboard)
            if chat_name:
                header = f"{header}\n📍 {chat_name}"

    filters_legend = get_text("tasks.list_filters_legend")
    request_sent_text = get_text("executor_flow.request_sent")

    if message_id:
        await safe_call(
            bot.edit_message_text,
            chat_id=chat_id,
            message_id=message_id,
            text=f"{request_sent_text}\n\n{header}\n\n{filters_legend}",
            reply_markup=get_tasks_keyboard(
                _enrich_tasks_with_group(tasks),
                owner_user_id=user_id,
                page=page,
                filter=filter,
                sort_dir=sort_dir,
                selected_chat_id=selected_for_keyboard,
                is_private_chat=is_private_chat,
            ),
            parse_mode="HTML",
        )
    else:
        await safe_call(
            bot.send_message,
            chat_id=chat_id,
            text=f"{request_sent_text}\n\n{header}\n\n{filters_legend}",
            reply_markup=get_tasks_keyboard(
                _enrich_tasks_with_group(tasks),
                owner_user_id=user_id,
                page=page,
                filter=filter,
                sort_dir=sort_dir,
                selected_chat_id=selected_for_keyboard,
                is_private_chat=is_private_chat,
            ),
            parse_mode="HTML",
        )


@router.callback_query(ExecutorFlowCallback.filter(F.action == "submit"))
async def handle_executor_submit(
    callback: CallbackQuery,
    callback_data: ExecutorFlowCallback,
    state: FSMContext,
):
    """Обработчик сдачи задачи исполнителем."""
    task_id = callback_data.task_id
    owner_user_id = callback_data.owner_user_id
    selected_chat_id = callback_data.selected_chat_id
    
    if not callback.from_user or callback.from_user.id != owner_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Проверяем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(
                callback.message.answer,
                get_text("callbacks.task_not_found"),
                parse_mode="HTML",
            )
            return
        
        if task.status != "active":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_not_active"),
                parse_mode="HTML",
            )
            return
        
        username = (callback.from_user.username or "").strip()
        if not validate_executor_access(task, callback.from_user.id, username):
            await safe_call(
                callback.message.answer,
                get_text("callbacks.not_task_assignee"),
                parse_mode="HTML",
            )
            return
    
    # Показываем промпт комментария (редактируем текущее сообщение)
    text = get_text("executor_flow.submit_comment_prompt").format(task=escape_html(task.task))
    await safe_call(
        callback.message.edit_text,
        text,
        reply_markup=get_comment_prompt_keyboard(task_id, callback.from_user.id, "submit"),
        parse_mode="HTML",
    )
    
    # Устанавливаем FSM state
    await state.set_state(ExecutorFlowStates.waiting_comment)
    await state.update_data(
        task_id=task_id,
        flow_type="submit",
        executor_user_id=callback.from_user.id,
        executor_username=callback.from_user.username or "",
        selected_chat_id=selected_chat_id,
        prompt_message_id=callback.message.message_id,  # ID сообщения для редактирования
        filter="current",
        sort_dir="desc",
        page=1,
    )
    
    # Запускаем таймер 10 минут
    asyncio.create_task(
        comment_timeout_handler(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            task_id=task_id,
            user_id=callback.from_user.id,
            flow_type="submit",
            state=state,
            selected_chat_id=selected_chat_id,
            message_id=callback.message.message_id,
            executor_username=callback.from_user.username or "",
        )
    )


@router.callback_query(ExecutorFlowCallback.filter(F.action == "reschedule"))
async def handle_executor_reschedule(
    callback: CallbackQuery,
    callback_data: ExecutorFlowCallback,
    state: FSMContext,
):
    """Обработчик запроса переноса дедлайна исполнителем."""
    task_id = callback_data.task_id
    owner_user_id = callback_data.owner_user_id
    selected_chat_id = callback_data.selected_chat_id
    
    if not callback.from_user or callback.from_user.id != owner_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Проверяем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(
                callback.message.answer,
                get_text("callbacks.task_not_found"),
                parse_mode="HTML",
            )
            return
        
        if task.status != "active":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_not_active"),
                parse_mode="HTML",
            )
            return
        
        username = (callback.from_user.username or "").strip()
        if not validate_executor_access(task, callback.from_user.id, username):
            await safe_call(
                callback.message.answer,
                get_text("callbacks.not_task_assignee"),
                parse_mode="HTML",
            )
            return
    
    # Показываем клавиатуру выбора дедлайна
    text = get_text("executor_flow.reschedule_deadline_prompt").format(task=escape_html(task.task))
    await safe_call(
        callback.message.edit_text,
        text,
        reply_markup=get_deadline_picker_keyboard(
            task_id, 
            callback.from_user.id, 
            "reschedule",
            selected_chat_id,
        ),
        parse_mode="HTML",
    )
    
    # Сохраняем selected_chat_id в FSM для сохранения контекста в личном чате
    await state.update_data(
        task_id=task_id,
        flow_type="reschedule",
        executor_user_id=callback.from_user.id,
        executor_username=callback.from_user.username or "",
        selected_chat_id=selected_chat_id,
    )


@router.callback_query(DeadlinePickerCallback.filter(F.action == "custom"))
async def handle_custom_deadline_request(
    callback: CallbackQuery,
    callback_data: DeadlinePickerCallback,
    state: FSMContext,
):
    """Обработчик нажатия кнопки 'Ввести своё' для кастомного дедлайна."""
    task_id = callback_data.task_id
    user_id = callback_data.user_id
    flow_type = callback_data.flow_type
    selected_chat_id = callback_data.selected_chat_id
    
    if not callback.from_user or callback.from_user.id != user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу для получения текущего дедлайна
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(
                callback.message.answer,
                get_text("callbacks.task_not_found"),
                parse_mode="HTML",
            )
            return
        
        current_deadline = task.expiration
    
    # Показываем промпт для ввода дедлайна
    text = get_text("executor_flow.custom_deadline_prompt")
    await safe_call(
        callback.message.edit_text,
        text,
        parse_mode="HTML",
    )
    
    # Устанавливаем FSM state
    await state.set_state(ExecutorFlowStates.waiting_custom_deadline)
    await state.update_data(
        task_id=task_id,
        flow_type=flow_type,
        user_id=user_id,
        selected_chat_id=selected_chat_id,
        current_deadline=current_deadline,
        prompt_message_id=callback.message.message_id,
    )
    
    logger.info(f"User {user_id} entered custom deadline mode for task {task_id}, flow_type={flow_type}")


@router.callback_query(DeadlinePickerCallback.filter(F.action == "back"))
async def handle_deadline_picker_back(
    callback: CallbackQuery,
    callback_data: DeadlinePickerCallback,
    state: FSMContext,
):
    """Обработчик кнопки 'Назад' в выборе дедлайна."""
    task_id = callback_data.task_id
    user_id = callback_data.user_id
    flow_type = callback_data.flow_type
    selected_chat_id = callback_data.selected_chat_id
    
    if not callback.from_user or callback.from_user.id != user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(
                callback.message.answer,
                get_text("callbacks.task_not_found"),
                parse_mode="HTML",
            )
            return
    
    # Определяем, к какому экрану возвращаемся в зависимости от flow_type
    if flow_type == "reschedule":
        # Возврат к клавиатуре действий исполнителя
        # Формируем детальный вид задачи
        info_lines = []
        if task.task:
            info_lines.append(
                get_text("tasks.task_details_task").format(task=escape_html(task.task))
            )
        if task.from_:
            info_lines.append(
                get_text("tasks.task_details_from").format(from_=escape_html(task.from_))
            )
        if task.expiration:
            info_lines.append(
                get_text("tasks.task_details_deadline").format(
                    date=task.expiration.replace(tzinfo=None).strftime("%d.%m")
                )
            )
        if task.priority and task.priority != "средний":
            info_lines.append(
                get_text("tasks.task_details_priority").format(priority=escape_html(task.priority))
            )
        
        text = get_text("tasks.task_confirm_close_title")
        if info_lines:
            text = text + "\n" + "\n".join(info_lines)
        
        keyboard = get_executor_actions_keyboard(
            task_id,
            user_id,
            filter="current",
            sort_dir="desc",
            page=1,
            selected_chat_id=selected_chat_id,
        )
    elif flow_type == "suggest":
        # Возврат к клавиатуре ответа автора на reschedule
        executor_user_id = task.flow_initiator_user_id or 0
        from bot.services.llm.router.helpers import format_assignees_display
        executor_mention = format_assignees_display(getattr(task, 'assignees', None))
        if not executor_mention:
            executor_mention = task.to_ if task.to_ else await get_user_mention(executor_user_id, task.chat_id)
        
        if task.requested_deadline and task.executor_comment:
            text_template = get_text("executor_flow.author_reschedule_notification_with_comment")
            text = text_template.format(
                executor=executor_mention,
                task=escape_html(task.task),
                deadline=task.requested_deadline.strftime("%d.%m %H:%M"),
                comment=escape_html(task.executor_comment),
            )
        elif task.requested_deadline:
            text_template = get_text("executor_flow.author_reschedule_notification")
            text = text_template.format(
                executor=executor_mention,
                task=escape_html(task.task),
                deadline=task.requested_deadline.strftime("%d.%m %H:%M"),
            )
        else:
            # Fallback если нет requested_deadline
            text = get_text("executor_flow.author_reschedule_notification").format(
                executor=executor_mention,
                task=escape_html(task.task),
                deadline="не указан",
            )
        
        keyboard = get_author_reschedule_response_keyboard(task_id, user_id, executor_user_id)
    elif flow_type == "change":
        # Возврат к клавиатуре ответа автора на cancel
        executor_user_id = task.flow_initiator_user_id or 0
        from bot.services.llm.router.helpers import format_assignees_display
        executor_mention = format_assignees_display(getattr(task, 'assignees', None))
        if not executor_mention:
            executor_mention = task.to_ if task.to_ else await get_user_mention(executor_user_id, task.chat_id)
        
        if task.executor_comment:
            text_template = get_text("executor_flow.author_cancel_notification_with_comment")
            text = text_template.format(
                executor=executor_mention,
                task=escape_html(task.task),
                comment=escape_html(task.executor_comment),
            )
        else:
            text_template = get_text("executor_flow.author_cancel_notification")
            text = text_template.format(
                executor=executor_mention,
                task=escape_html(task.task),
            )
        
        keyboard = get_author_cancel_response_keyboard(task_id, user_id, executor_user_id)
    else:
        # Неизвестный flow_type - ничего не делаем
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return
    
    # Редактируем текущее сообщение
    await safe_call(
        callback.message.edit_text,
        text,
        reply_markup=keyboard,
        parse_mode="HTML",
    )


@router.callback_query(DeadlinePickerCallback.filter((F.flow_type == "reschedule") & (F.action != "back") & (F.action != "custom")))
async def handle_deadline_selected(
    callback: CallbackQuery,
    callback_data: DeadlinePickerCallback,
    state: FSMContext,
):
    """Обработчик выбора дедлайна."""
    task_id = callback_data.task_id
    user_id = callback_data.user_id
    action = callback_data.action
    selected_chat_id = callback_data.selected_chat_id
    
    if not callback.from_user or callback.from_user.id != user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(
                callback.message.answer,
                get_text("callbacks.task_not_found"),
                parse_mode="HTML",
            )
            return
        
        if not task.expiration:
            current_deadline = datetime.now().astimezone()
        else:
            current_deadline = task.expiration
    
    # Вычисляем новый дедлайн
    new_deadline = calculate_new_deadline(current_deadline, action)
    
    # Показываем промпт комментария
    text = get_text("executor_flow.reschedule_comment_prompt").format(
        task=escape_html(task.task),
        deadline=new_deadline.strftime("%d.%m %H:%M"),
    )
    msg = await safe_call(
        callback.message.edit_text,
        text,
        reply_markup=get_comment_prompt_keyboard(task_id, user_id, "reschedule"),
        parse_mode="HTML",
    )
    
    # Устанавливаем FSM state
    await state.set_state(ExecutorFlowStates.waiting_comment)
    await state.update_data(
        task_id=task_id,
        flow_type="reschedule",
        executor_user_id=user_id,
        executor_username=callback.from_user.username or "",
        selected_deadline=new_deadline,
        selected_chat_id=selected_chat_id,
        prompt_message_id=msg.message_id if msg else callback.message.message_id,
        filter="current",
        sort_dir="desc",
        page=1,
    )
    
    # Запускаем таймер 10 минут
    asyncio.create_task(
        comment_timeout_handler(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            task_id=task_id,
            user_id=user_id,
            flow_type="reschedule",
            state=state,
            selected_chat_id=selected_chat_id,
            message_id=callback.message.message_id,
            executor_username=callback.from_user.username or "",
        )
    )


@router.callback_query(ExecutorFlowCallback.filter(F.action == "cancel"))
async def handle_executor_cancel(
    callback: CallbackQuery,
    callback_data: ExecutorFlowCallback,
    state: FSMContext,
):
    """Обработчик запроса отмены задачи исполнителем."""
    task_id = callback_data.task_id
    owner_user_id = callback_data.owner_user_id
    selected_chat_id = callback_data.selected_chat_id
    
    if not callback.from_user or callback.from_user.id != owner_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Проверяем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(
                callback.message.answer,
                get_text("callbacks.task_not_found"),
                parse_mode="HTML",
            )
            return
        
        if task.status != "active":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_not_active"),
                parse_mode="HTML",
            )
            return
        
        username = (callback.from_user.username or "").strip()
        if not validate_executor_access(task, callback.from_user.id, username):
            await safe_call(
                callback.message.answer,
                get_text("callbacks.not_task_assignee"),
                parse_mode="HTML",
            )
            return
    
    # Показываем промпт комментария (редактируем текущее сообщение)
    text = get_text("executor_flow.cancel_comment_prompt").format(task=escape_html(task.task))
    await safe_call(
        callback.message.edit_text,
        text,
        reply_markup=get_comment_prompt_keyboard(task_id, callback.from_user.id, "cancel"),
        parse_mode="HTML",
    )
    
    # Устанавливаем FSM state
    await state.set_state(ExecutorFlowStates.waiting_comment)
    await state.update_data(
        task_id=task_id,
        flow_type="cancel",
        executor_user_id=callback.from_user.id,
        executor_username=callback.from_user.username or "",
        selected_chat_id=selected_chat_id,
        prompt_message_id=callback.message.message_id,  # ID сообщения для редактирования
        filter="current",
        sort_dir="desc",
        page=1,
    )
    
    # Запускаем таймер 10 минут
    asyncio.create_task(
        comment_timeout_handler(
            bot=callback.bot,
            chat_id=callback.message.chat.id,
            task_id=task_id,
            user_id=callback.from_user.id,
            flow_type="cancel",
            state=state,
            selected_chat_id=selected_chat_id,
            message_id=callback.message.message_id,
            executor_username=callback.from_user.username or "",
        )
    )


@router.message(ExecutorFlowStates.waiting_comment)
async def handle_comment_received(message: Message, state: FSMContext):
    """Обработчик получения комментария от исполнителя."""
    if not message.from_user or not message.text:
        return
    
    data = await state.get_data()
    task_id = data.get("task_id")
    flow_type = data.get("flow_type")
    executor_user_id = data.get("executor_user_id")
    selected_deadline = data.get("selected_deadline")
    selected_chat_id = data.get("selected_chat_id")
    filter_val = data.get("filter", "current")
    sort_dir = data.get("sort_dir", "desc")
    page = data.get("page", 1)
    prompt_message_id = data.get("prompt_message_id")
    
    if not task_id or not flow_type or not executor_user_id:
        await state.clear()
        return
    
    if executor_user_id != message.from_user.id:
        return
    
    comment = message.text.strip()
    
    # Проверяем задачу и обновляем
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task or task.status != "active":
            await safe_call(
                message.answer,
                get_text("executor_flow.task_not_active"),
                parse_mode="HTML",
            )
            await state.clear()
            return
        
        # Определяем новый статус
        if flow_type == "submit":
            new_status = "done_waiting"
        elif flow_type == "reschedule":
            new_status = "deadline_waiting"
        elif flow_type == "cancel":
            new_status = "cancel_waiting"
        else:
            await state.clear()
            return
        
        # Обновляем задачу
        update_values = {
            "status": new_status,
            "executor_comment": comment,
            "flow_initiator_user_id": executor_user_id,
            "updated_at": datetime.now().astimezone(),
        }
        
        if flow_type == "reschedule" and selected_deadline:
            update_values["requested_deadline"] = selected_deadline
        
        await session.execute(
            update(Task).where(Task.task_id == task_id).values(**update_values)
        )
        
        try:
            await record_task_event(
                session,
                event_type="executor_flow",
                task_id=task_id,
                user_id=executor_user_id,
                # Важно: для групповых метрик фиксируем исходный чат задачи (group chat),
                # даже если кнопку нажали в ЛС.
                chat_id=getattr(task, "chat_id", None) or message.chat.id,
                status=new_status,
                source="executor_flow",
                button_done=True if flow_type == "submit" else None,
                payload={"flow_type": flow_type, "has_comment": True, "trigger_chat_id": message.chat.id},
                created_at=datetime.now().astimezone(),
            )
        except Exception:
            pass
    
    # Отправляем уведомление автору или редактируем сообщение в чате (умная сдача в чате)
    edit_chat_id = data.get("smart_completion_chat_id")
    edit_message_id = data.get("smart_completion_message_id")
    
    if flow_type == "submit" and edit_chat_id is not None and edit_message_id is not None:
        dm_message_id = await send_author_notification(
            message.bot, task, flow_type, comment, selected_deadline,
            edit_chat_id=edit_chat_id, edit_message_id=edit_message_id,
        )
        if dm_message_id is not None:
            async with get_session() as session:
                await session.execute(
                    update(Task)
                    .where(Task.task_id == task_id)
                    .values(
                        author_notification_group_chat_id=edit_chat_id,
                        author_notification_group_message_id=edit_message_id,
                        author_notification_dm_message_id=dm_message_id,
                    )
                )
        await state.clear()
        return
    
    asyncio.create_task(send_author_notification(message.bot, task, flow_type, comment, selected_deadline))
    
    # Очищаем FSM
    await state.clear()
    
    # Обновляем список задач
    is_private_chat = (message.chat.id == executor_user_id)
    task_chat_id = getattr(task, "chat_id", None) if task else None

    # В личке: режим «все чаты» (-1) → выбранный чат → иначе чат сданной задачи → иначе текущий чат
    if is_private_chat and selected_chat_id == -1:
        tasks = await fetch_all_user_tasks_strict(
            user_id=executor_user_id,
            assignee_username=message.from_user.username or "",
            task_filter=filter_val,
            sort_dir=sort_dir,
        )
        header = get_text("tasks.list_assignee_header_all_chats")
        selected_for_keyboard = -1
    else:
        if is_private_chat:
            effective_chat_id = selected_chat_id or task_chat_id or message.chat.id
            selected_for_keyboard = selected_chat_id or (effective_chat_id if effective_chat_id != message.chat.id else None)
        else:
            effective_chat_id = message.chat.id
            selected_for_keyboard = selected_chat_id

        username = message.from_user.username or ""
        tasks = await fetch_user_tasks_strict(
            chat_id=effective_chat_id,
            user_id=executor_user_id,
            assignee_username=username,
            task_filter=filter_val,
            sort_dir=sort_dir,
            assignee_user_id=executor_user_id,
        )
        header = await get_task_list_header(executor_user_id, effective_chat_id, "assignee")
        if is_private_chat and selected_for_keyboard:
            chat_name = await get_chat_name(selected_for_keyboard)
            if chat_name:
                header = f"{header}\n📍 {chat_name}"

    filters_legend = get_text("tasks.list_filters_legend")
    request_sent_text = get_text("executor_flow.request_sent")

    if prompt_message_id:
        await safe_call(
            message.bot.edit_message_text,
            chat_id=message.chat.id,
            message_id=prompt_message_id,
            text=f"{request_sent_text}\n\n{header}\n\n{filters_legend}",
            reply_markup=get_tasks_keyboard(
                _enrich_tasks_with_group(tasks),
                owner_user_id=executor_user_id,
                page=page,
                filter=filter_val,
                sort_dir=sort_dir,
                selected_chat_id=selected_for_keyboard,
                is_private_chat=is_private_chat,
            ),
            parse_mode="HTML",
        )
    else:
        await safe_call(
            message.answer,
            f"{request_sent_text}\n\n{header}\n\n{filters_legend}",
            reply_markup=get_tasks_keyboard(
                _enrich_tasks_with_group(tasks),
                owner_user_id=executor_user_id,
                page=page,
                filter=filter_val,
                sort_dir=sort_dir,
                selected_chat_id=selected_for_keyboard,
                is_private_chat=is_private_chat,
            ),
            parse_mode="HTML",
        )


@router.message(ExecutorFlowStates.waiting_rework_changes)
async def handle_rework_changes_received(message: Message, state: FSMContext):
    """Обработчик получения изменений от автора для доработки задачи."""
    if not message.from_user or not message.text:
        return
    
    data = await state.get_data()
    task_id = data.get("task_id")
    executor_user_id = data.get("executor_user_id")
    original_task_text = data.get("original_task_text", "")
    
    if not task_id or not executor_user_id:
        await state.clear()
        return
    
    rework_changes = message.text.strip()
    
    # Обновляем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(
                message.answer,
                get_text("callbacks.task_not_found"),
                parse_mode="HTML",
            )
            await state.clear()
            return
        
        # Формируем новый текст задачи: добавляем изменения к исходному тексту
        updated_task_text = f"{original_task_text}\n\n📝 Изменения от автора:\n{rework_changes}"
        
        # Переводим задачу обратно в active
        await session.execute(
            update(Task)
            .where(Task.task_id == task_id)
            .values(
                status="active",
                task=updated_task_text,
                executor_comment=None,
                flow_initiator_user_id=None,
                completed_assignees=None,  # Очищаем при доработке
            )
        )
        
        try:
            await record_task_event(
                session,
                event_type="author_rework_changes",
                task_id=task_id,
                user_id=message.from_user.id,
                chat_id=message.chat.id,
                status="active",
                source="executor_flow",
                payload={"changes": rework_changes},
                created_at=datetime.now().astimezone(),
            )
        except Exception:
            pass
    
    # Отправляем уведомление исполнителю с изменениями
    if executor_user_id:
        # Получаем author_mention
        author_mention = task.from_ if task.from_ else await get_user_mention(task.user, task.chat_id)
        try:
            asyncio.create_task(notify_executor(
                message.bot,
                executor_user_id,
                "rework",
                task,
                task_text=original_task_text,
                author_mention=author_mention,
                rework_changes=rework_changes
            ))
            logger.info(f"Sent rework notification with changes to executor {executor_user_id}")
        except Exception as e:
            logger.warning(f"Failed to send rework notification to executor {executor_user_id}: {e}")
    
    # Очищаем FSM
    await state.clear()
    
    # Подтверждаем автору
    await safe_call(
        message.answer,
        get_text("executor_flow.author_rework_changes_sent"),
        parse_mode="HTML",
    )


@router.callback_query(ActionCallback.filter(F.action == "send_without_comment"))
async def handle_send_without_comment(
    callback: CallbackQuery,
    callback_data: ActionCallback,
    state: FSMContext,
):
    """Обработчик отправки без комментария."""
    if not callback.from_user or not callback_data.value:
        await safe_call(callback.answer)
        return
    
    # Парсим value: "task_id|user_id|flow_type"
    try:
        parts = callback_data.value.split("|")
        task_id = int(parts[0])
        user_id = int(parts[1])
        flow_type = parts[2]
    except (ValueError, IndexError):
        await safe_call(callback.answer, get_text("callbacks.invalid_data"), show_alert=True)
        return
    
    if callback.from_user.id != user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Получаем данные из FSM
    data = await state.get_data()
    selected_chat_id = data.get("selected_chat_id")
    filter_val = data.get("filter", "current")
    sort_dir = data.get("sort_dir", "desc")
    page = data.get("page", 1)
    prompt_message_id = data.get("prompt_message_id")
    executor_username = data.get("executor_username", "")
    
    # Используем внутреннюю функцию
    await handle_send_without_comment_internal(
        bot=callback.bot,
        chat_id=callback.message.chat.id,
        task_id=task_id,
        user_id=user_id,
        flow_type=flow_type,
        state=state,
        filter=filter_val,
        sort_dir=sort_dir,
        page=page,
        selected_chat_id=selected_chat_id,
        message_id=prompt_message_id or callback.message.message_id,
        executor_username=executor_username,
    )


# =============================================================================
# ОБРАБОТЧИКИ ОТВЕТОВ АВТОРА НА ЗАПРОСЫ ИСПОЛНИТЕЛЯ
# =============================================================================


async def _accept_task_internal(
    bot,
    task_id: int,
    author_user_id: int,
    executor_user_id: int,
    message: Message,
    is_callback: bool = False,
    callback_message: Optional[Message] = None,
) -> None:
    """Внутренняя функция для принятия сдачи задачи автором.
    
    Args:
        bot: экземпляр бота
        task_id: ID задачи
        author_user_id: ID автора задачи
        executor_user_id: ID исполнителя, который сдал задачу
        message: сообщение из роутера (для отправки ответа в групповой чат)
        is_callback: True если вызывается из callback (для редактирования сообщения в ЛС)
        callback_message: сообщение из callback (для редактирования в ЛС)
    """
    # Загружаем задачу и проверяем статус
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            if is_callback and callback_message:
                await safe_call(callback_message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.user != author_user_id:
            if is_callback and callback_message:
                await safe_call(callback_message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        if task.status != "done_waiting":
            if is_callback and callback_message:
                await safe_call(
                    callback_message.answer,
                    get_text("executor_flow.task_status_changed"),
                    parse_mode="HTML",
                )
            return
        
        # Логика для множественных адресатов
        assignees = task.assignees or []
        completed_assignees = task.completed_assignees or []
        
        # Получаем username исполнителя из assignees
        executor_username = None
        for assignee in assignees:
            if assignee.get("user_id") == executor_user_id:
                executor_username = assignee.get("username")
                break
        
        # Если не нашли по user_id, ищем в базе
        if not executor_username and executor_user_id:
            user_row = await session.execute(
                select(User_group.username)
                .where(User_group.tg_user_id == executor_user_id)
                .where(User_group.chat_id == task.chat_id)
                .limit(1)
            )
            user_data = user_row.scalars().first()
            if user_data:
                executor_username = user_data
        
        # Проверяем, не сдавал ли уже этот адресат
        from .helpers import is_assignee_completed, get_assignee_identifier
        if not is_assignee_completed(completed_assignees, executor_user_id, executor_username):
            # Добавляем в список сдавших
            completed_assignees.append(get_assignee_identifier(executor_user_id, executor_username))
        
        # Определяем, все ли адресаты сдали задачу
        total_assignees = len(assignees) if assignees else 1  # Минимум 1 для legacy-задач
        completed_count = len(completed_assignees)
        all_completed = completed_count >= total_assignees
        
        if all_completed:
            # Все сдали - закрываем задачу
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    status="done",
                    updated_at=datetime.now().astimezone(),
                    executor_comment=None,
                    flow_initiator_user_id=None,
                    completed_assignees=None,  # Очищаем после завершения
                )
            )
            
            try:
                await record_task_event(
                    session,
                    event_type="author_response",
                    task_id=task_id,
                    user_id=author_user_id,
                    chat_id=task.chat_id,
                    status="done",
                    source="executor_flow",
                    payload={
                        "action": "confirm_all",
                        "executor_user_id": executor_user_id,
                        "completed_count": completed_count,
                        "total_assignees": total_assignees,
                    },
                    created_at=datetime.now().astimezone(),
                )
            except Exception:
                pass
            
            # Дублируем событие для метрик дашборда
            try:
                await record_task_event(
                    session,
                    event_type="status_changed",
                    task_id=task_id,
                    user_id=author_user_id,
                    chat_id=task.chat_id,
                    status="done",
                    source="executor_flow",
                    payload={"action": "task_completed_via_author_confirm"},
                    created_at=datetime.now().astimezone(),
                )
            except Exception:
                pass
            
            # Уведомляем исполнителя
            if executor_user_id:
                author_mention = task.from_ if task.from_ else await get_user_mention(task.user, task.chat_id)
                asyncio.create_task(notify_executor(
                    bot, 
                    executor_user_id, 
                    "accepted", 
                    task,
                    task_text=task.task,
                    author_mention=author_mention
                ))
            
            # Сообщение автору
            if is_callback and callback_message:
                current_text = callback_message.text or callback_message.html_text or ""
                new_text = f"{current_text}\n\n{get_text('executor_flow.author_confirmed')}"
                await safe_call(callback_message.edit_text, new_text, parse_mode="HTML")
                # Умная сдача в чате: синхронизируем второе сообщение (группа/ЛС) и сбрасываем привязки
                if (getattr(task, "author_notification_group_chat_id", None) is not None
                        and getattr(task, "author_notification_group_message_id", None) is not None
                        and getattr(task, "author_notification_dm_message_id", None) is not None):
                    other_chat = task.author_notification_group_chat_id if callback_message.chat.id == author_user_id else author_user_id
                    other_msg_id = task.author_notification_group_message_id if callback_message.chat.id == author_user_id else task.author_notification_dm_message_id
                    await safe_call(
                        bot.edit_message_text,
                        chat_id=other_chat,
                        message_id=other_msg_id,
                        text=new_text,
                        parse_mode="HTML",
                    )
                    await session.execute(
                        update(Task).where(Task.task_id == task_id).values(
                            author_notification_group_chat_id=None,
                            author_notification_group_message_id=None,
                            author_notification_dm_message_id=None,
                        )
                    )
            elif message:
                author_notification_message_id = None
                author_notification_text = None
                try:
                    async with get_session() as sess:
                        row = await sess.execute(select(Task).where(Task.task_id == task_id))
                        current_task = row.scalars().first()
                        if current_task:
                            for notif_data in reversed(current_task.trigger_and_answer or []):
                                if (isinstance(notif_data, dict) and "flow_type" in notif_data
                                        and notif_data.get("flow_type") == "submit"
                                        and notif_data.get("executor_user_id") == (executor_user_id or 0)):
                                    author_notification_message_id = notif_data.get("author_notification_message_id")
                                    author_notification_text = notif_data.get("author_notification_text")
                                    if author_notification_message_id:
                                        break
                except Exception as e:
                    logger.warning(f"_accept_task_internal: failed to find notification message_id: {e}")
                if author_notification_message_id and author_notification_text:
                    try:
                        updated_text = f"{author_notification_text}\n\n{get_text('executor_flow.author_confirmed')}"
                        await safe_call(
                            bot.edit_message_text,
                            chat_id=author_user_id,
                            message_id=author_notification_message_id,
                            text=updated_text,
                            parse_mode="HTML",
                        )
                        logger.info(f"_accept_task_internal: updated notification message in DM for author {author_user_id}")
                    except Exception as e:
                        logger.warning(f"_accept_task_internal: failed to update notification message in DM: {e}")
                from bot.services.messaging.messages_store import answer_and_record
                full_text = f"{author_notification_text}\n\n{get_text('executor_flow.author_confirmed')}" if author_notification_text else get_text("executor_flow.author_confirmed")
                await answer_and_record(message, full_text, parse_mode="HTML")
        else:
            # Частичная сдача - оставляем в done_waiting для следующих адресатов
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    executor_comment=None,
                    flow_initiator_user_id=None,
                    completed_assignees=completed_assignees,
                )
            )
            
            try:
                await record_task_event(
                    session,
                    event_type="author_response",
                    task_id=task_id,
                    user_id=author_user_id,
                    chat_id=task.chat_id,
                    status="done_waiting",
                    source="executor_flow",
                    payload={
                        "action": "confirm_partial",
                        "executor_user_id": executor_user_id,
                        "completed_count": completed_count,
                        "total_assignees": total_assignees,
                    },
                    created_at=datetime.now().astimezone(),
                )
            except Exception:
                pass
            
            # Уведомляем исполнителя
            if executor_user_id:
                author_mention = task.from_ if task.from_ else await get_user_mention(task.user, task.chat_id)
                asyncio.create_task(notify_executor(
                    bot, 
                    executor_user_id, 
                    "accepted", 
                    task,
                    task_text=task.task,
                    author_mention=author_mention
                ))
            
            # Частичная сдача — сообщение автору
            confirmation_text_partial = get_text("executor_flow.author_confirmed_partial").format(
                completed=completed_count,
                total=total_assignees,
            )
            if is_callback and callback_message:
                current_text = callback_message.text or callback_message.html_text or ""
                new_text = f"{current_text}\n\n{confirmation_text_partial}"
                await safe_call(callback_message.edit_text, new_text, parse_mode="HTML")
                if (getattr(task, "author_notification_group_chat_id", None) is not None
                        and getattr(task, "author_notification_group_message_id", None) is not None
                        and getattr(task, "author_notification_dm_message_id", None) is not None):
                    other_chat = task.author_notification_group_chat_id if callback_message.chat.id == author_user_id else author_user_id
                    other_msg_id = task.author_notification_group_message_id if callback_message.chat.id == author_user_id else task.author_notification_dm_message_id
                    await safe_call(
                        bot.edit_message_text,
                        chat_id=other_chat,
                        message_id=other_msg_id,
                        text=new_text,
                        parse_mode="HTML",
                    )
                    await session.execute(
                        update(Task).where(Task.task_id == task_id).values(
                            author_notification_group_chat_id=None,
                            author_notification_group_message_id=None,
                            author_notification_dm_message_id=None,
                        )
                    )
            elif message:
                author_notification_message_id = None
                author_notification_text = None
                try:
                    async with get_session() as sess:
                        row = await sess.execute(select(Task).where(Task.task_id == task_id))
                        current_task = row.scalars().first()
                        if current_task:
                            for notif_data in reversed(current_task.trigger_and_answer or []):
                                if (isinstance(notif_data, dict) and "flow_type" in notif_data
                                        and notif_data.get("flow_type") == "submit"
                                        and notif_data.get("executor_user_id") == (executor_user_id or 0)):
                                    author_notification_message_id = notif_data.get("author_notification_message_id")
                                    author_notification_text = notif_data.get("author_notification_text")
                                    if author_notification_message_id:
                                        break
                except Exception as e:
                    logger.warning(f"_accept_task_internal: failed to find notification message_id: {e}")
                if author_notification_message_id and author_notification_text:
                    try:
                        updated_text = f"{author_notification_text}\n\n{confirmation_text_partial}"
                        await safe_call(
                            bot.edit_message_text,
                            chat_id=author_user_id,
                            message_id=author_notification_message_id,
                            text=updated_text,
                            parse_mode="HTML",
                        )
                        logger.info(f"_accept_task_internal: updated notification message in DM for author {author_user_id}")
                    except Exception as e:
                        logger.warning(f"_accept_task_internal: failed to update notification message in DM: {e}")
                from bot.services.messaging.messages_store import answer_and_record
                full_text = f"{author_notification_text}\n\n{confirmation_text_partial}" if author_notification_text else confirmation_text_partial
                await answer_and_record(message, full_text, parse_mode="HTML")


@router.callback_query(AuthorResponseCallback.filter(F.action == "confirm"))
async def handle_author_confirm(
    callback: CallbackQuery,
    callback_data: AuthorResponseCallback,
):
    """Обработчик принятия сдачи задачи автором (кнопка в ЛС или в группе)."""
    task_id = callback_data.task_id
    author_user_id = callback_data.author_user_id
    executor_user_id = callback_data.executor_user_id
    
    if not callback.from_user or callback.from_user.id != author_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    await _accept_task_internal(
        bot=callback.bot,
        task_id=task_id,
        author_user_id=author_user_id,
        executor_user_id=executor_user_id,
        message=None,
        is_callback=True,
        callback_message=callback.message,
    )


@router.callback_query(AuthorResponseCallback.filter(F.action == "rework"))
async def handle_author_rework(
    callback: CallbackQuery,
    callback_data: AuthorResponseCallback,
    state: FSMContext,
):
    """Обработчик запроса доработки от автора."""
    task_id = callback_data.task_id
    author_user_id = callback_data.author_user_id
    executor_user_id = callback_data.executor_user_id
    
    if not callback.from_user or callback.from_user.id != author_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу и проверяем статус
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.user != author_user_id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        if task.status != "done_waiting":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_status_changed"),
                parse_mode="HTML",
            )
            return
        
        # Обновляем задачу - переводим в changing
        new_status = f"changing:{author_user_id}"
        await session.execute(
            update(Task)
            .where(Task.task_id == task_id)
            .values(
                status=new_status,
                executor_comment=None,
                flow_initiator_user_id=None,
                completed_assignees=None,  # Очищаем при доработке
            )
        )
        
        try:
            await record_task_event(
                session,
                event_type="author_response",
                task_id=task_id,
                user_id=author_user_id,
                chat_id=task.chat_id,
                status=new_status,
                source="executor_flow",
                payload={"action": "rework", "executor_user_id": executor_user_id},
                created_at=datetime.now().astimezone(),
            )
        except Exception:
            pass
        
        # Сохраняем данные в FSM для последующего обработчика
        await state.update_data(
            task_id=task_id,
            executor_user_id=executor_user_id,
            original_task_text=task.task,
        )
        await state.set_state(ExecutorFlowStates.waiting_rework_changes)
    
    # Обновляем сообщение автора и запрашиваем изменения
    rework_text = get_text("executor_flow.author_rework_prompt").format(task=escape_html(task.task))
    await safe_call(
        callback.message.edit_text,
        rework_text,
        parse_mode="HTML",
    )
    # Синхронизируем второе сообщение (в группе или в личке) и сбрасываем привязки
    if (getattr(task, "author_notification_group_chat_id", None) is not None
            and getattr(task, "author_notification_group_message_id", None) is not None
            and getattr(task, "author_notification_dm_message_id", None) is not None):
        other_chat = task.author_notification_group_chat_id if callback.message.chat.id == author_user_id else author_user_id
        other_msg_id = task.author_notification_group_message_id if callback.message.chat.id == author_user_id else task.author_notification_dm_message_id
        await safe_call(
            callback.bot.edit_message_text,
            chat_id=other_chat,
            message_id=other_msg_id,
            text=rework_text,
            parse_mode="HTML",
        )
        async with get_session() as session:
            await session.execute(
                update(Task).where(Task.task_id == task_id).values(
                    author_notification_group_chat_id=None,
                    author_notification_group_message_id=None,
                    author_notification_dm_message_id=None,
                )
            )


@router.callback_query(AuthorResponseCallback.filter(F.action == "accept"))
async def handle_author_accept_deadline(
    callback: CallbackQuery,
    callback_data: AuthorResponseCallback,
):
    """Обработчик принятия переноса дедлайна автором."""
    task_id = callback_data.task_id
    author_user_id = callback_data.author_user_id
    executor_user_id = callback_data.executor_user_id
    
    if not callback.from_user or callback.from_user.id != author_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу и проверяем статус
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.user != author_user_id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        if task.status != "deadline_waiting":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_status_changed"),
                parse_mode="HTML",
            )
            return
        
        # Обновляем задачу
        await session.execute(
            update(Task)
            .where(Task.task_id == task_id)
            .values(
                status="active",
                expiration=task.requested_deadline,
                requested_deadline=None,
                executor_comment=None,
                flow_initiator_user_id=None,
            )
        )
        
        try:
            await record_task_event(
                session,
                event_type="author_response",
                task_id=task_id,
                user_id=author_user_id,
                chat_id=task.chat_id,
                status="active",
                source="executor_flow",
                payload={"action": "accept_deadline", "executor_user_id": executor_user_id},
                created_at=datetime.now().astimezone(),
            )
        except Exception:
            pass
    
    # Уведомляем исполнителя
    if executor_user_id:
        # Получаем author_mention
        author_mention = task.from_ if task.from_ else await get_user_mention(task.user, task.chat_id)
        asyncio.create_task(notify_executor(
            callback.bot, 
            executor_user_id, 
            "deadline_accepted", 
            task,
            task_text=task.task,
            author_mention=author_mention
        ))
    
    # Обновляем сообщение
    await safe_call(
        callback.message.edit_text,
        get_text("executor_flow.author_accepted_deadline"),
        parse_mode="HTML",
    )


@router.callback_query(AuthorResponseCallback.filter(F.action == "reject"))
async def handle_author_reject_deadline(
    callback: CallbackQuery,
    callback_data: AuthorResponseCallback,
):
    """Обработчик отклонения переноса дедлайна автором."""
    task_id = callback_data.task_id
    author_user_id = callback_data.author_user_id
    executor_user_id = callback_data.executor_user_id
    
    if not callback.from_user or callback.from_user.id != author_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу и проверяем статус
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.user != author_user_id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        if task.status != "deadline_waiting":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_status_changed"),
                parse_mode="HTML",
            )
            return
        
        # Обновляем задачу
        await session.execute(
            update(Task)
            .where(Task.task_id == task_id)
            .values(
                status="active",
                requested_deadline=None,
                executor_comment=None,
                flow_initiator_user_id=None,
            )
        )
        
        try:
            await record_task_event(
                session,
                event_type="author_response",
                task_id=task_id,
                user_id=author_user_id,
                chat_id=task.chat_id,
                status="active",
                source="executor_flow",
                payload={"action": "reject_deadline", "executor_user_id": executor_user_id},
                created_at=datetime.now().astimezone(),
            )
        except Exception:
            pass
    
    # Уведомляем исполнителя
    if executor_user_id:
        # Получаем author_mention
        author_mention = task.from_ if task.from_ else await get_user_mention(task.user, task.chat_id)
        asyncio.create_task(notify_executor(
            callback.bot, 
            executor_user_id, 
            "deadline_rejected", 
            task,
            task_text=task.task,
            author_mention=author_mention
        ))
    
    # Обновляем сообщение
    await safe_call(
        callback.message.edit_text,
        get_text("executor_flow.author_rejected_deadline"),
        parse_mode="HTML",
    )


@router.callback_query(AuthorResponseCallback.filter(F.action == "suggest"))
async def handle_author_suggest_deadline(
    callback: CallbackQuery,
    callback_data: AuthorResponseCallback,
):
    """Обработчик предложения альтернативного дедлайна автором."""
    task_id = callback_data.task_id
    author_user_id = callback_data.author_user_id
    
    if not callback.from_user or callback.from_user.id != author_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу для проверки
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.user != author_user_id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        if task.status != "deadline_waiting":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_status_changed"),
                parse_mode="HTML",
            )
            return
    
    # Показываем клавиатуру выбора дедлайна
    text = get_text("executor_flow.author_suggest_deadline_prompt").format(task=escape_html(task.task))
    await safe_call(
        callback.message.edit_text,
        text,
        reply_markup=get_deadline_picker_keyboard(task_id, author_user_id, "suggest"),
        parse_mode="HTML",
    )


@router.callback_query(DeadlinePickerCallback.filter((F.flow_type == "suggest") & (F.action != "back") & (F.action != "custom")))
async def handle_author_suggested_deadline(
    callback: CallbackQuery,
    callback_data: DeadlinePickerCallback,
):
    """Обработчик выбора предложенного дедлайна автором."""
    task_id = callback_data.task_id
    user_id = callback_data.user_id
    action = callback_data.action
    
    if not callback.from_user or callback.from_user.id != user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.user != user_id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        if task.status != "deadline_waiting":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_status_changed"),
                parse_mode="HTML",
            )
            return
        
        # Вычисляем новый дедлайн
        if task.expiration:
            current_deadline = task.expiration
        else:
            current_deadline = datetime.now().astimezone()
        
        new_deadline = calculate_new_deadline(current_deadline, action)
        
        # Получаем ID исполнителя
        executor_user_id = task.flow_initiator_user_id
        
        # Обновляем задачу
        await session.execute(
            update(Task)
            .where(Task.task_id == task_id)
            .values(
                status="active",
                expiration=new_deadline,
                requested_deadline=None,
                executor_comment=None,
                flow_initiator_user_id=None,
            )
        )
        
        try:
            await record_task_event(
                session,
                event_type="author_response",
                task_id=task_id,
                user_id=user_id,
                chat_id=task.chat_id,
                status="active",
                source="executor_flow",
                payload={
                    "action": "suggest_deadline",
                    "executor_user_id": executor_user_id,
                    "new_deadline": new_deadline.isoformat(),
                },
                created_at=datetime.now().astimezone(),
            )
        except Exception:
            pass
    
    # Уведомляем исполнителя
    if executor_user_id:
        # Получаем author_mention
        author_mention = task.from_ if task.from_ else await get_user_mention(task.user, task.chat_id)
        
        # Получаем человекочитаемое смещение (используем русский язык по умолчанию)
        offset_labels = get_deadline_offset_labels()
        offset_label = offset_labels.get(action, "")
        
        asyncio.create_task(notify_executor(
            callback.bot, 
            executor_user_id, 
            "deadline_suggested", 
            task,
            new_deadline,
            task_text=task.task,
            author_mention=author_mention,
            deadline_offset=offset_label,
        ))
    
    # Обновляем сообщение
    offset_labels = get_deadline_offset_labels()
    await safe_call(
        callback.message.edit_text,
        get_text("executor_flow.author_suggested_deadline").format(
            deadline=new_deadline.strftime("%d.%m %H:%M"),
            offset=offset_labels.get(action, ""),
        ),
        parse_mode="HTML",
    )


@router.callback_query(AuthorResponseCallback.filter(F.action == "change_deadline"))
async def handle_cancel_change_deadline(
    callback: CallbackQuery,
    callback_data: AuthorResponseCallback,
):
    """Обработчик изменения дедлайна при запросе отмены."""
    task_id = callback_data.task_id
    author_user_id = callback_data.author_user_id
    
    if not callback.from_user or callback.from_user.id != author_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.user != author_user_id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        if task.status != "cancel_waiting":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_status_changed"),
                parse_mode="HTML",
            )
            return
    
    # Показываем клавиатуру выбора дедлайна
    text = get_text("executor_flow.author_change_deadline_prompt").format(task=escape_html(task.task))
    await safe_call(
        callback.message.edit_text,
        text,
        reply_markup=get_deadline_picker_keyboard(task_id, author_user_id, "change"),
        parse_mode="HTML",
    )


@router.callback_query(DeadlinePickerCallback.filter((F.flow_type == "change") & (F.action != "back") & (F.action != "custom")))
async def handle_cancel_deadline_selected(
    callback: CallbackQuery,
    callback_data: DeadlinePickerCallback,
):
    """Обработчик выбора нового дедлайна при отмене."""
    task_id = callback_data.task_id
    user_id = callback_data.user_id
    action = callback_data.action
    
    if not callback.from_user or callback.from_user.id != user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.user != user_id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        if task.status != "cancel_waiting":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_status_changed"),
                parse_mode="HTML",
            )
            return
        
        # Вычисляем новый дедлайн
        if task.expiration:
            current_deadline = task.expiration
        else:
            current_deadline = datetime.now().astimezone()
        
        new_deadline = calculate_new_deadline(current_deadline, action)
        
        # Получаем ID исполнителя
        executor_user_id = task.flow_initiator_user_id
        
        # Обновляем задачу
        await session.execute(
            update(Task)
            .where(Task.task_id == task_id)
            .values(
                status="active",
                expiration=new_deadline,
                executor_comment=None,
                flow_initiator_user_id=None,
            )
        )
        
        try:
            await record_task_event(
                session,
                event_type="author_response",
                task_id=task_id,
                user_id=user_id,
                chat_id=task.chat_id,
                status="active",
                source="executor_flow",
                payload={
                    "action": "change_deadline",
                    "executor_user_id": executor_user_id,
                    "new_deadline": new_deadline.isoformat(),
                },
                created_at=datetime.now().astimezone(),
            )
        except Exception:
            pass
    
    # Уведомляем исполнителя
    if executor_user_id:
        # Получаем author_mention
        author_mention = task.from_ if task.from_ else await get_user_mention(task.user, task.chat_id)
        
        # Получаем человекочитаемое смещение (используем русский язык по умолчанию)
        offset_labels = get_deadline_offset_labels()
        offset_label = offset_labels.get(action, "")
        
        asyncio.create_task(notify_executor(
            callback.bot, 
            executor_user_id, 
            "deadline_suggested", 
            task,
            new_deadline,
            task_text=task.task,
            author_mention=author_mention,
            deadline_offset=offset_label,
        ))
    
    # Обновляем сообщение
    offset_labels = get_deadline_offset_labels()
    await safe_call(
        callback.message.edit_text,
        get_text("executor_flow.author_changed_deadline").format(
            deadline=new_deadline.strftime("%d.%m %H:%M"),
            offset=offset_labels.get(action, ""),
        ),
        parse_mode="HTML",
    )


@router.message(ExecutorFlowStates.waiting_custom_deadline)
async def handle_custom_deadline_message(message: Message, state: FSMContext):
    """Обработчик получения кастомного дедлайна от пользователя."""
    if not message.from_user or not message.text:
        return
    
    data = await state.get_data()
    task_id = data.get("task_id")
    flow_type = data.get("flow_type")
    user_id = data.get("user_id")
    selected_chat_id = data.get("selected_chat_id")
    current_deadline = data.get("current_deadline")
    prompt_message_id = data.get("prompt_message_id")
    
    if not task_id or not flow_type or not user_id:
        await state.clear()
        return
    
    if user_id != message.from_user.id:
        return
    
    user_input = message.text.strip()
    
    # Парсим дедлайн через LLM
    logger.info(f"Parsing custom deadline: user_input={user_input!r}, task_id={task_id}")
    result = await parse_custom_deadline(user_input, current_deadline)
    
    if not result.success:
        # Показываем ошибку и просим повторить
        error_text = get_text("executor_flow.custom_deadline_error").format(
            error=result.error_message or "Не удалось распознать дату"
        )
        
        # Создаем inline keyboard с кнопкой "Назад"
        from aiogram.utils.keyboard import InlineKeyboardBuilder
        builder = InlineKeyboardBuilder()
        builder.button(
            text=get_text("executor_flow.custom_deadline_back"),
            callback_data=DeadlinePickerCallback(
                action="back",
                task_id=task_id,
                user_id=user_id,
                flow_type=flow_type,
                selected_chat_id=selected_chat_id,
            ).pack(),
        )
        
        if prompt_message_id:
            await safe_call(
                message.bot.edit_message_text,
                chat_id=message.chat.id,
                message_id=prompt_message_id,
                text=error_text,
                reply_markup=builder.as_markup(),
                parse_mode="HTML",
            )
        else:
            await safe_call(
                message.answer,
                error_text,
                reply_markup=builder.as_markup(),
                parse_mode="HTML",
            )
        
        logger.info(f"Custom deadline parse failed for task {task_id}: {result.error_message}")
        # Остаёмся в том же состоянии для повторной попытки
        return
    
    # Успешно распарсили дедлайн
    new_deadline = result.deadline
    logger.info(f"Custom deadline parsed successfully for task {task_id}: {new_deadline}")
    
    # Очищаем FSM
    await state.clear()
    
    # Теперь продолжаем флоу в зависимости от flow_type
    if flow_type == "reschedule":
        # Исполнитель выбрал дедлайн - показываем промпт комментария
        async with get_session() as session:
            row = await session.execute(select(Task).where(Task.task_id == task_id))
            task = row.scalars().first()
            
            if not task:
                await safe_call(
                    message.answer,
                    get_text("callbacks.task_not_found"),
                    parse_mode="HTML",
                )
                return
        
        # Вычисляем смещение дедлайна для использования в FSM state
        offset = format_deadline_offset(current_deadline, new_deadline) if current_deadline else None
        
        text = get_text("executor_flow.reschedule_comment_prompt").format(
            task=escape_html(task.task),
            deadline=new_deadline.strftime("%d.%m %H:%M"),
        )
        
        msg = await safe_call(
            message.answer,
            text,
            reply_markup=get_comment_prompt_keyboard(task_id, user_id, "reschedule"),
            parse_mode="HTML",
        )
        
        # Устанавливаем FSM state для ожидания комментария
        await state.set_state(ExecutorFlowStates.waiting_comment)
        await state.update_data(
            task_id=task_id,
            flow_type="reschedule",
            executor_user_id=user_id,
            executor_username=message.from_user.username or "",
            selected_deadline=new_deadline,
            selected_chat_id=selected_chat_id,
            prompt_message_id=msg.message_id if msg else None,
            filter="current",
            sort_dir="desc",
            page=1,
            deadline_offset=offset,
        )
        
        # Запускаем таймер 10 минут
        asyncio.create_task(
            comment_timeout_handler(
                bot=message.bot,
                chat_id=message.chat.id,
                task_id=task_id,
                user_id=user_id,
                flow_type="reschedule",
                state=state,
                selected_chat_id=selected_chat_id,
                message_id=msg.message_id if msg else None,
                executor_username=message.from_user.username or "",
            )
        )
    
    elif flow_type == "suggest":
        # Автор предлагает альтернативный дедлайн - сразу обновляем задачу
        async with get_session() as session:
            row = await session.execute(select(Task).where(Task.task_id == task_id))
            task = row.scalars().first()
            
            if not task:
                await safe_call(
                    message.answer,
                    get_text("callbacks.task_not_found"),
                    parse_mode="HTML",
                )
                return
            
            if task.status != "deadline_waiting":
                await safe_call(
                    message.answer,
                    get_text("executor_flow.task_status_changed"),
                    parse_mode="HTML",
                )
                return
            
            # Получаем ID исполнителя
            executor_user_id = task.flow_initiator_user_id
            
            # Вычисляем смещение дедлайна
            offset = format_deadline_offset(current_deadline, new_deadline) if current_deadline else "(указано вручную)"
            
            # Обновляем задачу
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    status="active",
                    expiration=new_deadline,
                    requested_deadline=None,
                    executor_comment=None,
                    flow_initiator_user_id=None,
                )
            )
            
            try:
                await record_task_event(
                    session,
                    event_type="author_response",
                    task_id=task_id,
                    user_id=user_id,
                    chat_id=task.chat_id,
                    status="active",
                    source="executor_flow",
                    payload={
                        "action": "suggest_deadline_custom",
                        "executor_user_id": executor_user_id,
                        "new_deadline": new_deadline.isoformat(),
                    },
                    created_at=datetime.now().astimezone(),
                )
            except Exception:
                pass
        
        # Уведомляем исполнителя
        if executor_user_id:
            author_mention = task.from_ if task.from_ else await get_user_mention(task.user, task.chat_id)
            asyncio.create_task(notify_executor(
                message.bot, 
                executor_user_id, 
                "deadline_suggested", 
                task,
                new_deadline,
                task_text=task.task,
                author_mention=author_mention,
                deadline_offset=offset,
            ))
        
        # Отправляем подтверждение автору
        await safe_call(
            message.answer,
            get_text("executor_flow.author_suggested_deadline").format(
                deadline=new_deadline.strftime("%d.%m %H:%M"),
                offset=offset,
            ),
            parse_mode="HTML",
        )
    
    elif flow_type == "change":
        # Автор изменяет дедлайн при отмене - сразу обновляем задачу
        async with get_session() as session:
            row = await session.execute(select(Task).where(Task.task_id == task_id))
            task = row.scalars().first()
            
            if not task:
                await safe_call(
                    message.answer,
                    get_text("callbacks.task_not_found"),
                    parse_mode="HTML",
                )
                return
            
            if task.status != "cancel_waiting":
                await safe_call(
                    message.answer,
                    get_text("executor_flow.task_status_changed"),
                    parse_mode="HTML",
                )
                return
            
            # Получаем ID исполнителя
            executor_user_id = task.flow_initiator_user_id
            
            # Вычисляем смещение дедлайна
            offset = format_deadline_offset(current_deadline, new_deadline) if current_deadline else "(указано вручную)"
            
            # Обновляем задачу
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    status="active",
                    expiration=new_deadline,
                    executor_comment=None,
                    flow_initiator_user_id=None,
                )
            )
            
            try:
                await record_task_event(
                    session,
                    event_type="author_response",
                    task_id=task_id,
                    user_id=user_id,
                    chat_id=task.chat_id,
                    status="active",
                    source="executor_flow",
                    payload={
                        "action": "change_deadline_custom",
                        "executor_user_id": executor_user_id,
                        "new_deadline": new_deadline.isoformat(),
                    },
                    created_at=datetime.now().astimezone(),
                )
            except Exception:
                pass
        
        # Уведомляем исполнителя
        if executor_user_id:
            author_mention = task.from_ if task.from_ else await get_user_mention(task.user, task.chat_id)
            asyncio.create_task(notify_executor(
                message.bot, 
                executor_user_id, 
                "deadline_suggested", 
                task,
                new_deadline,
                task_text=task.task,
                author_mention=author_mention,
                deadline_offset=offset,
            ))
        
        # Отправляем подтверждение автору
        await safe_call(
            message.answer,
            get_text("executor_flow.author_changed_deadline").format(
                deadline=new_deadline.strftime("%d.%m %H:%M"),
                offset=offset,
            ),
            parse_mode="HTML",
        )


@router.callback_query(AuthorResponseCallback.filter(F.action == "change_executor"))
async def handle_cancel_change_executor(
    callback: CallbackQuery,
    callback_data: AuthorResponseCallback,
):
    """Обработчик смены исполнителя при запросе отмены."""
    task_id = callback_data.task_id
    author_user_id = callback_data.author_user_id
    executor_user_id = callback_data.executor_user_id
    
    if not callback.from_user or callback.from_user.id != author_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.user != author_user_id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        if task.status != "cancel_waiting":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_status_changed"),
                parse_mode="HTML",
            )
            return
    
    # Получаем список исполнителей
    executors = await get_executors_for_chat(task.chat_id, exclude_user_id=executor_user_id)
    
    if not executors:
        await safe_call(
            callback.message.answer,
            get_text("executor_flow.no_executors"),
            parse_mode="HTML",
        )
        return
    
    # Показываем клавиатуру выбора исполнителя
    text = get_text("executor_flow.author_change_executor_prompt").format(task=escape_html(task.task))
    await safe_call(
        callback.message.edit_text,
        text,
        reply_markup=get_executor_select_keyboard(
            task_id,
            author_user_id,
            executors,
            executor_user_id or 0,
        ),
        parse_mode="HTML",
    )


@router.callback_query(AuthorResponseCallback.filter(F.action == "back_from_executor_select"))
async def handle_back_from_executor_select(
    callback: CallbackQuery,
    callback_data: AuthorResponseCallback,
):
    """Обработчик кнопки 'Назад' из выбора исполнителя."""
    task_id = callback_data.task_id
    author_user_id = callback_data.author_user_id
    executor_user_id = callback_data.executor_user_id
    
    if not callback.from_user or callback.from_user.id != author_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.status != "cancel_waiting":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_status_changed"),
                parse_mode="HTML",
            )
            return
    
    # Формируем текст уведомления об отмене (возврат к исходному сообщению)
    from bot.services.llm.router.helpers import format_assignees_display
    executor_mention = format_assignees_display(getattr(task, 'assignees', None))
    if not executor_mention:
        executor_mention = task.to_ if task.to_ else await get_user_mention(executor_user_id or 0, task.chat_id)
    
    if task.executor_comment:
        text_template = get_text("executor_flow.author_cancel_notification_with_comment")
        text = text_template.format(
            executor=executor_mention,
            task=escape_html(task.task),
            comment=escape_html(task.executor_comment),
        )
    else:
        text_template = get_text("executor_flow.author_cancel_notification")
        text = text_template.format(
            executor=executor_mention,
            task=escape_html(task.task),
        )
    
    # Возвращаем клавиатуру ответа автора на запрос отмены
    keyboard = get_author_cancel_response_keyboard(task_id, author_user_id, executor_user_id or 0)
    
    await safe_call(
        callback.message.edit_text,
        text,
        reply_markup=keyboard,
        parse_mode="HTML",
    )


@router.callback_query(ExecutorSelectCallback.filter(F.action == "select"))
async def handle_select_new_executor(
    callback: CallbackQuery,
    callback_data: ExecutorSelectCallback,
):
    """Обработчик выбора нового исполнителя."""
    task_id = callback_data.task_id
    author_user_id = callback_data.author_user_id
    new_executor_user_id = callback_data.new_executor_user_id
    new_executor_username = callback_data.new_executor_username
    
    if not callback.from_user or callback.from_user.id != author_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу и сохраняем данные
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.user != author_user_id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        if task.status != "cancel_waiting":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_status_changed"),
                parse_mode="HTML",
            )
            return
        
        # Сохраняем данные для использования вне сессии
        old_executor_user_id = task.flow_initiator_user_id
        task_text = task.task
        task_expiration = task.expiration
        task_chat_id = task.chat_id
        task_author_user_id = task.user
        task_from = task.from_
        
        # Определяем новые значения to_, to_user_id и assignees
        if new_executor_username:
            new_to = f"@{new_executor_username}" if not new_executor_username.startswith("@") else new_executor_username
            new_to_user_id = new_executor_user_id if new_executor_user_id else None
            # Формируем assignees для нового исполнителя
            new_assignees = [{
                "username": new_to,
                "user_id": new_to_user_id,
                "nickname": None,
            }]
        else:
            # Получаем nickname из User_group
            user_row = await session.execute(
                select(User_group.nickname)
                .where(User_group.tg_user_id == new_executor_user_id)
                .where(User_group.chat_id == task_chat_id)
                .limit(1)
            )
            user_data = user_row.scalars().first()
            new_to = user_data if user_data else str(new_executor_user_id)
            new_to_user_id = new_executor_user_id
            # Формируем assignees для нового исполнителя
            new_assignees = [{
                "username": None,
                "user_id": new_to_user_id,
                "nickname": user_data if user_data else None,
            }]
        
        # Обновляем задачу (legacy поля + assignees)
        await session.execute(
            update(Task)
            .where(Task.task_id == task_id)
            .values(
                status="active",
                to_=new_to,
                to_user_id=new_to_user_id,
                assignees=new_assignees,
                executor_comment=None,
                flow_initiator_user_id=None,
                completed_assignees=None,  # Очищаем при смене исполнителя
            )
        )
        
        try:
            await record_task_event(
                session,
                event_type="author_response",
                task_id=task_id,
                user_id=author_user_id,
                chat_id=task_chat_id,
                status="active",
                source="executor_flow",
                payload={
                    "action": "change_executor",
                    "old_executor_user_id": old_executor_user_id,
                    "new_executor_user_id": new_executor_user_id,
                },
                created_at=datetime.now().astimezone(),
            )
        except Exception:
            pass
    
    # Уведомляем старого исполнителя
    if old_executor_user_id:
        # Получаем author_mention
        author_mention = task_from if task_from else await get_user_mention(task_author_user_id, task_chat_id)
        asyncio.create_task(notify_executor(
            callback.bot, 
            old_executor_user_id, 
            "reassigned", 
            None,
            task_text=task_text,
            author_mention=author_mention
        ))
    
    # Уведомляем нового исполнителя о задаче
    if new_to_user_id or new_executor_username:
        notification_text = get_text("executor_flow.new_executor_notification").format(
            task=escape_html(task_text),
            deadline=task_expiration.strftime("%d.%m %H:%M") if task_expiration else "не указан",
        )
        target_user_id = new_to_user_id if new_to_user_id else new_executor_user_id
        asyncio.create_task(
            safe_call(callback.bot.send_message, chat_id=target_user_id, text=notification_text, parse_mode="HTML")
        )
    
    # Обновляем сообщение
    await safe_call(
        callback.message.edit_text,
        get_text("executor_flow.author_changed_executor").format(executor=new_to),
        parse_mode="HTML",
    )


@router.callback_query(AuthorResponseCallback.filter(F.action == "cancel_confirm"))
async def handle_cancel_confirm(
    callback: CallbackQuery,
    callback_data: AuthorResponseCallback,
):
    """Обработчик подтверждения отмены задачи."""
    task_id = callback_data.task_id
    author_user_id = callback_data.author_user_id
    executor_user_id = callback_data.executor_user_id
    
    if not callback.from_user or callback.from_user.id != author_user_id:
        await safe_call(callback.answer, get_text("callbacks.not_for_you"), show_alert=True)
        return
    
    await safe_call(callback.answer)
    
    # Загружаем задачу
    async with get_session() as session:
        row = await session.execute(select(Task).where(Task.task_id == task_id))
        task = row.scalars().first()
        
        if not task:
            await safe_call(callback.message.answer, get_text("callbacks.task_not_found"), parse_mode="HTML")
            return
        
        if task.user != author_user_id:
            await safe_call(callback.message.answer, get_text("callbacks.not_task_owner"), parse_mode="HTML")
            return
        
        if task.status != "cancel_waiting":
            await safe_call(
                callback.message.answer,
                get_text("executor_flow.task_status_changed"),
                parse_mode="HTML",
            )
            return
        
        # Логика для множественных адресатов
        assignees = task.assignees or []
        completed_assignees = task.completed_assignees or []
        
        # Получаем username исполнителя из assignees
        executor_username = None
        for assignee in assignees:
            if assignee.get("user_id") == executor_user_id:
                executor_username = assignee.get("username")
                break
        
        # Если не нашли по user_id, ищем в базе
        if not executor_username and executor_user_id:
            user_row = await session.execute(
                select(User_group.username)
                .where(User_group.tg_user_id == executor_user_id)
                .where(User_group.chat_id == task.chat_id)
                .limit(1)
            )
            user_data = user_row.scalars().first()
            if user_data:
                executor_username = user_data
        
        if len(assignees) > 1:
            # Удаляем адресата из списка
            from .helpers import remove_assignee_from_list
            updated_assignees = remove_assignee_from_list(assignees, executor_user_id, executor_username)
            
            # Также удаляем из completed_assignees если он там был
            updated_completed = []
            for completed in completed_assignees:
                if isinstance(completed, dict):
                    # Проверяем совпадение
                    match = False
                    if executor_user_id and completed.get("user_id"):
                        if int(completed.get("user_id")) == int(executor_user_id):
                            match = True
                    if executor_username and completed.get("username"):
                        cu = completed.get("username").strip().lower()
                        if cu.startswith("@"):
                            cu = cu[1:]
                        eu = executor_username.strip().lower()
                        if eu.startswith("@"):
                            eu = eu[1:]
                        if cu == eu:
                            match = True
                    
                    if not match:
                        updated_completed.append(completed)
                else:
                    # Legacy формат - пропускаем
                    pass
            
            # Обновляем legacy-поля на первого оставшегося адресата
            from bot.services.llm.router.helpers import extract_primary_assignee
            new_to, new_to_user_id = extract_primary_assignee(updated_assignees)
            
            # Обновляем задачу - возвращаем в active
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    status="active",
                    assignees=updated_assignees,
                    to_=new_to,
                    to_user_id=new_to_user_id,
                    completed_assignees=updated_completed if updated_completed else None,
                    executor_comment=None,
                    flow_initiator_user_id=None,
                )
            )
            
            try:
                await record_task_event(
                    session,
                    event_type="author_response",
                    task_id=task_id,
                    user_id=author_user_id,
                    chat_id=task.chat_id,
                    status="active",
                    source="executor_flow",
                    payload={
                        "action": "remove_assignee",
                        "removed_executor_user_id": executor_user_id,
                        "remaining_assignees": len(updated_assignees),
                    },
                    created_at=datetime.now().astimezone(),
                )
            except Exception:
                pass
            
            # Уведомляем удалённого исполнителя
            if executor_user_id:
                author_mention = task.from_ if task.from_ else await get_user_mention(task.user, task.chat_id)
                asyncio.create_task(notify_executor(
                    callback.bot, 
                    executor_user_id, 
                    "cancelled", 
                    task,
                    task_text=task.task,
                    author_mention=author_mention
                ))
            
            # Получаем упоминание удалённого адресата для сообщения
            removed_assignee_name = None
            for a in assignees:
                # Проверяем по user_id
                if executor_user_id and a.get("user_id") == executor_user_id:
                    removed_assignee_name = a.get("nickname") or a.get("username") or str(executor_user_id)
                    break
                # Проверяем по username
                if executor_username and a.get("username"):
                    au = a.get("username").strip().lower()
                    if au.startswith("@"):
                        au = au[1:]
                    eu = executor_username.strip().lower()
                    if eu.startswith("@"):
                        eu = eu[1:]
                    if au == eu:
                        removed_assignee_name = a.get("nickname") or a.get("username") or executor_username
                        break
            
            if not removed_assignee_name:
                removed_assignee_name = executor_username or str(executor_user_id or 0)
            
            # Обновляем сообщение
            await safe_call(
                callback.message.edit_text,
                get_text("executor_flow.author_assignee_removed").format(
                    assignee=removed_assignee_name,
                    remaining=len(updated_assignees),
                ),
                parse_mode="HTML",
            )
        else:
            # Единственный адресат - отменяем всю задачу
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    status="ignored",
                    executor_comment=None,
                    flow_initiator_user_id=None,
                    completed_assignees=None,
                )
            )
            
            try:
                await record_task_event(
                    session,
                    event_type="author_response",
                    task_id=task_id,
                    user_id=author_user_id,
                    chat_id=task.chat_id,
                    status="ignored",
                    source="executor_flow",
                    payload={"action": "cancel_confirm", "executor_user_id": executor_user_id},
                    created_at=datetime.now().astimezone(),
                )
            except Exception:
                pass
            
            # Уведомляем исполнителя
            if executor_user_id:
                author_mention = task.from_ if task.from_ else await get_user_mention(task.user, task.chat_id)
                asyncio.create_task(notify_executor(
                    callback.bot, 
                    executor_user_id, 
                    "cancelled", 
                    task,
                    task_text=task.task,
                    author_mention=author_mention
                ))
            
            # Обновляем сообщение
            await safe_call(
                callback.message.edit_text,
                get_text("executor_flow.author_cancelled_task"),
                parse_mode="HTML",
            )


