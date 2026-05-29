"""Прочие узлы графа."""

import asyncio
from typing import Any, Dict

from sqlalchemy import select, update, func, cast, Integer, or_, and_
from aiogram.types import ReactionTypeEmoji

from bot.utils.logger import logger
from bot.services.runtime.registry import (
    try_acquire_clarification_token, 
    release_clarification_token,
    try_acquire_changing_token,
    release_changing_token,
    cancel_active_validation,
)
from bot.services.messaging.group_history import (
    append_group_message,
    get_last_chat_messages,
    get_buffer_cursor,
    get_messages_after_cursor_dict,
)
from bot.services.messaging.messages_store import answer_and_record
from bot.services.infra.locale_loader import get_text
from bot.utils.retry import safe_call
from database.engine import get_session
from database.models import Task, Message as DbMessage, User_group, User_reg, User_new, Group
from bot.services.tasks.task_queries import fetch_manager_tasks_strict, fetch_user_tasks_strict

from ..state import RouterState
from ..helpers import (
    _extract_message_identities,
    _enrich_messages_with_nicknames,
    _get_display_name,
    _get_changing_normalized,
    _parse_deadline_iso,
)


async def _node_collect_group_stats(state: RouterState) -> RouterState:
    """Лёгкий сбор group-метрик для роутера.
    
    Кладёт в state["context"]["group_stats"]:
    - messages_count
    - group_age_seconds
    """
    logger.info("→ node: collect_group_stats | msg_id=%s", getattr(state.get("message"), "message_id", None))
    chat_id, _, _ = _extract_message_identities(state)

    # Гарантируем dict в context
    context = state.get("context") or {}
    if not isinstance(context, dict):
        context = {}

    group_stats: Dict[str, Any] = {
        "messages_count": 0,
        "group_age_seconds": 0,
    }

    if chat_id is None:
        context["group_stats"] = group_stats
        state["context"] = context
        return state

    try:
        from datetime import datetime

        async with get_session() as session:
            row = await session.execute(
                select(Group.time_start)
                .where(Group.tg_chat_id == chat_id)
                .limit(1)
            )
            grp = row.first()
            if grp:
                time_start = grp[0]
                if time_start:
                    try:
                        now = datetime.now().astimezone()
                        # На случай, если time_start naive
                        if getattr(time_start, "tzinfo", None) is None:
                            now = datetime.now()
                        delta = now - time_start
                        group_stats["group_age_seconds"] = int(delta.total_seconds())
                    except Exception as e:
                        logger.warning(f"_node_collect_group_stats: group_age calculation error: {e}")

            # Messages count
            messages_count_row = await session.execute(
                select(func.count(DbMessage.id)).where(DbMessage.chat_id == chat_id)
            )
            group_stats["messages_count"] = messages_count_row.scalar() or 0

    except Exception as e:
        logger.warning(f"_node_collect_group_stats error: {e}")

    context["group_stats"] = group_stats
    state["context"] = context
    return state


async def _node_hard_handler(state: RouterState) -> RouterState:
    """Жесткий хендлер обращения к боту"""
    logger.info("→ node: hard_handler | msg_id=%s", getattr(state.get("message"), "message_id", None))
    try:
        text = (state.get("text") or "").strip()
        lowered = text.lower()
        bot_mentions = (
            "@taskana",
            "@taskanamvpbot",
            "@taskanatestbot",
            "@taskanaenbot",
        )
        is_hard = any(m in lowered for m in bot_mentions)
        state["hard_handler_state"] = "true" if is_hard else "false"
    except Exception as e:
        logger.warning(f"_node_hard_handler error: {e}")
        state["hard_handler_state"] = "false"
    return state


async def _node_clarification_gate(state: RouterState) -> RouterState:
    """Гейт перед веткой clarification_task: пытается захватить токен.

    Если токен уже есть для (chat_id, user_id) → не захватывает и помечает state,
    чтобы условное ребро увело в END.
    """
    logger.info("→ node: clarification_gate | msg_id=%s", getattr(state.get("message"), "message_id", None))
    chat_id, user_id, _ = _extract_message_identities(state)
    acquired = False
    try:
        if chat_id is not None and user_id is not None:
            acquired = await try_acquire_clarification_token(chat_id, user_id)
    except Exception as e:
        logger.warning(f"_node_clarification_gate error: {e}")
        acquired = False
    state["clar_token_acquired"] = acquired
    return state


async def _node_clarification_cleanup(state: RouterState) -> RouterState:
    """Освобождает токен уточнения для (chat_id, user_id), если он был захвачен.

    Узел терминальный для ветки уточнений; безопасен к многократным вызовам.
    """
    logger.info("→ node: clarification_cleanup | msg_id=%s", getattr(state.get("message"), "message_id", None))
    chat_id, user_id, _ = _extract_message_identities(state)
    try:
        if chat_id is not None and user_id is not None:
            await release_clarification_token(chat_id, user_id)
    except Exception as e:
        logger.warning(f"_node_clarification_cleanup error: {e}")
    return state


async def _node_changing_gate(state: RouterState) -> RouterState:
    """Гейт перед веткой изменения задачи: пытается захватить токен.

    Если токен уже есть для (chat_id, user_id) → не захватывает и помечает state,
    чтобы условное ребро увело в END.
    """
    logger.info("→ node: changing_gate | msg_id=%s", getattr(state.get("message"), "message_id", None))
    chat_id, user_id, _ = _extract_message_identities(state)
    acquired = False
    try:
        if chat_id is not None and user_id is not None:
            acquired = await try_acquire_changing_token(chat_id, user_id)
    except Exception as e:
        logger.warning(f"_node_changing_gate error: {e}")
        acquired = False
    state["changing_token_acquired"] = acquired
    return state


async def _node_changing_cleanup(state: RouterState) -> RouterState:
    """Освобождает токен изменения для (chat_id, user_id), если он был захвачен.
    
    Также сбрасывает статус задачи из changing:{user_id} обратно в active,
    если изменение было отменено.

    Узел терминальный для ветки изменений; безопасен к многократным вызовам.
    """
    logger.info("→ node: changing_cleanup | msg_id=%s", getattr(state.get("message"), "message_id", None))
    chat_id, user_id, _ = _extract_message_identities(state)
    try:
        if chat_id is not None and user_id is not None:
            # Сбрасываем статус задачи из changing:{user_id} обратно в active
            changing_status = f"changing:{user_id}"
            try:
                async with get_session() as session:
                    # Находим задачу в статусе changing:{user_id} для данного пользователя в данном чате
                    stmt = (
                        select(Task)
                        .where(
                            Task.chat_id == chat_id,
                            Task.status == changing_status,
                        )
                        .order_by(Task.task_id.desc())
                        .limit(1)
                    )
                    res = await session.execute(stmt)
                    task = res.scalars().first()
                    
                    if task:
                        # Сбрасываем статус обратно в active
                        await session.execute(
                            update(Task)
                            .where(Task.task_id == task.task_id)
                            .values(status="active")
                        )
                        logger.info("_node_changing_cleanup: reset task_id=%s from %s to active", task.task_id, changing_status)
            except Exception as e:
                logger.warning(f"_node_changing_cleanup: failed to reset task status: {e}")
            
            # Освобождаем токен
            await release_changing_token(chat_id, user_id)
    except Exception as e:
        logger.warning(f"_node_changing_cleanup error: {e}")
    return state


async def _refresh_context_chat_history(state: RouterState) -> None:
    """Обновляет chat_history в контексте свежими сообщениями из БД.
    
    Не перезаписывает остальные поля контекста (chat_tasks и т.д.).
    Используется перед валидацией задач для дособора сообщений, 
    поступивших во время выполнения router-запроса.
    """
    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None))
    except Exception:
        chat_id = None
    
    if chat_id is None:
        return
    
    try:
        async with get_session() as session:
            rows = await session.execute(
                select(DbMessage)
                .where(DbMessage.chat_id == chat_id)
                .order_by(DbMessage.date.desc())
                .limit(10)
            )
            db_messages_raw = [
                {
                    "message": m.message,
                    "from_user": m.username,
                    "user_id": m.user_id,
                    "date": m.date.isoformat() if m.date else None,
                    "action": m.action,
                }
                for m in rows.scalars().all()
            ]
            # Обогащаем nickname из User_group
            db_messages = await _enrich_messages_with_nicknames(db_messages_raw, chat_id)
            
            # Обновляем только chat_history, сохраняя остальной контекст
            context = state.get("context") or {}
            if not isinstance(context, dict):
                context = {}
            context["chat_history"] = db_messages
            state["context"] = context
            
            logger.debug("_refresh_context_chat_history: updated chat_history with %d messages", len(db_messages))
    except Exception as e:
        logger.warning(f"_refresh_context_chat_history error: {e}")


async def _node_context_collector(state: RouterState) -> RouterState:
    """Узел сбора контекста."""
    logger.info("→ node: context_collector | msg_id=%s", getattr(state.get("message"), "message_id", None))
    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None)) if message and getattr(message, "chat", None) else None
        user_id = int(getattr(getattr(message, "from_user", None), "id", None)) if message and getattr(message, "from_user", None) else None
        # Берём обогащенный текст из state["text"] (с user mentions), с fallback на message.text
        text = (state.get("text") or getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()
        username = None
        try:
            u = getattr(getattr(message, "from_user", None), "username", None)
            username = (u or "").strip() or None
        except Exception:
            username = None
        date_unix = None
        try:
            d = getattr(message, "date", None)
            date_unix = int(d.timestamp()) if d else None
        except Exception:
            date_unix = None

        # Сначала берём 10 последних сообщений чата (от всех пользователей)
        last_any_messages = []
        if chat_id is not None:
            try:
                last_any_messages = await get_last_chat_messages(chat_id, limit=10)
            except Exception:
                last_any_messages = []
        # Переводим в хронологический порядок (от старых к новым)
        last_any_messages_chrono = list(reversed(list(last_any_messages)))

        # Зафиксировать курсор сразу после триггера
        cursor0 = 0
        try:
            cursor0 = await get_buffer_cursor(chat_id) if chat_id is not None else 0
        except Exception:
            cursor0 = 0

        # Ждать 10 секунд
        # await asyncio.sleep(10)

        # Новые сообщения после курсора (все пользователи)
        window_messages_tuples = []
        try:
            if chat_id is not None:
                window_messages_with_metadata = await get_messages_after_cursor_dict(chat_id, cursor0)
                # Приводим к (text, username, date)
                window_messages_tuples = [
                    (
                        str(m.get("text") or ""),
                        (m.get("username") if m.get("username") else None),
                        int(m.get("date") or 0),
                    )
                    for m in (window_messages_with_metadata or [])
                ]
        except Exception:
            window_messages_tuples = []

        # Собираем итоговый срез чата: старые→новые
        chat_slice = list(last_any_messages_chrono) + list(window_messages_tuples)

        original_msg = state.get("original")
        original_username = None
        original_text = None
        try:
            if original_msg is not None:
                original_username = getattr(getattr(original_msg, "from_user", None), "username", None)
                original_text = getattr(original_msg, "text", None)
        except Exception:
            original_username = None
            original_text = None

        # Последние 10 сообщений из БД для этого чата
        db_messages = []
        try:
            if chat_id is not None:
                async with get_session() as session:
                    rows = await session.execute(
                        select(DbMessage)
                        .where(DbMessage.chat_id == chat_id)
                        .order_by(DbMessage.date.desc())
                        .limit(10)
                    )
                    db_messages_raw = [
                        {
                            "message": m.message,
                            "from_user": m.username,
                            "user_id": m.user_id,
                            "date": m.date.isoformat() if m.date else None,
                            "action": m.action,
                        }
                        for m in rows.scalars().all()
                    ]
                    # Обогащаем nickname из User_group
                    db_messages = await _enrich_messages_with_nicknames(db_messages_raw, chat_id)
        except Exception:
            db_messages = []

        payload: Dict[str, Any] = {
            "text": text,
            "user": await _get_display_name(user_id, username, chat_id),
            "date": date_unix,
            "replied_message": (
                f"username: {original_username or ''} message: {original_text or ''}"
            ),
            "chat_history": db_messages
        }

        state["context"] = payload
        return state
    except Exception as e:
        logger.warning(f"_node_context_collector error: {e}")
        return state


async def _node_collect_user_tasks(state: RouterState) -> RouterState:
    """Узел сбора задач пользователя для контекста роутера.
    
    Собирает:
    1. Задачи, поставленные пользователем (где user == user_id)
    2. Задачи, поставленные пользователю (где to_user_id == user_id или to_ соответствует username)
    """
    logger.info("→ node: collect_user_tasks | msg_id=%s", getattr(state.get("message"), "message_id", None))
    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None)) if message and getattr(message, "chat", None) else None
        user_id = int(getattr(getattr(message, "from_user", None), "id", None)) if message and getattr(message, "from_user", None) else None
        username = None
        try:
            u = getattr(getattr(message, "from_user", None), "username", None)
            username = (u or "").strip() or ""
        except Exception:
            username = ""

        # Получаем список активных задач, связанных с пользователем
        chat_tasks = []
        try:
            if chat_id is not None and user_id is not None:
                # Получаем задачи двумя способами:
                # 1. Задачи, поставленные пользователем (Task.user == user_id)
                # 2. Задачи, поставленные пользователю (Task.to_user_id == user_id или Task.to_ соответствует username)
                # Для личных чатов (chat_id == user_id) также получаем задачи обоими способами,
                # так как могут быть задачи, назначенные пользователю другим пользователем
                
                # 1. Задачи, поставленные пользователем
                try:
                    manager_tasks = await fetch_manager_tasks_strict(
                        chat_id=chat_id,
                        user_id=user_id,
                        task_filter="current",
                        sort_dir="desc"
                    )
                    for task in manager_tasks:
                        chat_tasks.append({
                            "task_id": task.task_id,
                            "task": task.task,
                            "from": task.from_,
                            "to": task.to_,
                            "status": task.status,
                            "priority": task.priority,
                            "deadline": task.expiration.isoformat() if task.expiration else None,
                            "user_id": task.user,  # ID пользователя, который создал задачу
                        })
                except Exception as e:
                    logger.warning(f"_node_collect_user_tasks: failed to fetch manager tasks for user {user_id}: {e}")
                
                # 2. Задачи, поставленные пользователю
                try:
                    # Для личных чатов не передаем viewer_user_id, чтобы избежать проблем с фильтрацией
                    # Для групповых чатов viewer_user_id не нужен
                    assignee_tasks = await fetch_user_tasks_strict(
                        chat_id=chat_id,
                        user_id=user_id,
                        assignee_username=username,
                        task_filter="current",
                        sort_dir="desc",
                        assignee_user_id=user_id,
                        viewer_user_id=None,  # Не передаем viewer_user_id, чтобы получить все задачи из чата
                    )
                    for task in assignee_tasks:
                        # Проверяем, не добавили ли мы уже эту задачу (может быть дубликат)
                        task_ids = {t["task_id"] for t in chat_tasks}
                        if task.task_id not in task_ids:
                            chat_tasks.append({
                                "task_id": task.task_id,
                                "task": task.task,
                                "from": task.from_,
                                "to": task.to_,
                                "status": task.status,
                                "priority": task.priority,
                                "deadline": task.expiration.isoformat() if task.expiration else None,
                                "user_id": task.user,  # ID пользователя, который создал задачу
                            })
                except Exception as e:
                    logger.warning(f"_node_collect_user_tasks: failed to fetch assignee tasks for user {user_id}: {e}")
        except Exception as e:
            logger.warning(f"_node_collect_user_tasks: failed to fetch user tasks: {e}")

        # Добавляем задачи в контекст
        context = state.get("context") or {}
        if not isinstance(context, dict):
            context = {}
        context["chat_tasks"] = chat_tasks
        state["context"] = context
    except Exception as e:
        logger.warning(f"_node_collect_user_tasks error: {e}")
    return state


async def _node_cancel_pending(state: RouterState) -> RouterState:
    """Отменяет активную валидацию или последнюю pending-задачу.
    
    Логика:
    1. Сначала проверяем, идёт ли активная валидация для этого пользователя
    2. Если да - отменяем её, удаляем "Думаю..." и ставим реакцию 👍
    3. Если нет - отменяем последнюю pending-задачу (существующая логика)
    """
    logger.info("→ node: cancel_pending | msg_id=%s", getattr(state.get("message"), "message_id", None))
    msg = state.get("message")
    # Извлекаем chat_id и user_id из сообщения
    try:
        chat_id = int(getattr(getattr(msg, "chat", None), "id", None)) if msg and getattr(msg, "chat", None) else None
        user_id = int(getattr(getattr(msg, "from_user", None), "id", None)) if msg and getattr(msg, "from_user", None) else None
    except Exception:
        chat_id = None
        user_id = None

    if chat_id is None or user_id is None:
        return state

    # ШАГ 1: Проверяем активную валидацию
    validation = await cancel_active_validation(chat_id, user_id)
    if validation:
        # Удаляем сообщение "Думаю..."
        if validation.thinking_message:
            try:
                delete_method = getattr(validation.thinking_message, "delete", None)
                if callable(delete_method):
                    await safe_call(delete_method)
                logger.info("cancel_pending: deleted thinking message for %s validation", validation.validation_type)
            except Exception as e:
                logger.warning(f"cancel_pending: failed to delete thinking message: {e}")
        
        # Ставим реакцию 👍
        await _set_reaction_like(msg)
        
        logger.info("cancel_pending: cancelled active validation type=%s", validation.validation_type)
        return state

    # ШАГ 2: Фолбек - отменяем pending задачу (существующая логика)
    try:
        async with get_session() as session:
            stmt = (
                select(Task)
                .where(
                    Task.chat_id == chat_id,
                    Task.user == user_id,
                    Task.status == "pending",
                )
                .order_by(Task.task_id.desc())
                .limit(1)
            )
            res = await session.execute(stmt)
            task = res.scalars().first()
            if task:
                await session.execute(
                    update(Task)
                    .where(Task.task_id == task.task_id)
                    .values(status="ignored")
                )
                state["updated_task_id"] = task.task_id
                state["updated_task_status"] = "ignored"
                logger.info("cancel_pending: task_id=%s set to ignored", task.task_id)
    except Exception as e:
        logger.warning(f"_node_cancel_pending DB error: {e}")

    # Ставим реакцию на сообщение пользователя как подтверждение
    await _set_reaction_like(msg)

    return state


async def _set_reaction_like(msg) -> None:
    """Вспомогательная функция для установки реакции 👍 на сообщение."""
    try:
        if msg is not None:
            bot = getattr(msg, "bot", None)
            if bot and hasattr(bot, "set_message_reaction") and getattr(msg, "chat", None):
                try:
                    await safe_call(
                        bot.set_message_reaction,
                        chat_id=int(msg.chat.id),
                        message_id=int(getattr(msg, "message_id", 0) or 0),
                        reaction=[ReactionTypeEmoji(emoji="👍")],
                        is_big=False,
                    )
                except Exception:
                    # Фоллбэк: отправим короткое подтверждение
                    try:
                        await safe_call(msg.reply, "👍")
                    except Exception:
                        pass
            else:
                try:
                    await safe_call(msg.reply, "👍")
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"_set_reaction_like error: {e}")


async def _node_collect_helper_context(state: RouterState) -> RouterState:
    """Собирает контекст для helper-агента.
    
    Собирает:
    - members_count: количество участников группы минус бот (groups.members_count - 1)
    - reacted_users_count: количество активных пользователей (COUNT(users_group))
    - active_users: список активных пользователей [{tg_user_id, username, nickname}]
    - group_age_seconds: время с момента добавления бота (now - groups.time_start)
    - messages_count: количество сообщений в чате (COUNT(messages))
    """
    logger.info("→ node: collect_helper_context | msg_id=%s", getattr(state.get("message"), "message_id", None))
    
    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None)) if message and getattr(message, "chat", None) else None
    except Exception:
        chat_id = None
    
    # Инициализируем helper_context пустым словарём
    helper_ctx: Dict[str, Any] = {
        "members_count": 0,
        "reacted_users_count": 0,
        "group_age_seconds": 0,
        "messages_count": 0,
        "active_users": [],  # Список активных пользователей [{tg_user_id, username, nickname}]
        # JSON-метрики для helper-промпта (см. locale/ru/prompts.yaml {main_metrics})
        "main_metrics": {
            "count_of_people": 0,
            "count_of_known_users": 0,
            "count_of_active_users": 0,
            "count_of_users_in_pm": 0,
        },
    }
    
    if chat_id is None:
        state["helper_context"] = helper_ctx
        return state
    
    try:
        from datetime import datetime
        
        async with get_session() as session:
            # 1. Получаем данные из таблицы Group
            group_row = await session.execute(
                select(
                    Group.members_count,
                    Group.time_start,
                )
                .where(Group.tg_chat_id == chat_id)
                .limit(1)
            )
            group_data = group_row.first()

            if group_data:
                # Вычитаем 1 из members_count, потому что туда входит сам бот
                raw_members_count = group_data[0] or 0
                helper_ctx["members_count"] = max(0, raw_members_count - 1)

                # Рассчитываем group_age_seconds
                time_start = group_data[1]
                if time_start:
                    try:
                        now = datetime.now().astimezone()
                        delta = now - time_start
                        helper_ctx["group_age_seconds"] = int(delta.total_seconds())
                    except Exception as e:
                        logger.warning(f"_node_collect_helper_context: group_age calculation error: {e}")
            
            # 2. Количество отреагировавших (записи в User_group для этого чата) и список пользователей
            # Бот не должен быть в User_group, так что не вычитаем
            users_rows = await session.execute(
                select(User_group.tg_user_id, User_group.username, User_group.nickname)
                .where(User_group.chat_id == chat_id)
                .order_by(User_group.created_at.asc())
            )
            users_data = users_rows.all()

            # В users_group возможны дубликаты по (tg_user_id, chat_id).
            # Чтобы не давать LLM противоречивый контекст (reacted_users_count < len(active_users)),
            # дедуплицируем список пользователей по tg_user_id.
            dedup_users: dict[int, Dict[str, Any]] = {}
            for tg_user_id, username, nickname in users_data:
                if tg_user_id is None:
                    continue
                try:
                    uid = int(tg_user_id)
                except Exception:
                    continue

                uname = (username or "").strip() or None
                nname = (nickname or "").strip() or None

                if uid not in dedup_users:
                    dedup_users[uid] = {
                        "tg_user_id": uid,
                        "username": uname,
                        "nickname": nname,
                    }
                    continue

                # Если уже видели пользователя — дополним пропущенные поля
                if dedup_users[uid].get("username") is None and uname:
                    dedup_users[uid]["username"] = uname
                if dedup_users[uid].get("nickname") is None and nname:
                    dedup_users[uid]["nickname"] = nname

            # Уникальные пользователи, которых «знаем» в чате (distinct tg_user_id)
            # Это же используем как reacted_users_count для обратной совместимости.
            known_users_count = len(dedup_users)
            helper_ctx["reacted_users_count"] = known_users_count
            helper_ctx["active_users"] = list(dedup_users.values())

            # 2.1 Сбор main_metrics (онбординг-метрики, которые подставляются в {main_metrics})
            # count_of_people
            count_of_people = int(helper_ctx.get("members_count") or 0)

            # count_of_known_users
            count_of_known_users = known_users_count

            # count_of_active_users:
            # - уникальные авторы задач со статусами active/done/done_waiting (tasks.user)
            # - уникальные «исполнители», которые сдавали (tasks.to_user_id если есть, иначе tasks.to как строка)
            active_keys: set[str] = set()
            try:
                author_statuses = ("active", "done", "done_waiting")
                author_rows = await session.execute(
                    select(Task.user)
                    .where(Task.chat_id == chat_id, Task.status.in_(author_statuses))
                    .distinct()
                )
                for uid in author_rows.scalars().all():
                    if uid is None:
                        continue
                    try:
                        active_keys.add(f"id:{int(uid)}")
                    except Exception:
                        # на всякий случай — не ломаем сбор метрик
                        continue

                assignee_statuses = ("done", "done_waiting")
                assignee_rows = await session.execute(
                    select(Task.to_user_id, Task.to_)
                    .where(Task.chat_id == chat_id, Task.status.in_(assignee_statuses))
                    .distinct()
                )
                for to_user_id, to_str in assignee_rows.all():
                    if to_user_id is not None:
                        try:
                            active_keys.add(f"id:{int(to_user_id)}")
                            continue
                        except Exception:
                            pass
                    s = (to_str or "").strip()
                    if s:
                        active_keys.add(f"to:{s}")
            except Exception as e:
                logger.warning(f"_node_collect_helper_context: active users calculation error: {e}")

            count_of_active_users = len(active_keys)

            # count_of_users_in_pm: уникальные users_reg по chat_id (групповой chat_id)
            count_of_users_in_pm = 0
            try:
                pm_ids: set[int] = set()

                # 1) База: пользователи, которые запускали бота по deep-link именно из этого чата
                pm_base_rows = await session.execute(
                    select(User_reg.tg_user_id).where(User_reg.chat_id == chat_id).distinct()
                )
                for uid in pm_base_rows.scalars().all():
                    if uid is None:
                        continue
                    try:
                        pm_ids.add(int(uid))
                    except Exception:
                        continue

                # 2) Расширение: берём известных пользователей чата (users_group) и проверяем их по users_new/users_reg
                known_ids = list(dedup_users.keys())
                if known_ids:
                    # Чтобы не упираться в лимиты параметров/IN, порежем больший список на чанки
                    chunk_size = 1000
                    for i in range(0, len(known_ids), chunk_size):
                        chunk = known_ids[i : i + chunk_size]
                        if not chunk:
                            continue

                        # 2.1) users_new: любой /start в ЛС
                        new_rows = await session.execute(
                            select(User_new.tg_user_id).where(User_new.tg_user_id.in_(chunk)).distinct()
                        )
                        for uid in new_rows.scalars().all():
                            if uid is None:
                                continue
                            try:
                                pm_ids.add(int(uid))
                            except Exception:
                                continue

                        # 2.2) users_reg: запуск по deep-link из любого чата
                        reg_any_rows = await session.execute(
                            select(User_reg.tg_user_id).where(User_reg.tg_user_id.in_(chunk)).distinct()
                        )
                        for uid in reg_any_rows.scalars().all():
                            if uid is None:
                                continue
                            try:
                                pm_ids.add(int(uid))
                            except Exception:
                                continue

                count_of_users_in_pm = len(pm_ids)
            except Exception as e:
                logger.warning(f"_node_collect_helper_context: users_in_pm calculation error: {e}")

            helper_ctx["main_metrics"] = {
                "count_of_people": count_of_people,
                "count_of_known_users": count_of_known_users,
                "count_of_active_users": count_of_active_users,
                "count_of_users_in_pm": count_of_users_in_pm,
            }
            
            # 3. Количество сообщений в таблице messages для этого чата
            messages_count_row = await session.execute(
                select(func.count(DbMessage.id)).where(DbMessage.chat_id == chat_id)
            )
            helper_ctx["messages_count"] = messages_count_row.scalar() or 0

            # 4) Доп. контекст: traces из messages (pipeline_notify_message / help)
            # Лимиты: последние 3 каждого типа (согласно договорённости).
            traces: Dict[str, Any] = {
                "pipeline_notify_messages": [],
                "help_messages": [],
            }

            def _msg_to_dict(m: DbMessage) -> Dict[str, Any]:
                return {
                    "id": getattr(m, "id", None),
                    "chat_id": m.chat_id,
                    "message_id": m.message_id,
                    "user_id": m.user_id,
                    "username": m.username,
                    "date": m.date.isoformat() if m.date else None,
                    "message": m.message,
                    "action": m.action,
                    "onboarding_stage": m.onboarding_stage,
                    "original": m.original,
                }

            async def _fetch_after_this(anchor: DbMessage, limit: int = 5) -> list[Dict[str, Any]]:
                if not anchor or not anchor.date:
                    return []
                stmt = (
                    select(DbMessage)
                    .where(
                        DbMessage.chat_id == chat_id,
                        or_(
                            DbMessage.date > anchor.date,
                            and_(DbMessage.date == anchor.date, DbMessage.id > anchor.id),
                        ),
                    )
                    .order_by(DbMessage.date.asc(), DbMessage.id.asc())
                    .limit(limit)
                )
                rows = await session.execute(stmt)
                return [_msg_to_dict(x) for x in rows.scalars().all()]

            async def _fetch_replies_to(anchor_message_id: int, limit: int = 20) -> list[Dict[str, Any]]:
                if not anchor_message_id:
                    return []
                stmt = (
                    select(DbMessage)
                    .where(
                        DbMessage.chat_id == chat_id,
                        DbMessage.original["message_id"].as_integer() == int(anchor_message_id),
                    )
                    .order_by(DbMessage.date.asc(), DbMessage.id.asc())
                    .limit(limit)
                )
                rows = await session.execute(stmt)
                return [_msg_to_dict(x) for x in rows.scalars().all()]

            # Bot user_id (для поиска ответа бота на help-trigger)
            bot_user_id = None
            try:
                bot_obj = getattr(message, "bot", None)
                bot_user_id = int(getattr(bot_obj, "id", None)) if bot_obj is not None else None
            except Exception:
                bot_user_id = None

            # 4.1 pipeline_notify_message: messages.onboarding_stage IS NOT NULL
            pipeline_rows = await session.execute(
                select(DbMessage)
                .where(
                    DbMessage.chat_id == chat_id,
                    DbMessage.onboarding_stage.is_not(None),
                )
                .order_by(DbMessage.date.desc(), DbMessage.id.desc())
                .limit(3)
            )
            pipeline_msgs = pipeline_rows.scalars().all()
            for anchor in pipeline_msgs:
                trace_obj = {
                    "message": _msg_to_dict(anchor),
                    "after_this": await _fetch_after_this(anchor, limit=5),
                    "reply": await _fetch_replies_to(anchor.message_id, limit=20),
                }
                traces["pipeline_notify_messages"].append(trace_obj)

            # 4.2 help traces: trigger = action='help' (сообщение пользователя),
            # message = ответ бота (reply на trigger), after_this/reply вокруг message
            help_rows = await session.execute(
                select(DbMessage)
                .where(
                    DbMessage.chat_id == chat_id,
                    DbMessage.action == "help",
                )
                .order_by(DbMessage.date.desc(), DbMessage.id.desc())
                .limit(3)
            )
            help_triggers = help_rows.scalars().all()
            for trigger in help_triggers:
                bot_reply = None

                # Ищем ответ бота: сообщение, у которого original.message_id == trigger.message_id
                # и (по возможности) user_id == bot_user_id
                try:
                    base_where = [
                        DbMessage.chat_id == chat_id,
                        DbMessage.original["message_id"].as_integer() == int(trigger.message_id),
                    ]
                    if bot_user_id is not None:
                        rows = await session.execute(
                            select(DbMessage)
                            .where(*base_where, DbMessage.user_id == bot_user_id)
                            .order_by(DbMessage.date.asc(), DbMessage.id.asc())
                            .limit(1)
                        )
                        bot_reply = rows.scalars().first()
                    if bot_reply is None:
                        rows = await session.execute(
                            select(DbMessage)
                            .where(*base_where)
                            .order_by(DbMessage.date.asc(), DbMessage.id.asc())
                            .limit(1)
                        )
                        bot_reply = rows.scalars().first()
                except Exception as e:
                    logger.warning(f"_node_collect_helper_context: help reply lookup error: {e}")
                    bot_reply = None

                if bot_reply is not None:
                    trace_obj = {
                        "trigger": _msg_to_dict(trigger),
                        "message": _msg_to_dict(bot_reply),
                        "after_this": await _fetch_after_this(bot_reply, limit=5),
                        "reply": await _fetch_replies_to(bot_reply.message_id, limit=20),
                    }
                else:
                    trace_obj = {
                        "trigger": _msg_to_dict(trigger),
                        "message": None,
                        "after_this": [],
                        "reply": [],
                    }
                traces["help_messages"].append(trace_obj)

            helper_ctx["context_traces"] = traces
        
    except Exception as e:
        logger.warning(f"_node_collect_helper_context error: {e}", exc_info=True)
    
    state["helper_context"] = helper_ctx
    return state

