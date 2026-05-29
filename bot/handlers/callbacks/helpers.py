"""Вспомогательные функции для callback-обработчиков."""

from __future__ import annotations

from typing import Optional
from sqlalchemy import update
from datetime import datetime

from database.engine import get_session
from database.models import Task
from bot.services.analytics.metrics import record_task_event
from bot.services.infra.locale_loader import get_text
from bot.services.llm.validator import llm_style_creator
from bot.utils.retry import safe_call
from bot.utils.logger import logger
from bot.utils.helpers import format_group_link, escape_html, format_duration


def get_task_completion_delay_line(
    expiration: Optional[datetime] = None,
    completed_at: Optional[datetime] = None,
) -> str:
    """Возвращает строку про опоздание для сообщений о сдаче задачи.

    Пустая строка, если дедлайна нет или задача сдана вовремя.
    Иначе строка вида «Сдана с опозданием на {delay}.» (уже отформатированная).
    В шаблонах к результату при необходимости добавляют префикс «\\n\\n».
    """
    if not expiration:
        return ""
    now = (completed_at or datetime.now()).astimezone()
    try:
        deadline = expiration.astimezone()
    except Exception:
        return ""
    if now <= deadline:
        return ""
    delay_seconds = int((now - deadline).total_seconds())
    return get_text("tasks.task_closed_delay_line").format(delay=format_duration(delay_seconds))


def get_task_completion_delay_line_for_message(
    expiration: Optional[datetime] = None,
    completed_at: Optional[datetime] = None,
) -> str:
    """Как get_task_completion_delay_line, но возвращает строку для подстановки в шаблон:
    пусто или «\\n\\nСдана с опозданием на {delay}.»."""
    line = get_task_completion_delay_line(expiration, completed_at)
    return f"\n\n{line}" if line else ""


def is_self_assigned_task(task: Task) -> bool:
    """Проверяет, является ли задача поставленной самому себе.
    
    Логика проверки:
    1. Проверить task.from_ и assignees (username)
    2. Fallback на task.user и assignees (user_id)
    3. Дополнительный fallback на legacy-поля
    4. Технический обход флоу: системный автор (user=0)

    Args:
        task: объект задачи

    Returns:
        True если задача поставлена самому себе, иначе False
    """
    from bot.services.llm.router.helpers import is_user_assignee

    # Спец-кейс: системные задачи без реального автора — обход executor→author flow
    try:
        if int(getattr(task, "user", 0) or 0) == 0:
            return True
    except Exception:
        pass

    # Извлекаем username автора (убираем @ если есть)
    author_username = None
    if task.from_ and task.from_.startswith("@"):
        author_username = task.from_[1:]
    
    # Проверяем, является ли автор одним из адресатов
    return is_user_assignee(
        assignees=task.assignees,
        user_id=task.user,
        username=author_username,
        legacy_to=task.to_,
        legacy_to_user_id=task.to_user_id,
    )


def _enrich_tasks_with_group(rows):
    """Обогащает задачи информацией о группе."""
    tasks_only = []
    try:
        for row in (rows or []):
            try:
                task, group_name = row
            except Exception:
                task = row
                group_name = None
            try:
                if task is not None:
                    setattr(task, "group_name", group_name)
            except Exception:
                pass
            tasks_only.append(task)
    except Exception:
        # Если неожиданный формат — вернём как есть, чтобы не ломать поток
        return list(rows or [])
    return tasks_only


def _parse_task_and_owner(value: str) -> tuple[int, int | None, int | None]:
    """Парсит строку с task_id, owner_user_id и selected_chat_id.
    
    Формат: "task_id|owner_user_id" или "task_id|owner_user_id|selected_chat_id"
    Возвращает: (task_id, owner_user_id, selected_chat_id)
    """
    try:
        parts = value.split("|")
        task_id = int(parts[0]) if len(parts) > 0 else 0
        owner_user_id = int(parts[1]) if len(parts) > 1 and parts[1] else None
        selected_chat_id = int(parts[2]) if len(parts) > 2 and parts[2] else None
        return task_id, owner_user_id, selected_chat_id
    except Exception:
        return 0, None, None


async def _set_task_status(task_id: int, status: str) -> None:
    """Устанавливает статус задачи."""
    async with get_session() as session:
        task = await session.get(Task, task_id)
        if task is None:
            return
        # ORM-update to ensure SQLAlchemy Task hooks are triggered.
        task.status = status
        task.updated_at = datetime.now().astimezone()
        try:
            await record_task_event(
                session,
                event_type="status_changed",
                task_id=task_id,
                status=status,
                source="callbacks",
                payload={"action": "set_status"},
                created_at=datetime.now().astimezone(),
            )
        except Exception:
            pass


async def _notify_task_author_on_close(
    bot,
    author_user_id: int,
    executor_mention: str,
    task_text: str,
    status_suffix: str,
    is_high_priority: bool,
    group_name: Optional[str] = None,
    group_invite_link: Optional[str] = None,
) -> None:
    """Отправляет DM автору задачи о её закрытии исполнителем.

    Args:
        bot: Экземпляр бота для отправки сообщений
        author_user_id: Telegram user_id автора задачи (Task.user)
        executor_mention: Упоминание исполнителя (@username)
        task_text: Текст задачи
        status_suffix: Суффикс статуса (вовремя/с опозданием)
        is_high_priority: Флаг высокого приоритета задачи
        group_name: Имя группы для отображения в уведомлении
        group_invite_link: Invite-ссылка на группу
    """
    try:
        if is_high_priority:
            template = get_text("tasks.task_high_priority_closed_notify")
        else:
            template = get_text("tasks.task_closed_notify")

        # Добавляем имя группы в скобках, если оно есть (для DM это всегда личка)
        group_part = ""
        if group_name:
            group_label = get_text("tasks.group_label")
            formatted_group = format_group_link(group_name, group_invite_link, is_private=True)
            group_part = f" ({group_label}: {formatted_group})"
        
        text = template.format(
            user_mention=executor_mention,
            task_text=task_text,
            status_suffix=status_suffix,
            group_part=group_part,
        )
        
        # Стилизуем для личного чата
        # TODO: временно отключено llm_style_creator для уведомлений
        # styled_text = await llm_style_creator(text, author_user_id)
        # text = styled_text or text

        await safe_call(bot.send_message, chat_id=author_user_id, text=text, parse_mode="HTML")
        logger.info(f"notify_author_dm: sent to author_user_id={author_user_id}")
    except Exception as e:
        logger.warning(f"notify_author_dm: failed to send DM to author {author_user_id}: {e}")


async def _send_close_notification_to_group(
    bot,
    group_chat_id: int,
    executor_mention: str,
    task_text: str,
    status_suffix: str,
    is_high_priority: bool,
) -> None:
    """Отправляет уведомление о закрытии задачи в группу.

    Args:
        bot: Экземпляр бота для отправки сообщений
        group_chat_id: ID группового чата (Task.chat_id)
        executor_mention: Упоминание исполнителя (@username)
        task_text: Текст задачи
        status_suffix: Суффикс статуса (вовремя/с опозданием)
        is_high_priority: Флаг высокого приоритета задачи
    """
    try:
        if is_high_priority:
            template = get_text("tasks.task_high_priority_closed_notify")
        else:
            template = get_text("tasks.task_closed_notify")

        # Для группового уведомления group_part пустая строка (не нужно имя группы в самой группе)
        text = template.format(
            user_mention=executor_mention,
            task_text=task_text,
            status_suffix=status_suffix,
            group_part="",
        )
        
        # Стилизуем для группы
        # TODO: временно отключено llm_style_creator для уведомлений
        # styled_text = await llm_style_creator(text, group_chat_id)
        # text = styled_text or text

        await safe_call(bot.send_message, chat_id=group_chat_id, text=text)
        logger.info(f"notify_group: sent to group_chat_id={group_chat_id}")
    except Exception as e:
        logger.warning(f"notify_group: failed to send to group {group_chat_id}: {e}")


async def _notify_task_executor_on_done(
    bot,
    executor_user_id: int,
    author_mention: str,
    task_text: str,
    status_suffix: str,
    is_high_priority: bool,
    group_name: Optional[str] = None,
    group_invite_link: Optional[str] = None,
) -> None:
    """Отправляет DM исполнителю задачи о её сдаче автором.

    Args:
        bot: Экземпляр бота для отправки сообщений
        executor_user_id: Telegram user_id исполнителя задачи (Task.to_user_id)
        author_mention: Упоминание автора (@username)
        task_text: Текст задачи
        status_suffix: Суффикс статуса (вовремя/с опозданием)
        is_high_priority: Флаг высокого приоритета задачи
        group_name: Имя группы для отображения в уведомлении
        group_invite_link: Invite-ссылка на группу
    """
    try:
        if is_high_priority:
            template = get_text("tasks.task_high_priority_done_by_author_notify")
        else:
            template = get_text("tasks.task_done_by_author_notify")

        # Добавляем имя группы в скобках, если оно есть
        group_part = ""
        if group_name:
            group_label = get_text("tasks.group_label")
            formatted_group = format_group_link(group_name, group_invite_link, is_private=True)
            group_part = f" ({group_label}: {formatted_group})"
        
        text = template.format(
            user_mention=author_mention,
            task_text=task_text,
            status_suffix=status_suffix,
            group_part=group_part,
        )
        
        # Стилизуем для личного чата
        # TODO: временно отключено llm_style_creator для уведомлений
        # styled_text = await llm_style_creator(text, executor_user_id)
        # text = styled_text or text

        await safe_call(bot.send_message, chat_id=executor_user_id, text=text, parse_mode="HTML")
        logger.info(f"notify_executor_dm: sent to executor_user_id={executor_user_id}")
    except Exception as e:
        logger.warning(f"notify_executor_dm: failed to send DM to executor {executor_user_id}: {e}")


async def _notify_task_executor_on_cancel(
    bot,
    executor_user_id: int,
    author_mention: str,
    task_text: str,
    is_high_priority: bool,
    group_name: Optional[str] = None,
    group_invite_link: Optional[str] = None,
) -> None:
    """Отправляет DM исполнителю задачи о её отмене автором.

    Args:
        bot: Экземпляр бота для отправки сообщений
        executor_user_id: Telegram user_id исполнителя задачи (Task.to_user_id)
        author_mention: Упоминание автора (@username)
        task_text: Текст задачи
        is_high_priority: Флаг высокого приоритета задачи
        group_name: Имя группы для отображения в уведомлении
        group_invite_link: Invite-ссылка на группу
    """
    try:
        if is_high_priority:
            template = get_text("tasks.task_high_priority_cancelled_by_author_notify")
        else:
            template = get_text("tasks.task_cancelled_by_author_notify")

        # Добавляем имя группы в скобках, если оно есть
        group_part = ""
        if group_name:
            group_label = get_text("tasks.group_label")
            formatted_group = format_group_link(group_name, group_invite_link, is_private=True)
            group_part = f" ({group_label}: {formatted_group})"
        
        text = template.format(
            user_mention=author_mention,
            task_text=task_text,
            group_part=group_part,
        )
        
        # Стилизуем для личного чата
        # TODO: временно отключено llm_style_creator для уведомлений
        # styled_text = await llm_style_creator(text, executor_user_id)
        # text = styled_text or text

        await safe_call(bot.send_message, chat_id=executor_user_id, text=text, parse_mode="HTML")
        logger.info(f"notify_executor_cancel_dm: sent to executor_user_id={executor_user_id}")
    except Exception as e:
        logger.warning(f"notify_executor_cancel_dm: failed to send DM to executor {executor_user_id}: {e}")


async def get_executors_for_chat(chat_id: int, exclude_user_id: Optional[int] = None):
    """Получает список исполнителей для чата.
    
    Args:
        chat_id: ID группового чата
        exclude_user_id: ID пользователя для исключения
        
    Returns:
        List[Tuple[int, str, Optional[str]]]: список (tg_user_id, display_name, username)
    """
    from database.models import User_group
    from sqlalchemy import select
    
    async with get_session() as session:
        query = select(
            User_group.tg_user_id,
            User_group.username,
            User_group.nickname,
        ).where(User_group.chat_id == chat_id)
        
        if exclude_user_id:
            query = query.where(User_group.tg_user_id != exclude_user_id)
        
        result = await session.execute(query)
        rows = result.fetchall()
        
        # Формируем список (user_id, display_name, username)
        executors = []
        for row in rows:
            user_id = row[0]
            username = row[1]
            nickname = row[2]
            
            # Приоритет отображения: nickname или username
            if nickname:
                display_name = nickname
            elif username:
                display_name = f"@{username}" if not username.startswith("@") else username
            else:
                display_name = str(user_id)
            
            executors.append((user_id, display_name, username))
        
        return executors


async def get_chat_name(chat_id: int) -> Optional[str]:
    """Получить название чата по его ID.
    
    Args:
        chat_id: ID чата
        
    Returns:
        Название чата или None
    """
    from database.models import Group
    from sqlalchemy import select
    
    async with get_session() as session:
        row = await session.execute(
            select(Group.tg_group_name).where(Group.tg_chat_id == chat_id)
        )
        result = row.scalar_one_or_none()
        return result


def remove_assignee_from_list(
    assignees: Optional[list], 
    user_id: Optional[int] = None, 
    username: Optional[str] = None
) -> list:
    """Удаляет адресата из списка assignees по user_id или username.
    
    Args:
        assignees: список объектов {username, user_id, nickname}
        user_id: ID пользователя для удаления
        username: username пользователя для удаления (без @)
        
    Returns:
        Обновлённый список assignees без указанного пользователя
    """
    if not assignees:
        return []
    
    result = []
    for assignee in assignees:
        if not isinstance(assignee, dict):
            continue
        
        # Проверяем совпадение по user_id
        if user_id is not None and assignee.get("user_id") is not None:
            if int(assignee.get("user_id")) == int(user_id):
                continue  # Пропускаем этого адресата
        
        # Проверяем совпадение по username
        if username:
            assignee_username = assignee.get("username")
            if assignee_username:
                # Нормализуем для сравнения
                au_clean = assignee_username.strip().lower()
                if au_clean.startswith("@"):
                    au_clean = au_clean[1:]
                u_clean = username.strip().lower()
                if u_clean.startswith("@"):
                    u_clean = u_clean[1:]
                
                if au_clean == u_clean:
                    continue  # Пропускаем этого адресата
        
        result.append(assignee)
    
    return result


def is_assignee_completed(
    completed_assignees: Optional[list],
    user_id: Optional[int] = None,
    username: Optional[str] = None
) -> bool:
    """Проверяет, сдал ли адресат задачу.
    
    Args:
        completed_assignees: список объектов {user_id, username}
        user_id: ID пользователя для проверки
        username: username пользователя для проверки (без @)
        
    Returns:
        True если адресат уже сдал задачу
    """
    if not completed_assignees:
        return False
    
    for completed in completed_assignees:
        if not isinstance(completed, dict):
            continue
        
        # Проверяем по user_id
        if user_id is not None and completed.get("user_id") is not None:
            try:
                if int(completed.get("user_id")) == int(user_id):
                    return True
            except (ValueError, TypeError):
                pass
        
        # Проверяем по username
        if username:
            completed_username = completed.get("username")
            if completed_username:
                # Нормализуем для сравнения
                cu_clean = completed_username.strip().lower()
                if cu_clean.startswith("@"):
                    cu_clean = cu_clean[1:]
                u_clean = username.strip().lower()
                if u_clean.startswith("@"):
                    u_clean = u_clean[1:]
                
                if cu_clean == u_clean:
                    return True
    
    return False


def get_assignee_identifier(user_id: Optional[int], username: Optional[str]) -> dict:
    """Создаёт объект идентификатора адресата для completed_assignees.
    
    Args:
        user_id: Telegram user_id
        username: Telegram username (с или без @)
        
    Returns:
        Словарь {user_id, username}
    """
    # Нормализуем username (убираем @ если есть)
    normalized_username = None
    if username:
        normalized_username = username.strip()
        if normalized_username.startswith("@"):
            normalized_username = normalized_username[1:]
    
    return {
        "user_id": user_id,
        "username": normalized_username
    }


async def notify_executor(
    bot,
    executor_user_id: int,
    notification_type: str,
    task: Optional[Task] = None,
    new_deadline: Optional[datetime] = None,
    task_text: Optional[str] = None,
    author_mention: Optional[str] = None,
    rework_changes: Optional[str] = None,
    deadline_offset: Optional[str] = None,
) -> None:
    """Отправляет уведомление исполнителю.
    
    Args:
        bot: экземпляр бота
        executor_user_id: ID исполнителя
        notification_type: тип уведомления (accepted, rework, deadline_accepted, deadline_rejected, 
                          deadline_suggested, cancelled, reassigned)
        task: объект задачи
        new_deadline: новый дедлайн (для deadline_suggested)
        task_text: текст задачи для отображения в уведомлении
        author_mention: упоминание автора (@username или nickname)
        rework_changes: текст изменений для доработки (для rework)
        deadline_offset: человекочитаемое смещение дедлайна (для deadline_suggested)
    """
    try:
        # Подготавливаем параметры для форматирования
        format_params = {}
        if task_text:
            format_params['task'] = escape_html(task_text)
        if author_mention:
            format_params['author'] = author_mention
        if new_deadline:
            format_params['deadline'] = new_deadline.strftime('%d.%m %H:%M')
        if rework_changes:
            format_params['changes'] = escape_html(rework_changes)
        if deadline_offset:
            format_params['offset'] = deadline_offset
        
        if notification_type == "accepted":
            template = get_text("executor_flow.executor_task_accepted")
            text = template.format(**format_params) if format_params else template
        elif notification_type == "rework":
            template = get_text("executor_flow.executor_task_rework")
            text = template.format(**format_params) if format_params else template
        elif notification_type == "deadline_accepted":
            template = get_text("executor_flow.executor_deadline_accepted")
            text = template.format(**format_params) if format_params else template
        elif notification_type == "deadline_rejected":
            template = get_text("executor_flow.executor_deadline_rejected")
            text = template.format(**format_params) if format_params else template
        elif notification_type == "deadline_suggested":
            template = get_text("executor_flow.executor_deadline_suggested")
            text = template.format(**format_params) if format_params else template
        elif notification_type == "cancelled":
            template = get_text("executor_flow.executor_task_cancelled")
            text = template.format(**format_params) if format_params else template
        elif notification_type == "reassigned":
            template = get_text("executor_flow.executor_reassigned")
            text = template.format(**format_params) if format_params else template
        else:
            logger.warning(f"notify_executor: unknown notification_type={notification_type}")
            return
        
        await safe_call(bot.send_message, chat_id=executor_user_id, text=text, parse_mode="HTML")
        logger.info(f"notify_executor: sent {notification_type} to executor_user_id={executor_user_id}")
    except Exception as e:
        logger.warning(f"notify_executor: failed to send {notification_type} to executor {executor_user_id}: {e}")

