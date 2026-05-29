from typing import List, Optional
from datetime import datetime, timedelta
from sqlalchemy import select, update, func, or_, cast, case
from sqlalchemy.dialects.postgresql import JSONB
from database.engine import get_session
from database.models import Task, User_reg, User_group, Group
from bot.utils.logger import logger
from bot.services.analytics.metrics import record_task_event
from bot.services.infra.locale_loader import get_text
from html import escape


def _build_task_order_by(direction: str = "desc"):
    """
    Построить ORDER BY с приоритетом waiting-статусов.
    
    Логика сортировки:
    - direction="desc": обычные задачи (новые → старые), затем waiting-задачи в конце
    - direction="asc": полная инверсия - waiting-задачи (старые → новые), затем обычные
    
    Args:
        direction: "desc" (стандартная сортировка) или "asc" (полная инверсия)
    
    Returns:
        Tuple колонок для order_by
    """
    # waiting_* статусы: 0 = обычные, 1 = waiting
    waiting_priority = case(
        (Task.status.in_(["done_waiting", "deadline_waiting", "cancel_waiting"]), 1),
        else_=0
    )
    
    if direction == "asc":
        # Полная инверсия: waiting сначала, старые задачи первые
        return (waiting_priority.desc(), Task.task_id.asc())
    else:
        # Стандарт: обычные сначала, новые задачи первые, waiting в конце
        return (waiting_priority.asc(), Task.task_id.desc())


async def get_user_groups_with_names(user_id: int) -> List[tuple[int, str]]:
    """Получить список (chat_id, group_name) для групп пользователя.
    
    Первым элементом всегда возвращается (user_id, "Себе 📌") для задач самому себе.
    
    Args:
        user_id: Telegram user_id
        
    Returns:
        Список кортежей (chat_id, group_name), где первый элемент - "Себе 📌"
    """
    async with get_session() as session:
        stmt = (
            select(User_group.chat_id, Group.tg_group_name)
            .outerjoin(Group, User_group.chat_id == Group.tg_chat_id)
            .where(User_group.tg_user_id == user_id)
            .distinct()
            .order_by(Group.tg_group_name)
        )
        result = await session.execute(stmt)
        groups = [(row[0], row[1] or f"Группа {row[0]}") for row in result.all()]
        
        # Добавляем "Себе 📌" первым элементом
        return [(user_id, get_text("tasks.self_tasks_option"))] + groups


async def get_user_chat_ids(user_id: int) -> List[int]:
    """Получить список chat_id групп, в которых пользователь есть в User_group.
    
    Args:
        user_id: Telegram user_id
        
    Returns:
        Список chat_id групп пользователя
    """
    async with get_session() as session:
        stmt = select(User_group.chat_id).where(User_group.tg_user_id == user_id).distinct()
        result = await session.execute(stmt)
        return [row[0] for row in result.all()]


async def fetch_all_user_tasks_strict(
    user_id: int,
    assignee_username: str,
    task_filter: str | None = None,
    sort_dir: str | None = None,
) -> List[Task]:
    """Получить все задачи пользователя из всех чатов (включая задачи себе).
    
    Args:
        user_id: Telegram user_id
        assignee_username: username пользователя (без @)
        task_filter: current, overdue, done, urgent
        sort_dir: asc или desc
        
    Returns:
        Список задач из всех чатов пользователя
    """
    # Получаем все чаты пользователя + личный чат (user_id)
    chat_ids = await get_user_chat_ids(user_id)
    chat_ids.append(user_id)  # Добавляем задачи "себе"
    
    if not chat_ids:
        return []
    
    assignee_at = f"@{assignee_username}" if assignee_username else None
    flt = task_filter or "current"
    direction = (sort_dir or "desc").lower()
    
    async with get_session() as session:
        # Базовые условия: задачи из всех чатов пользователя
        base_conditions = [Task.chat_id.in_(chat_ids)]
        
        # Условие по адресату: поддержка assignees (JSONB) + legacy (to_/to_user_id)
        if assignee_username:
            assignee_conditions = or_(
                # Новый формат: JSONB containment (@> оператор для PostgreSQL)
                cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": user_id}], JSONB)),
                cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                # Legacy fallback
                Task.to_user_id == user_id,
                func.lower(Task.to_) == assignee_at.lower(),
            )
            base_conditions.append(assignee_conditions)
        else:
            assignee_conditions = or_(
                # Новый формат: JSONB containment (@> оператор для PostgreSQL)
                cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": user_id}], JSONB)),
                # Legacy fallback
                Task.to_user_id == user_id,
            )
            base_conditions.append(assignee_conditions)
        
        # Фильтр по статусу
        if flt == "current":
            base_conditions.append(Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]))
        elif flt == "overdue":
            now_local = datetime.now().astimezone()
            base_conditions.extend([
                Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                Task.expiration != None,
                Task.expiration < now_local,
            ])
        elif flt == "done":
            base_conditions.append(Task.status == "done")
        elif flt == "urgent":
            now_local = datetime.now().astimezone()
            start_today = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
            end_tomorrow = start_today + timedelta(days=2)
            base_conditions.extend([
                Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                Task.expiration != None,
                Task.expiration >= start_today,
                Task.expiration < end_tomorrow,
            ])
        else:
            base_conditions.append(Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]))
        
        stmt = select(Task).where(*base_conditions)
        
        # Сортировка: waiting-статусы в конце, внутри каждой группы - по времени создания (task_id)
        stmt = stmt.order_by(*_build_task_order_by(direction))
        
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def fetch_all_manager_tasks_strict(
    user_id: int,
    task_filter: str | None = None,
    sort_dir: str | None = None,
) -> List[Task]:
    """Получить все задачи, поставленные пользователем во всех чатах.
    
    Args:
        user_id: Telegram user_id
        task_filter: current, overdue, done, urgent
        sort_dir: asc или desc
        
    Returns:
        Список задач, поставленных пользователем во всех чатах
    """
    # Получаем все чаты пользователя + личный чат (user_id)
    chat_ids = await get_user_chat_ids(user_id)
    chat_ids.append(user_id)  # Добавляем задачи "себе"
    
    if not chat_ids:
        return []
    
    flt = task_filter or "current"
    direction = (sort_dir or "desc").lower()
    
    async with get_session() as session:
        # Базовые условия: задачи из всех чатов, поставленные пользователем
        base_conditions = [
            Task.chat_id.in_(chat_ids),
            Task.user == user_id,
        ]
        
        # Фильтр по статусу
        if flt == "current":
            base_conditions.append(Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]))
        elif flt == "overdue":
            now_local = datetime.now().astimezone()
            base_conditions.extend([
                Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                Task.expiration != None,
                Task.expiration < now_local,
            ])
        elif flt == "done":
            base_conditions.append(Task.status == "done")
        elif flt == "urgent":
            now_local = datetime.now().astimezone()
            start_today = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
            end_tomorrow = start_today + timedelta(days=2)
            base_conditions.extend([
                Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                Task.expiration != None,
                Task.expiration >= start_today,
                Task.expiration < end_tomorrow,
            ])
        else:
            base_conditions.append(Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]))
        
        stmt = select(Task).where(*base_conditions)
        
        # Сортировка: waiting-статусы в конце, внутри каждой группы - по времени создания (task_id)
        stmt = stmt.order_by(*_build_task_order_by(direction))
        
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def find_user_id_by_username(username: str, chat_id: Optional[int] = None) -> Optional[int]:
    """Поиск tg_user_id по username в таблицах User_reg и User_group.
    
    Args:
        username: username без @ (будет нормализован внутри)
        chat_id: опционально - для более точного поиска в User_group
    
    Returns:
        tg_user_id или None, если не найден
    """
    if not username:
        return None
    
    # Нормализуем username: убираем @, если есть
    normalized = username.strip().lstrip("@")
    if not normalized:
        return None
    
    # Добавляем @ для поиска в БД
    username_with_at = f"@{normalized}"
    
    async with get_session() as session:
        # Сначала ищем в User_reg
        stmt = select(User_reg.tg_user_id).where(
            func.lower(User_reg.username) == username_with_at.lower()
        ).limit(1)
        result = await session.execute(stmt)
        row = result.first()
        if row:
            return int(row[0])
        
        # Если не нашли в User_reg, ищем в User_group
        if chat_id is not None:
            stmt = select(User_group.tg_user_id).where(
                User_group.chat_id == chat_id,
                func.lower(User_group.username) == username_with_at.lower()
            ).limit(1)
        else:
            stmt = select(User_group.tg_user_id).where(
                func.lower(User_group.username) == username_with_at.lower()
            ).limit(1)
        
        result = await session.execute(stmt)
        row = result.first()
        if row:
            return int(row[0])
    
    return None


async def get_user_mention(user_id: int, chat_id: int) -> str:
    """Получить упоминание пользователя для отображения в сообщениях.
    
    Логика:
    - Если у пользователя есть username → возвращаем @username
    - Если нет username, но есть nickname → возвращаем кликабельное упоминание (text_mention)
    - Иначе → fallback "пользователь {user_id}"
    
    Args:
        user_id: Telegram user_id
        chat_id: ID чата
        
    Returns:
        Строка с упоминанием пользователя (может содержать HTML)
    """
    try:
        async with get_session() as session:
            row = await session.execute(
                select(User_group.username, User_group.nickname)
                .where(
                    User_group.tg_user_id == user_id,
                    User_group.chat_id == chat_id
                )
                .limit(1)
            )
            result = row.first()
            
            if result:
                username, nickname = result
                
                # Если есть username - используем его
                if username:
                    return username if username.startswith("@") else f"@{username}"
                
                # Если нет username, но есть nickname - делаем text_mention
                if nickname:
                    # Экранируем спецсимволы HTML
                    escaped_nickname = escape(str(nickname))
                    return f'<a href="tg://user?id={user_id}">{escaped_nickname}</a>'
            
            # Fallback: если данных нет в БД
            return f"пользователь {user_id}"
            
    except Exception as e:
        logger.warning(f"get_user_mention error for user_id={user_id}, chat_id={chat_id}: {e}")
        return f"пользователь {user_id}"


async def get_task_list_header(
    user_id: int,
    chat_id: int,
    header_type: str = "assignee"
) -> str:
    """Получить header для списка задач с учётом типа чата.
    
    В личных чатах (chat_id == user_id) используются упрощённые тексты без упоминания.
    В групповых чатах добавляется mention пользователя.
    
    Args:
        user_id: ID пользователя
        chat_id: ID чата
        header_type: "assignee" для /tasks, "manager" для /mytasks
        
    Returns:
        Готовая строка header с mention (для групп) или без (для личных чатов)
    """
    # Проверяем, личный ли чат
    is_private = (chat_id == user_id)
    
    if is_private:
        # Личный чат - упоминание не нужно
        if header_type == "assignee":
            return get_text("tasks.list_assignee_header_private")
        else:
            return get_text("tasks.list_manager_header_private")
    else:
        # Групповой чат - добавляем mention
        mention = await get_user_mention(user_id, chat_id)
        if header_type == "assignee":
            return get_text("tasks.list_assignee_header").format(mention=mention)
        else:
            return get_text("tasks.list_manager_header").format(mention=mention)


async def fetch_user_tasks_strict(
    chat_id: int,
    user_id: int,
    assignee_username: str,
    task_filter: str | None = None,
    sort_dir: str | None = None,
    assignee_user_id: int | None = None,
    viewer_user_id: int | None = None,
) -> List[Task]:
    assignee_at = f"@{assignee_username}"
    flt = task_filter or "current"
    direction = (sort_dir or "desc").lower()

    # Определяем, какое условие фильтрации использовать
    # Приоритет: to_user_id > username
    # Проверяем username: должен быть не пустой и начинаться с "@" после нормализации
    use_username = assignee_username and assignee_username.strip() and (
        assignee_username.startswith("@") or not assignee_username.startswith("@")
    )
    
    if user_id != chat_id:
        async with get_session() as session:
            # current
            if flt == "current":
                base_conditions = [
                    Task.chat_id == chat_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                ]
                # Добавляем условие по адресату: assignees (JSONB) + legacy
                if assignee_user_id is not None:
                    if use_username:
                        base_conditions.append(or_(
                            # Новый формат: JSONB (@> оператор)
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                            # Legacy fallback
                            Task.to_user_id == assignee_user_id,
                            func.lower(Task.to_) == assignee_at.lower(),
                        ))
                    else:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                        ))
                elif use_username:
                    base_conditions.append(or_(
                        cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                        func.lower(Task.to_) == assignee_at.lower(),
                    ))
                else:
                    # Нет ни username, ни user_id - вернуть пустой результат
                    return []
                
                stmt = select(Task).where(*base_conditions)
            # overdue
            elif flt == "overdue":
                now_local = datetime.now().astimezone()
                base_conditions = [
                    Task.chat_id == chat_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                    Task.expiration != None,
                    Task.expiration < now_local,
                ]
                # Добавляем условие по адресату: assignees (JSONB) + legacy
                if assignee_user_id is not None:
                    if use_username:
                        base_conditions.append(or_(
                            # Новый формат: JSONB (@> оператор)
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                            # Legacy fallback
                            Task.to_user_id == assignee_user_id,
                            func.lower(Task.to_) == assignee_at.lower(),
                        ))
                    else:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                        ))
                elif use_username:
                    base_conditions.append(or_(
                        cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                        func.lower(Task.to_) == assignee_at.lower(),
                    ))
                else:
                    return []
                
                stmt = select(Task).where(*base_conditions)
            # done
            elif flt == "done":
                base_conditions = [
                    Task.chat_id == chat_id,
                    Task.status == "done",
                ]
                # Добавляем условие по адресату: assignees (JSONB) + legacy
                if assignee_user_id is not None:
                    if use_username:
                        base_conditions.append(or_(
                            # Новый формат: JSONB (@> оператор)
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                            # Legacy fallback
                            Task.to_user_id == assignee_user_id,
                            func.lower(Task.to_) == assignee_at.lower(),
                        ))
                    else:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                        ))
                elif use_username:
                    base_conditions.append(or_(
                        cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                        func.lower(Task.to_) == assignee_at.lower(),
                    ))
                else:
                    return []
                
                stmt = select(Task).where(*base_conditions)
            # urgent
            elif flt == "urgent":
                now_local = datetime.now().astimezone()
                start_today = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
                end_tomorrow = start_today + timedelta(days=2)
                base_conditions = [
                    Task.chat_id == chat_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                    Task.expiration != None,
                    Task.expiration >= start_today,
                    Task.expiration < end_tomorrow,
                ]
                # Добавляем условие по адресату: assignees (JSONB) + legacy
                if assignee_user_id is not None:
                    if use_username:
                        base_conditions.append(or_(
                            # Новый формат: JSONB (@> оператор)
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                            # Legacy fallback
                            Task.to_user_id == assignee_user_id,
                            func.lower(Task.to_) == assignee_at.lower(),
                        ))
                    else:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                        ))
                elif use_username:
                    base_conditions.append(or_(
                        cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                        func.lower(Task.to_) == assignee_at.lower(),
                    ))
                else:
                    return []
                
                stmt = select(Task).where(*base_conditions)
            # fallback
            else:
                base_conditions = [
                    Task.chat_id == chat_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                ]
                # Добавляем условие по адресату: assignees (JSONB) + legacy
                if assignee_user_id is not None:
                    if use_username:
                        base_conditions.append(or_(
                            # Новый формат: JSONB (@> оператор)
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                            # Legacy fallback
                            Task.to_user_id == assignee_user_id,
                            func.lower(Task.to_) == assignee_at.lower(),
                        ))
                    else:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                        ))
                elif use_username:
                    base_conditions.append(or_(
                        cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                        func.lower(Task.to_) == assignee_at.lower(),
                    ))
                else:
                    return []
                
                stmt = select(Task).where(*base_conditions)

            # Сортировка: waiting-статусы в конце, внутри каждой группы - по времени создания (task_id)
            stmt = stmt.order_by(*_build_task_order_by(direction))

            result = await session.execute(stmt)
            return list(result.scalars().all())
    else:
        # Личный чат с выбором чата "себе 📌": фильтруем только задачи из выбранного чата
        # Для случая chat_id == user_id (себе) показываем задачи только из личного чата
        viewer_chats: List[int] = []
        if viewer_user_id:
            viewer_chats = await get_user_chat_ids(viewer_user_id)
            if not viewer_chats:
                # У viewer'а нет общих групп - нет доступа к задачам
                return []
        
        async with get_session() as session:
            if flt == "current":
                base_conditions = [
                    Task.chat_id == chat_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                ]
                # Дополнительный фильтр по группам viewer'а (если указан и это не "себе")
                if viewer_chats and chat_id not in viewer_chats and chat_id != user_id:
                    # Если chat_id не в списке viewer_chats и это не личный чат - фильтруем
                    base_conditions.append(Task.chat_id.in_(viewer_chats))
                
                # Добавляем условие по адресату: assignees (JSONB) + legacy
                if assignee_user_id is not None:
                    if use_username:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                            func.lower(Task.to_) == assignee_at.lower(),
                        ))
                    else:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                        ))
                elif use_username:
                    base_conditions.append(or_(
                        cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                        func.lower(Task.to_) == assignee_at.lower(),
                    ))
                else:
                    return []
                
                stmt = select(Task).where(*base_conditions)
            elif flt == "overdue":
                now_local = datetime.now().astimezone()
                base_conditions = [
                    Task.chat_id == chat_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                    Task.expiration != None,
                    Task.expiration < now_local,
                ]
                # Дополнительный фильтр по группам viewer'а (если указан и это не "себе")
                if viewer_chats and chat_id not in viewer_chats and chat_id != user_id:
                    base_conditions.append(Task.chat_id.in_(viewer_chats))
                
                # Добавляем условие по адресату: assignees (JSONB) + legacy
                if assignee_user_id is not None:
                    if use_username:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                            func.lower(Task.to_) == assignee_at.lower(),
                        ))
                    else:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                        ))
                elif use_username:
                    base_conditions.append(or_(
                        cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                        func.lower(Task.to_) == assignee_at.lower(),
                    ))
                else:
                    return []
                
                stmt = select(Task).where(*base_conditions)
            elif flt == "done":
                base_conditions = [
                    Task.chat_id == chat_id,
                    Task.status == "done",
                ]
                # Дополнительный фильтр по группам viewer'а (если указан и это не "себе")
                if viewer_chats and chat_id not in viewer_chats and chat_id != user_id:
                    base_conditions.append(Task.chat_id.in_(viewer_chats))
                
                # Добавляем условие по адресату: assignees (JSONB) + legacy
                if assignee_user_id is not None:
                    if use_username:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                            func.lower(Task.to_) == assignee_at.lower(),
                        ))
                    else:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                        ))
                elif use_username:
                    base_conditions.append(or_(
                        cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                        func.lower(Task.to_) == assignee_at.lower(),
                    ))
                else:
                    return []
                
                stmt = select(Task).where(*base_conditions)
            elif flt == "urgent":
                now_local = datetime.now().astimezone()
                start_today = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
                end_tomorrow = start_today + timedelta(days=2)
                base_conditions = [
                    Task.chat_id == chat_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                    Task.expiration != None,
                    Task.expiration >= start_today,
                    Task.expiration < end_tomorrow,
                ]
                # Дополнительный фильтр по группам viewer'а (если указан и это не "себе")
                if viewer_chats and chat_id not in viewer_chats and chat_id != user_id:
                    base_conditions.append(Task.chat_id.in_(viewer_chats))
                
                # Добавляем условие по адресату: assignees (JSONB) + legacy
                if assignee_user_id is not None:
                    if use_username:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                            func.lower(Task.to_) == assignee_at.lower(),
                        ))
                    else:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                        ))
                elif use_username:
                    base_conditions.append(or_(
                        cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                        func.lower(Task.to_) == assignee_at.lower(),
                    ))
                else:
                    return []
                
                stmt = select(Task).where(*base_conditions)
            else:
                base_conditions = [
                    Task.chat_id == chat_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                ]
                # Дополнительный фильтр по группам viewer'а (если указан и это не "себе")
                if viewer_chats and chat_id not in viewer_chats and chat_id != user_id:
                    base_conditions.append(Task.chat_id.in_(viewer_chats))
                
                # Добавляем условие по адресату: assignees (JSONB) + legacy
                if assignee_user_id is not None:
                    if use_username:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                            func.lower(Task.to_) == assignee_at.lower(),
                        ))
                    else:
                        base_conditions.append(or_(
                            cast(Task.assignees, JSONB).op('@>')(cast([{"user_id": assignee_user_id}], JSONB)),
                            Task.to_user_id == assignee_user_id,
                        ))
                elif use_username:
                    base_conditions.append(or_(
                        cast(Task.assignees, JSONB).op('@>')(cast([{"username": assignee_at}], JSONB)),
                        func.lower(Task.to_) == assignee_at.lower(),
                    ))
                else:
                    return []
                
                stmt = select(Task).where(*base_conditions)
            
            # Сортировка: waiting-статусы в конце, внутри каждой группы - по времени создания (task_id)
            stmt = stmt.order_by(*_build_task_order_by(direction))

            result = await session.execute(stmt)
            return list(result.scalars().all())


async def fetch_manager_tasks_strict(
    chat_id: int,
    user_id: int,
    task_filter: str | None = None,
    sort_dir: str | None = None,
) -> List[Task]:
    flt = task_filter or "current"
    direction = (sort_dir or "desc").lower()

    if user_id != chat_id:
        # Обычная группа: фильтруем по chat_id и user_id
        async with get_session() as session:
            if flt == "current":
                stmt = select(Task).where(
                    Task.chat_id == chat_id,
                    Task.user == user_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                )
            elif flt == "overdue":
                now_local = datetime.now().astimezone()
                stmt = select(Task).where(
                    Task.chat_id == chat_id,
                    Task.user == user_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                    Task.expiration != None,
                    Task.expiration < now_local,
                )
            elif flt == "done":
                stmt = select(Task).where(
                    Task.chat_id == chat_id,
                    Task.user == user_id,
                    Task.status == "done",
                )
            elif flt == "urgent":
                now_local = datetime.now().astimezone()
                start_today = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
                end_tomorrow = start_today + timedelta(days=2)
                stmt = select(Task).where(
                    Task.chat_id == chat_id,
                    Task.user == user_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                    Task.expiration != None,
                    Task.expiration >= start_today,
                    Task.expiration < end_tomorrow,
                )
            else:
                stmt = select(Task).where(
                    Task.chat_id == chat_id,
                    Task.user == user_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                )

            # Сортировка: waiting-статусы в конце, внутри каждой группы - по времени создания (task_id)
            stmt = stmt.order_by(*_build_task_order_by(direction))

            result = await session.execute(stmt)
            return list(result.scalars().all())
    else:
        # Личный чат с выбором "себе 📌": показываем задачи, которые пользователь поставил себе
        # Фильтруем по Task.chat_id == user_id (задачи только из личного чата)
        async with get_session() as session:
            if flt == "current":
                stmt = select(Task).where(
                    Task.chat_id == user_id,
                    Task.user == user_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                )
            elif flt == "overdue":
                now_local = datetime.now().astimezone()
                stmt = select(Task).where(
                    Task.chat_id == user_id,
                    Task.user == user_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                    Task.expiration != None,
                    Task.expiration < now_local,
                )
            elif flt == "done":
                stmt = select(Task).where(
                    Task.chat_id == user_id,
                    Task.user == user_id,
                    Task.status == "done",
                )
            elif flt == "urgent":
                now_local = datetime.now().astimezone()
                start_today = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
                end_tomorrow = start_today + timedelta(days=2)
                stmt = select(Task).where(
                    Task.chat_id == user_id,
                    Task.user == user_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                    Task.expiration != None,
                    Task.expiration >= start_today,
                    Task.expiration < end_tomorrow,
                )
            else:
                stmt = select(Task).where(
                    Task.chat_id == user_id,
                    Task.user == user_id,
                    Task.status.in_(["active", "done_waiting", "deadline_waiting", "cancel_waiting"]),
                )

            # Сортировка: waiting-статусы в конце, внутри каждой группы - по времени создания (task_id)
            stmt = stmt.order_by(*_build_task_order_by(direction))

            result = await session.execute(stmt)
            return list(result.scalars().all())
    

async def set_task_status_changing_for_user(task_id: int, user_id: int) -> None:
    """Глобально по пользователю переключить changing-статусы и поставить changing:{user_id} для task_id.

    Алгоритм:
      1) Все задачи со статусом changing:{user_id} перевести в active
      2) Для текущей задачи выставить статус changing:{user_id}

    Выполняется в одной сессии/транзакции (get_session коммитит снаружи).
    """
    changing_status = f"changing:{user_id}"
    async with get_session() as session:
        try:
            # 1) Сбросить ранее захваченные changing:{user_id}
            await session.execute(
                update(Task)
                .where(Task.status == changing_status)
                .values(status="active")
            )
            # 2) Установить новый changing:{user_id} для конкретной задачи
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(status=changing_status)
            )
            # Метрика (не критично, не ломаем поток при ошибке)
            try:
                await record_task_event(
                    session,
                    event_type="status_changed",
                    task_id=task_id,
                    user_id=user_id,
                    status=changing_status,
                    source="services.tasks",
                    payload={"action": "set_task_status_changing_for_user"},
                    created_at=datetime.now().astimezone(),
                )
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"set_task_status_changing_for_user failed: {e}")
            raise
