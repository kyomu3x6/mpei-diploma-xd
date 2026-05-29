"""Узлы графа для принятия решений (decision nodes)."""

import time
from typing import Optional, Dict, Any

from sqlalchemy import select, update

from bot.utils.logger import logger
from bot.services.llm.validator import llm_router_decide
from database.engine import get_session
from database.models import Task, Message as DbMessage

from ..state import RouterState
from ..helpers import log_llm_timing


async def _node_decide_changing(state: RouterState) -> RouterState:
    """Узел проверки changing записи из БД по текущему пользователю.

    Правила:
    - status == "changing" → changing
    - else → none
    """
    logger.info("→ node: decide_changing | msg_id=%s", getattr(state.get("message"), "message_id", None))
    forced_action = str(state.get("forced_action") or "").strip().lower()
    if forced_action == "create_task":
        state["changing_state"] = "none"
        return state

    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None)) if message and getattr(message, "chat", None) else None
        user_id = int(getattr(getattr(message, "from_user", None), "id", None)) if message and getattr(message, "from_user", None) else None
    except Exception:
        chat_id = None
        user_id = None

    state_value: str = "none"

    if chat_id is None or user_id is None:
        state["changing_state"] = state_value
        return state

    try:
        async with get_session() as session:
            stmt = (
                select(Task)
                .where(Task.chat_id == chat_id, Task.status == f"changing:{user_id}")
                .order_by(Task.task_id.desc())
                .limit(1)
            )
            res = await session.execute(stmt)
            task: Optional[Task] = res.scalars().first()

            if task and (task.status or "").strip().lower() == f"changing:{user_id}":
                state_value = "changing"
                state["changing_state"] = state_value
                return state
                
    except Exception as e:
        logger.warning(f"_node_decide_changig error: {e}")
        state_value = "none"
        state["changing_state"] = state_value
        return state


async def _node_decide_reply(state: RouterState) -> RouterState:
    logger.info("→ node: decide_reply | msg_id=%s", getattr(state.get("message"), "message_id", None))
    message = state.get("message")
    if message and message.reply_to_message:
        original = message.reply_to_message
        state["original"] = original
        # Проверяем, относится ли original к какой-либо старой pending-задаче пользователя в этом чате
        try:
            # Извлекаем идентификаторы чата/пользователя и исходного сообщения
            try:
                chat_id = int(getattr(getattr(message, "chat", None), "id", None)) if message and getattr(message, "chat", None) else None
            except Exception:
                chat_id = None
            try:
                user_id = int(getattr(getattr(message, "from_user", None), "id", None)) if message and getattr(message, "from_user", None) else None
            except Exception:
                user_id = None
            try:
                original_id = int(getattr(original, "message_id", None)) if original else None
            except Exception:
                original_id = None

            state["pending_task"] = None
            state["complete_clarification_reply"] = None  # Маркер для ответа на clarification для complete_task
            if chat_id is not None and user_id is not None and original_id is not None:
                async with get_session() as session:
                    # Сначала проверяем pending-задачи (как раньше)
                    stmt = (
                        select(Task)
                        .where(
                            Task.chat_id == chat_id,
                            Task.user == user_id,
                            Task.status == "pending",
                        )
                        .order_by(Task.task_id.desc())
                    )
                    res = await session.execute(stmt)
                    tasks = list(res.scalars().all())
                    for t in tasks:
                        try:
                            pairs = list(t.trigger_and_answer or [])
                        except Exception:
                            pairs = []
                        found = False
                        for pair in pairs:
                            try:
                                trig_id = int(pair.get("trigger_message_id")) if pair and pair.get("trigger_message_id") is not None else None
                            except Exception:
                                trig_id = None
                            try:
                                ans_id = int(pair.get("answer_message_id")) if pair and pair.get("answer_message_id") is not None else None
                            except Exception:
                                ans_id = None
                            if (trig_id is not None and trig_id == original_id) or (ans_id is not None and ans_id == original_id):
                                found = True
                                break
                        if found:
                            logger.info(f"НАШЛИ ОРИГИНАЛ_ПРИНГЛС task_id={t.task_id}")
                            state["pending_task"] = {
                                "task_id": t.task_id,
                                "user": t.user,
                                "chat_id": t.chat_id,
                                "task": t.task,
                                "from_": t.from_,
                                "to_": t.to_,
                                "to_user_id": t.to_user_id,
                                "status": t.status,
                                "priority": t.priority,
                                "expiration": t.expiration.isoformat() if t.expiration else None,
                                "trigger_and_answer": t.trigger_and_answer,
                                "trace": t.trace,
                            }
                            break
                    
                    # Если не нашли в pending, проверяем активные задачи пользователя (где он исполнитель)
                    # для определения ответа на clarification для complete_task
                    if not state.get("pending_task"):
                        from bot.services.tasks.task_queries import fetch_user_tasks_strict
                        try:
                            # Получаем username пользователя
                            username = None
                            try:
                                if message and hasattr(message, "from_user") and message.from_user:
                                    username = getattr(message.from_user, "username", None)
                            except Exception:
                                pass
                            
                            # Получаем активные задачи пользователя (где он исполнитель)
                            user_tasks = await fetch_user_tasks_strict(
                                chat_id=chat_id,
                                user_id=user_id,
                                assignee_username=username or "",
                                task_filter="current",
                                sort_dir="desc",
                                assignee_user_id=user_id,
                            )
                            
                            # Проверяем trigger_and_answer каждой задачи
                            for t in user_tasks:
                                try:
                                    pairs = list(getattr(t, "trigger_and_answer", None) or [])
                                except Exception:
                                    pairs = []
                                for pair in pairs:
                                    try:
                                        ans_id = int(pair.get("answer_message_id")) if pair and pair.get("answer_message_id") is not None else None
                                    except Exception:
                                        ans_id = None
                                    # Проверяем, есть ли маркер complete_clarification в паре
                                    is_complete_clarification = pair.get("complete_clarification") == True
                                    if ans_id is not None and ans_id == original_id and is_complete_clarification:
                                        logger.info(f"НАШЛИ ОТВЕТ НА CLARIFICATION ДЛЯ COMPLETE_TASK task_id={t.task_id}")
                                        state["complete_clarification_reply"] = True
                                        # Передаём исходное сообщение пользователя (как pending_task для create_task)
                                        state["complete_clarification_trigger_text"] = (pair.get("original_trigger_text") or "").strip()
                                        break
                                    elif ans_id is not None and ans_id == original_id:
                                        # Это может быть ответ на clarification для другой цели, пропускаем
                                        pass
                                if state.get("complete_clarification_reply"):
                                    break
                        except Exception as e:
                            logger.warning(f"_node_decide_reply complete_clarification lookup error: {e}")
        except Exception as e:
            logger.warning(f"_node_decide_reply pending lookup error: {e}")
    return state


async def _node_decide_action(state: RouterState) -> RouterState:
    """Узел, который решает действие через LLM-роутер из validator.py."""
    logger.info("→ node: decide_action | msg_id=%s", getattr(state.get("message"), "message_id", None))
    forced_action = str(state.get("forced_action") or "").strip().lower()
    if forced_action == "create_task":
        state["action"] = "create_task"
        state["router_reasoning"] = "forced_action:create_task"
        return state

    context = state["context"]
    text = (state.get("text") or "").strip()
    try:
        original_pending: Optional[Dict[str, Any]] = state.get("original_pending") or {}
        start_ms = int(time.monotonic() * 1000)
        router_result = await llm_router_decide(text, context, original_pending, state.get("original"))
        duration_ms = int(time.monotonic() * 1000) - start_ms
        
        action = router_result.action
        router_reasoning = router_result.reasoning
        
        await log_llm_timing(
            state=state,
            request_type="router",
            duration_ms=duration_ms,
            success=action is not None,
            openai_processing_ms=router_result.openai_processing_ms,
            x_request_id=router_result.x_request_id,
            model=router_result.model,
            prompt_tokens=router_result.prompt_tokens,
            completion_tokens=router_result.completion_tokens,
        )
        
        state["action"] = action  # может быть None
        state["router_reasoning"] = router_reasoning
        logger.info("🧭 DEBUG: router action=%r, reasoning=%r", action, router_reasoning)
        # Небольшое обращение к БД: сохраняем action и reasoning в таблицу messages
        msg = state.get("message")
        try:
            chat_id = int(getattr(getattr(msg, "chat", None), "id", None)) if msg and getattr(msg, "chat", None) else None
        except Exception:
            chat_id = None
        try:
            msg_id = int(getattr(msg, "message_id", None)) if msg else None
        except Exception:
            msg_id = None
        if chat_id is not None and msg_id is not None:
            try:
                async with get_session() as session:
                    await session.execute(
                        update(DbMessage)
                        .where(
                            DbMessage.chat_id == chat_id,
                            DbMessage.message_id == msg_id,
                        )
                        .values(
                            action=action,
                            router_reasoning=router_reasoning,
                        )
                    )
            except Exception as e:
                logger.warning(f"router decide: store action failed: {e}")
    except Exception as e:
        logger.warning(f"router decide failed: {e}")
        state["action"] = None
    return state


async def _node_decide_pending(state: RouterState) -> RouterState:
    """Узел проверки pending записи из БД по текущему пользователю и чату.

    Правила:
    - если status == "pending" и (task == "Задача в процессе уточнения" или task is NULL) → pending_clarification_or_empty
    - elif status == "pending" → pending_simple
    - elif status == "changing" → changing_simple
    - else → not_pending_or_changing
    """
    logger.info("→ node: decide_pending | msg_id=%s", getattr(state.get("message"), "message_id", None))
    forced_action = str(state.get("forced_action") or "").strip().lower()
    if forced_action == "create_task":
        state["pending_task"] = None
        state["pending_state"] = "not_pending_or_changing"
        return state

    original_pending = state.get("original_pending")
        
    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None)) if message and getattr(message, "chat", None) else None
        user_id = int(getattr(getattr(message, "from_user", None), "id", None)) if message and getattr(message, "from_user", None) else None
    except Exception:
        chat_id = None
        user_id = None

    # Если pending-задача уже найдена ранее (например, по reply),
    # используем информацию из неё и не лезем в БД повторно.
    pending_from_reply = state.get("pending_task")
    if pending_from_reply:
        txt = (pending_from_reply.get("task") or "").strip()
        if (not txt) or (txt == "task_is_being_clarified") or (txt == "task_change_is_being_clarified"):
            state_value = "pending_clarification_or_empty"
        else:
            state_value = "pending_simple"

        # Пробрасываем trace из pending_task в state.trace, если он есть
        try:
            trace_from_pending = pending_from_reply.get("trace")
            if trace_from_pending:
                state["trace"] = trace_from_pending
        except Exception as e:
            logger.warning(f"_node_decide_pending: could not populate trace from pending_task: {e}")

        state["pending_state"] = state_value
        return state

    state_value: str = "not_pending_or_changing"
    # Сбрасываем pending_task по умолчанию, дальше выставим при нахождении pending
    state["pending_task"] = None

    if chat_id is None or user_id is None:
        state["pending_state"] = state_value
        return state

    try:
        async with get_session() as session:
            stmt = (
                select(Task)
                .where(Task.chat_id == chat_id, Task.status == f"changing:{user_id}")
                .order_by(Task.task_id.desc())
                .limit(1)
            )
            res = await session.execute(stmt)
            task: Optional[Task] = res.scalars().first()

            if task and (task.status or "").strip().lower() == f"changing:{user_id}":
                state_value = "changing_simple"
                state["pending_state"] = state_value
                return state
                
    except Exception as e:
        logger.warning(f"_node_decide_pending error: {e}")
        state_value = "not_pending_or_changing"

    try:
        async with get_session() as session:
            stmt = (
                select(Task)
                .where(Task.chat_id == chat_id, Task.user == user_id)
                .order_by(Task.task_id.desc())
                .limit(1)
            )
            res = await session.execute(stmt)
            task: Optional[Task] = res.scalars().first()

            if task and (task.status or "").strip().lower() == "pending":
                txt = (task.task or "").strip()
                if (not txt) or (txt == "task_is_being_clarified") or (txt == "task_change_is_being_clarified"):
                    state_value = "pending_clarification_or_empty"
                else:
                    state_value = "pending_simple"
                # Кладём найденную pending-задачу в state.pending_task и trace в state.trace
                try:
                    state["pending_task"] = {
                        "task_id": task.task_id,
                        "user": task.user,
                        "chat_id": task.chat_id,
                        "task": task.task,
                        "from_": task.from_,
                        "to_": task.to_,
                        "to_user_id": task.to_user_id,
                        "status": task.status,
                        "priority": task.priority,
                        "expiration": task.expiration.isoformat() if task.expiration else None,
                        "trace": task.trace,
                    }
                    if task.trace:
                        state["trace"] = task.trace
                except Exception as e:
                    logger.warning(f"_node_decide_pending: could not populate pending_task/trace: {e}")
            else:
                state_value = "not_pending_or_changing"
    except Exception as e:
        logger.warning(f"_node_decide_pending error: {e}")
        state_value = "not_pending_or_changing"

    state["pending_state"] = state_value
    return state


async def _node_fetch_pending_task(state: RouterState) -> RouterState:
    """Выбрать последнюю pending-задачу пользователя в чате и сохранить все поля в state['pending_task'].
    Больше не используется: данные формируются в _node_decide_pending.
    """
    logger.info("→ node: fetch_pending_task | msg_id=%s", getattr(state.get("message"), "message_id", None))
    # Код выборки pending-задачи перенесён в _node_decide_pending и здесь не требуется.
    # Функция сохранена как заглушка для совместимости графа.
    return state


async def _node_fetch_changing_task(state: RouterState) -> RouterState:
    """Выбрать changing-задачу пользователя в чате и сохранить все поля в state['changing_task']."""
    logger.info("→ node: fetch_changing_task | msg_id=%s", getattr(state.get("message"), "message_id", None))
    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None)) if message and getattr(message, "chat", None) else None
        user_id = int(getattr(getattr(message, "from_user", None), "id", None)) if message and getattr(message, "from_user", None) else None
    except Exception:
        chat_id = None
        user_id = None

    state["changing_task"] = None
    if chat_id is None or user_id is None:
        return state

    try:
        async with get_session() as session:
            stmt = (
                select(Task)
                .where(
                    Task.chat_id == chat_id,
                    Task.status == f"changing:{user_id}",
                )
                .order_by(Task.task_id.desc())
                .limit(1)
            )
            res = await session.execute(stmt)
            task: Optional[Task] = res.scalars().first()
            if task:
                state["changing_task"] = {
                    "task_id": task.task_id,
                    "user": task.user,
                    "chat_id": task.chat_id,
                    "task": task.task,
                    "from_": task.from_,
                    "to_": task.to_,
                    "to_user_id": task.to_user_id,
                    "status": task.status,
                    "priority": task.priority,
                    "expiration": task.expiration.astimezone().isoformat() if task.expiration else None,
                    "trace": task.trace,
                }
                # Загружаем trace в состояние для дальнейшего использования
                if task.trace:
                    state["trace"] = task.trace
    except Exception as e:
        logger.warning(f"_node_fetch_changing_task error: {e}")

    return state
