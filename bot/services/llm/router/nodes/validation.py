"""Узлы графа для валидации LLM."""

import time
from typing import Any, Dict, Optional
import asyncio

from sqlalchemy import select

from bot.utils.logger import logger
from bot.services.llm.validator import (
    validate_task_creation,
    validate_task_clarification,
    validate_task_change,
    validate_task_change_clarification,
    validate_task_changing,
    validate_task_complete,
    validate_task_accept,
)
from bot.services.tasks.task_queries import (
    fetch_manager_tasks_strict,
    fetch_user_tasks_strict,
    set_task_status_changing_for_user,
)
from bot.services.runtime.registry import register_validation, unregister_validation
from database.engine import get_session
from database.models import User_group, Task

from ..state import RouterState
from ..helpers import _send_thinking_message, _delete_thinking_message, _send_trash_apology_message, log_llm_timing
from .other import _refresh_context_chat_history


async def _node_validate_task_creation(state: RouterState) -> RouterState:
    """Минимальное обращение к LLM валидации создания задачи, результат в state."""
    logger.info("→ node: validate_task_creation | msg_id=%s", getattr(state.get("message"), "message_id", None))
    
    # Извлекаем chat_id и user_id для регистрации валидации
    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None))
    except Exception:
        chat_id = None
    try:
        user_id = int(getattr(getattr(message, "from_user", None), "id", None))
    except Exception:
        user_id = None
    
    # Регистрируем валидацию
    validation = None
    if chat_id is not None and user_id is not None:
        validation = await register_validation(chat_id, user_id, "creation")
    
    try:
        # Обновляем chat_history свежими сообщениями из БД
        await _refresh_context_chat_history(state)
        
        await _send_thinking_message(state, "llm_router.thinking_task_creation")
        
        # Сохраняем thinking_message в validation для возможности удаления при отмене
        if validation:
            validation.thinking_message = state.get("thinking_message")
        
        try:
            payload: Dict[str, Any] = state.get("context") or {}
            text: str = (payload.get("text") or state.get("text") or "").strip()
            # Передаём список кортежей (text, username, date) напрямую
            chat_slice = payload.get("context") or []
            if not isinstance(chat_slice, list):
                chat_slice = []
            
            # Достаём тройки (username, nickname, tg_user_id) для этого чата
            chat_user_pairs = []
            try:
                if chat_id is not None:
                    async with get_session() as session:
                        rows = await session.execute(
                            select(User_group.username, User_group.nickname, User_group.tg_user_id).where(User_group.chat_id == chat_id)
                        )
                        chat_user_pairs = [(r[0], r[1], r[2]) for r in rows.all()]
            except Exception:
                chat_user_pairs = []

            # Получаем trace из состояния или из задачи
            trace = state.get("trace", {}).get("interactions", []) if state.get("trace") else []
            original_pending = state.get("original_pending") if state.get("original_pending") else []

            # Собираем контекст для LLM:
            # берём уже подготовленный state["context"] и добавляем в него дополнительные поля
            base_context = state.get("context") or {}
            if not isinstance(base_context, dict):
                base_context = {}
            context = dict(base_context)
            context["user_aliases"] = chat_user_pairs
            context["task_trace"] = trace

            # Запускаем LLM-запрос с возможностью отмены
            start_ms = int(time.monotonic() * 1000)
            if validation:
                llm_task = asyncio.create_task(
                    validate_task_creation(text, context, chat_id, chat_user_pairs, trace, original_pending, state.get("original"))
                )
                cancel_wait = asyncio.create_task(validation.cancel_event.wait())
                
                done, pending = await asyncio.wait(
                    {llm_task, cancel_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                
                # Отменяем незавершенные задачи
                for task in pending:
                    task.cancel()
                
                if cancel_wait in done:
                    # Отмена была запрошена
                    logger.info("_node_validate_task_creation: cancelled by user")
                    state["validation_result"] = None
                    state["validation_cancelled"] = True
                    duration_ms = int(time.monotonic() * 1000) - start_ms
                    await log_llm_timing(
                        state=state,
                        request_type="creation_validation",
                        duration_ms=duration_ms,
                        success=False,
                        payload={"from_voice": state.get("from_voice"), "cancelled": True},
                    )
                    return state
                
                # Нормальное завершение
                result = llm_task.result()
            else:
                # Без регистрации (фолбек)
                result = await validate_task_creation(text, context, chat_id, chat_user_pairs, trace, original_pending, state.get("original"))
            
            duration_ms = int(time.monotonic() * 1000) - start_ms
            await log_llm_timing(
                state=state,
                request_type="creation_validation",
                duration_ms=duration_ms,
                success=result is not None,
                payload={"from_voice": state.get("from_voice")},
                openai_processing_ms=getattr(result, "openai_processing_ms", None) if result else None,
                x_request_id=getattr(result, "x_request_id", None) if result else None,
                model=getattr(result, "model", None) if result else None,
                prompt_tokens=getattr(result, "prompt_tokens", None) if result else None,
                completion_tokens=getattr(result, "completion_tokens", None) if result else None,
            )
            
            state["validation_result"] = {
                "is_sufficient": bool(getattr(result, "is_sufficient", False)),
                "present_fields": list(getattr(result, "present_fields", []) or []),
                "missing_fields": list(getattr(result, "missing_fields", []) or []),
                "clarification_question": getattr(result, "clarification_question", None),
                "normalized": dict(getattr(result, "normalized", {}) or {}),
                "reasoning": getattr(result, "reasoning", None),
            }
            logger.info(f"_node_validate_task_creation.state['validation_result']: {state['validation_result']}")
        finally:
            await _delete_thinking_message(state)
            # Снимаем регистрацию валидации
            if chat_id is not None and user_id is not None:
                await unregister_validation(chat_id, user_id)
            
            # Проверяем, не является ли сообщение "мусором" (>2 missing_fields)
            vr = state.get("validation_result") or {}
            try:
                is_sufficient = str(vr.get("is_sufficient")).lower() == "false"
                missing = vr.get("missing_fields") or []
                missing_count = len(missing) if isinstance(missing, list) else 0
                if is_sufficient and missing_count > 2:
                    # Отправляем извинение
                    await _send_trash_apology_message(state)
            except Exception as e:
                logger.warning(f"_node_validate_task_creation trash check error: {e}")
    except Exception as e:
        logger.warning(f"_node_validate_task_creation error: {e}")
        # Снимаем регистрацию при ошибке
        if chat_id is not None and user_id is not None:
            await unregister_validation(chat_id, user_id)
    return state


async def _node_validate_task_clarification(state: RouterState) -> RouterState:
    """Минимальное обращение к LLM валидации уточнения задачи, результат в state."""
    logger.info("→ node: validate_task_clarification | msg_id=%s", getattr(state.get("message"), "message_id", None))
    
    # Извлекаем chat_id и user_id для регистрации валидации
    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None))
    except Exception:
        chat_id = None
    try:
        user_id = int(getattr(getattr(message, "from_user", None), "id", None))
    except Exception:
        user_id = None
    
    # Регистрируем валидацию
    validation = None
    if chat_id is not None and user_id is not None:
        validation = await register_validation(chat_id, user_id, "clarification")
    
    try:
        # Обновляем chat_history свежими сообщениями из БД
        await _refresh_context_chat_history(state)
        
        await _send_thinking_message(state, "llm_router.thinking_task_clarification")
        
        # Сохраняем thinking_message в validation
        if validation:
            validation.thinking_message = state.get("thinking_message")
        
        try:
            payload: Dict[str, Any] = state.get("context") or {}
            text: str = (state.get("text") or "").strip()
            pending_task: Optional[Dict[str, Any]] = state.get("pending_task") or {}
            # Получаем trace из pending_task или из состояния
            trace = []
            if pending_task and pending_task.get("trace"):
                trace = pending_task["trace"].get("interactions", [])
            elif state.get("trace"):
                trace = state["trace"].get("interactions", [])

            # Достаём тройки (username, nickname, tg_user_id) для этого чата
            chat_user_pairs = []
            try:
                if chat_id is not None:
                    async with get_session() as session:
                        rows = await session.execute(
                            select(User_group.username, User_group.nickname, User_group.tg_user_id).where(User_group.chat_id == chat_id)
                        )
                        chat_user_pairs = [(r[0], r[1], r[2]) for r in rows.all()]
            except Exception:
                chat_user_pairs = []
            
            original_pending = state.get("original_pending") if state.get("original_pending") else []

            # Собираем контекст для LLM при уточнении задачи
            # 1) Базовый контекст из state["context"]
            base_context = state.get("context") or {}
            if not isinstance(base_context, dict):
                base_context = {}
            context = dict(base_context)

            # 2) Задача в pending-состоянии (человекочитаемый вид)
            task_fields = {}
            try:
                if pending_task:
                    task_fields = {
                        "task": pending_task.get("task"),
                        "from": pending_task.get("from"),
                        "to": pending_task.get("to"),
                        "status": pending_task.get("status"),
                        "priority": pending_task.get("priority"),
                        "deadline": pending_task.get("expiration"),
                    }
            except Exception:
                task_fields = {}

            context["pending_task"] = task_fields
            context["user_aliases"] = chat_user_pairs
            context["task_trace"] = trace

            # Запускаем LLM-запрос с возможностью отмены
            start_ms = int(time.monotonic() * 1000)
            if validation:
                llm_task = asyncio.create_task(
                    validate_task_clarification(
                        text,
                        context,
                        pending_task,
                        chat_id,
                        chat_user_pairs,
                        trace,
                        original_pending,
                        state.get("original"),
                    )
                )
                cancel_wait = asyncio.create_task(validation.cancel_event.wait())
                
                done, pending = await asyncio.wait(
                    {llm_task, cancel_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                
                # Отменяем незавершенные задачи
                for task in pending:
                    task.cancel()
                
                if cancel_wait in done:
                    # Отмена была запрошена
                    logger.info("_node_validate_task_clarification: cancelled by user")
                    state["clarification_result"] = None
                    state["validation_cancelled"] = True
                    duration_ms = int(time.monotonic() * 1000) - start_ms
                    await log_llm_timing(
                        state=state,
                        request_type="clarification_validation",
                        duration_ms=duration_ms,
                        success=False,
                        payload={"from_voice": state.get("from_voice"), "cancelled": True},
                    )
                    return state
                
                # Нормальное завершение
                result = llm_task.result()
            else:
                # Без регистрации (фолбек)
                result = await validate_task_clarification(
                    text,
                    context,
                    pending_task,
                    chat_id,
                    chat_user_pairs,
                    trace,
                    original_pending,
                    state.get("original"),
                )
            
            duration_ms = int(time.monotonic() * 1000) - start_ms
            await log_llm_timing(
                state=state,
                request_type="clarification_validation",
                duration_ms=duration_ms,
                success=result is not None,
                payload={"from_voice": state.get("from_voice")},
                openai_processing_ms=getattr(result, "openai_processing_ms", None) if result else None,
                x_request_id=getattr(result, "x_request_id", None) if result else None,
                model=getattr(result, "model", None) if result else None,
                prompt_tokens=getattr(result, "prompt_tokens", None) if result else None,
                completion_tokens=getattr(result, "completion_tokens", None) if result else None,
            )
            
            state["clarification_result"] = {
                "is_sufficient": bool(getattr(result, "is_sufficient", False)),
                "present_fields": list(getattr(result, "present_fields", []) or []),
                "missing_fields": list(getattr(result, "missing_fields", []) or []),
                "clarification_question": getattr(result, "clarification_question", None),
                "normalized": dict(getattr(result, "normalized", {}) or {}),
                "reasoning": getattr(result, "reasoning", None),
            }
        finally:
            await _delete_thinking_message(state)
            # Снимаем регистрацию валидации
            if chat_id is not None and user_id is not None:
                await unregister_validation(chat_id, user_id)
            
            # Проверяем, не является ли сообщение "мусором" (>2 missing_fields)
            vr = state.get("clarification_result") or {}
            try:
                is_sufficient = str(vr.get("is_sufficient")).lower() == "false"
                missing = vr.get("missing_fields") or []
                missing_count = len(missing) if isinstance(missing, list) else 0
                if is_sufficient and missing_count > 2:
                    # Отправляем извинение
                    await _send_trash_apology_message(state)
            except Exception as e:
                logger.warning(f"_node_validate_task_clarification trash check error: {e}")
    except Exception as e:
        logger.warning(f"_node_validate_task_clarification error: {e}")
        # Снимаем регистрацию при ошибке
        if chat_id is not None and user_id is not None:
            await unregister_validation(chat_id, user_id)
    return state


async def _node_validate_task_change(state: RouterState) -> RouterState:
    """Валидация изменения задачи: определяет, какую задачу изменить и достаточно ли информации."""
    logger.info("→ node: validate_task_change | msg_id=%s", getattr(state.get("message"), "message_id", None))
    
    # Извлекаем chat_id и user_id для регистрации валидации
    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None))
    except Exception:
        chat_id = None
    try:
        user_id = int(getattr(getattr(message, "from_user", None), "id", None))
    except Exception:
        user_id = None
    
    # Регистрируем валидацию
    validation = None
    if chat_id is not None and user_id is not None:
        validation = await register_validation(chat_id, user_id, "change_validation")
    
    try:
        # Обновляем chat_history свежими сообщениями из БД
        await _refresh_context_chat_history(state)
        
        await _send_thinking_message(state, "llm_router.thinking_task_changing")
        
        # Сохраняем thinking_message в validation
        if validation:
            validation.thinking_message = state.get("thinking_message")
        
        try:
            payload: Dict[str, Any] = state.get("context") or {}
            text: str = (state.get("text") or "").strip()

            if chat_id is None or user_id is None:
                logger.warning("_node_validate_task_change: missing chat_id or user_id")
                state["change_validation_result"] = {
                    "is_sufficient": False,
                    "present_fields": [],
                    "missing_fields": ["task_id"],
                    "clarification_question": "Не удалось определить пользователя",
                    "normalized": {},
                    "reasoning": "Отсутствуют chat_id или user_id",
                }
                return state

            # Получаем список задач пользователя (чью задачу планируется менять)
            user_tasks = []
            try:
                user_tasks = await fetch_manager_tasks_strict(
                    chat_id=chat_id,
                    user_id=user_id,
                    task_filter="current",
                    sort_dir="desc",
                )
            except Exception as e:
                logger.warning(f"_node_validate_task_change: failed to fetch tasks: {e}")

            # Достаём тройки (username, nickname, tg_user_id) для этого чата
            chat_user_pairs = []
            try:
                if chat_id is not None:
                    async with get_session() as session:
                        rows = await session.execute(
                            select(User_group.username, User_group.nickname, User_group.tg_user_id).where(User_group.chat_id == chat_id)
                        )
                        chat_user_pairs = [(r[0], r[1], r[2]) for r in rows.all()]
            except Exception:
                chat_user_pairs = []

            # Получаем trace из состояния
            trace = state.get("trace", {}).get("interactions", []) if state.get("trace") else []
            original_pending = state.get("original_pending") if state.get("original_pending") else []

            # Собираем контекст для LLM
            base_context = state.get("context") or {}
            if not isinstance(base_context, dict):
                base_context = {}
            context = dict(base_context)
            context["user_aliases"] = chat_user_pairs
            context["task_trace"] = trace

            # Запускаем LLM-запрос с возможностью отмены
            start_ms = int(time.monotonic() * 1000)
            if validation:
                llm_task = asyncio.create_task(
                    validate_task_change(
                        text,
                        context,
                        user_tasks,
                        chat_id,
                        chat_user_pairs,
                        trace,
                        original_pending,
                        state.get("original"),
                    )
                )
                cancel_wait = asyncio.create_task(validation.cancel_event.wait())
                
                done, pending = await asyncio.wait(
                    {llm_task, cancel_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                
                # Отменяем незавершенные задачи
                for task in pending:
                    task.cancel()
                
                if cancel_wait in done:
                    # Отмена была запрошена
                    logger.info("_node_validate_task_change: cancelled by user")
                    state["change_validation_result"] = None
                    state["validation_cancelled"] = True
                    duration_ms = int(time.monotonic() * 1000) - start_ms
                    await log_llm_timing(
                        state=state,
                        request_type="change_validation",
                        duration_ms=duration_ms,
                        success=False,
                        payload={"from_voice": state.get("from_voice"), "cancelled": True},
                    )
                    return state
                
                # Нормальное завершение
                result = llm_task.result()
            else:
                # Без регистрации (фолбек)
                result = await validate_task_change(
                    text,
                    context,
                    user_tasks,
                    chat_id,
                    chat_user_pairs,
                    trace,
                    original_pending,
                    state.get("original"),
                )
            
            duration_ms = int(time.monotonic() * 1000) - start_ms
            await log_llm_timing(
                state=state,
                request_type="change_validation",
                duration_ms=duration_ms,
                success=result is not None,
                payload={"from_voice": state.get("from_voice")},
                openai_processing_ms=getattr(result, "openai_processing_ms", None) if result else None,
                x_request_id=getattr(result, "x_request_id", None) if result else None,
                model=getattr(result, "model", None) if result else None,
                prompt_tokens=getattr(result, "prompt_tokens", None) if result else None,
                completion_tokens=getattr(result, "completion_tokens", None) if result else None,
            )
            
            # Сохраняем результат
            change_result = {
                "is_sufficient": bool(getattr(result, "is_sufficient", False)),
                "present_fields": list(getattr(result, "present_fields", []) or []),
                "missing_fields": list(getattr(result, "missing_fields", []) or []),
                "clarification_question": getattr(result, "clarification_question", None),
                "normalized": dict(getattr(result, "normalized", {}) or {}),
                "reasoning": getattr(result, "reasoning", None),
            }
            state["change_validation_result"] = change_result

            # Если удалось определить task_id и информации достаточно, переводим задачу в статус changing
            task_id = change_result.get("normalized", {}).get("task_id")
            if task_id is not None and change_result.get("is_sufficient"):
                try:
                    # Переводим задачу в статус changing
                    await set_task_status_changing_for_user(task_id, user_id)
                    
                    # Сохраняем задачу в state для дальнейшего использования
                    async with get_session() as session:
                        stmt = select(Task).where(Task.task_id == task_id)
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
                            if task.trace:
                                state["trace"] = task.trace
                            logger.info(f"_node_validate_task_change: task_id={task_id} set to changing:{user_id}")
                except Exception as e:
                    logger.warning(f"_node_validate_task_change: failed to set task {task_id} to changing: {e}")

            logger.info(f"_node_validate_task_change.state['change_validation_result']: {change_result}")
        finally:
            await _delete_thinking_message(state)
            # Снимаем регистрацию валидации
            if chat_id is not None and user_id is not None:
                await unregister_validation(chat_id, user_id)
            
            # Проверяем, не является ли сообщение "мусором" (>2 missing_fields)
            vr = state.get("change_validation_result") or {}
            try:
                is_sufficient = str(vr.get("is_sufficient")).lower() == "false"
                missing = vr.get("missing_fields") or []
                missing_count = len(missing) if isinstance(missing, list) else 0
                if is_sufficient and missing_count > 2:
                    # Отправляем извинение
                    await _send_trash_apology_message(state)
            except Exception as e:
                logger.warning(f"_node_validate_task_change trash check error: {e}")
    except Exception as e:
        logger.warning(f"_node_validate_task_change error: {e}")
        # Снимаем регистрацию при ошибке
        if chat_id is not None and user_id is not None:
            await unregister_validation(chat_id, user_id)
    return state


async def _node_validate_task_change_clarification(state: RouterState) -> RouterState:
    """Валидация уточнения для изменения задачи."""
    logger.info("→ node: validate_task_change_clarification | msg_id=%s", getattr(state.get("message"), "message_id", None))
    
    # Извлекаем chat_id и user_id для регистрации валидации
    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None))
    except Exception:
        chat_id = None
    try:
        user_id = int(getattr(getattr(message, "from_user", None), "id", None))
    except Exception:
        user_id = None
    
    # Регистрируем валидацию
    validation = None
    if chat_id is not None and user_id is not None:
        validation = await register_validation(chat_id, user_id, "change_clarification")
    
    try:
        # Обновляем chat_history свежими сообщениями из БД
        await _refresh_context_chat_history(state)
        
        await _send_thinking_message(state, "llm_router.thinking_task_changing")
        
        # Сохраняем thinking_message в validation
        if validation:
            validation.thinking_message = state.get("thinking_message")
        
        try:
            payload: Dict[str, Any] = state.get("context") or {}
            text: str = (state.get("text") or "").strip()
            pending_task: Optional[Dict[str, Any]] = state.get("pending_task") or {}
            # Получаем trace из pending_task или из состояния
            trace = []
            if pending_task and pending_task.get("trace"):
                trace = pending_task["trace"].get("interactions", [])
            elif state.get("trace"):
                trace = state["trace"].get("interactions", [])

            # Достаём тройки (username, nickname, tg_user_id) для этого чата
            chat_user_pairs = []
            try:
                if chat_id is not None:
                    async with get_session() as session:
                        rows = await session.execute(
                            select(User_group.username, User_group.nickname, User_group.tg_user_id).where(User_group.chat_id == chat_id)
                        )
                        chat_user_pairs = [(r[0], r[1], r[2]) for r in rows.all()]
            except Exception:
                chat_user_pairs = []
            
            original_pending = state.get("original_pending") if state.get("original_pending") else []

            # Собираем контекст для LLM при уточнении изменения задачи
            # 1) Базовый контекст из state["context"]
            base_context = state.get("context") or {}
            if not isinstance(base_context, dict):
                base_context = {}
            context = dict(base_context)

            # 2) Задача в pending-состоянии (человекочитаемый вид)
            task_fields = {}
            try:
                if pending_task:
                    task_fields = {
                        "task": pending_task.get("task"),
                        "from": pending_task.get("from"),
                        "to": pending_task.get("to"),
                        "status": pending_task.get("status"),
                        "priority": pending_task.get("priority"),
                        "deadline": pending_task.get("expiration"),
                    }
            except Exception:
                task_fields = {}

            context["pending_task"] = task_fields
            context["user_aliases"] = chat_user_pairs
            context["task_trace"] = trace

            # Запускаем LLM-запрос с возможностью отмены
            start_ms = int(time.monotonic() * 1000)
            if validation:
                llm_task = asyncio.create_task(
                    validate_task_change_clarification(
                        text,
                        context,
                        pending_task,
                        chat_id,
                        chat_user_pairs,
                        trace,
                        original_pending,
                        state.get("original"),
                    )
                )
                cancel_wait = asyncio.create_task(validation.cancel_event.wait())
                
                done, pending = await asyncio.wait(
                    {llm_task, cancel_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                
                # Отменяем незавершенные задачи
                for task in pending:
                    task.cancel()
                
                if cancel_wait in done:
                    # Отмена была запрошена
                    logger.info("_node_validate_task_change_clarification: cancelled by user")
                    state["change_clarification_result"] = None
                    state["validation_cancelled"] = True
                    duration_ms = int(time.monotonic() * 1000) - start_ms
                    await log_llm_timing(
                        state=state,
                        request_type="change_clarification_validation",
                        duration_ms=duration_ms,
                        success=False,
                        payload={"from_voice": state.get("from_voice"), "cancelled": True},
                    )
                    return state
                
                # Нормальное завершение
                result = llm_task.result()
            else:
                # Без регистрации (фолбек)
                result = await validate_task_change_clarification(
                    text,
                    context,
                    pending_task,
                    chat_id,
                    chat_user_pairs,
                    trace,
                    original_pending,
                    state.get("original"),
                )
            
            duration_ms = int(time.monotonic() * 1000) - start_ms
            await log_llm_timing(
                state=state,
                request_type="change_clarification_validation",
                duration_ms=duration_ms,
                success=result is not None,
                payload={"from_voice": state.get("from_voice")},
                openai_processing_ms=getattr(result, "openai_processing_ms", None) if result else None,
                x_request_id=getattr(result, "x_request_id", None) if result else None,
                model=getattr(result, "model", None) if result else None,
                prompt_tokens=getattr(result, "prompt_tokens", None) if result else None,
                completion_tokens=getattr(result, "completion_tokens", None) if result else None,
            )
            
            state["change_clarification_result"] = {
                "is_sufficient": bool(getattr(result, "is_sufficient", False)),
                "present_fields": list(getattr(result, "present_fields", []) or []),
                "missing_fields": list(getattr(result, "missing_fields", []) or []),
                "clarification_question": getattr(result, "clarification_question", None),
                "normalized": dict(getattr(result, "normalized", {}) or {}),
                "reasoning": getattr(result, "reasoning", None),
            }
        finally:
            await _delete_thinking_message(state)
            # Снимаем регистрацию валидации
            if chat_id is not None and user_id is not None:
                await unregister_validation(chat_id, user_id)
            
            # Проверяем, не является ли сообщение "мусором" (>2 missing_fields)
            vr = state.get("change_clarification_result") or {}
            try:
                is_sufficient = str(vr.get("is_sufficient")).lower() == "false"
                missing = vr.get("missing_fields") or []
                missing_count = len(missing) if isinstance(missing, list) else 0
                if is_sufficient and missing_count > 2:
                    # Отправляем извинение
                    await _send_trash_apology_message(state)
            except Exception as e:
                logger.warning(f"_node_validate_task_change_clarification trash check error: {e}")
    except Exception as e:
        logger.warning(f"_node_validate_task_change_clarification error: {e}")
        # Снимаем регистрацию при ошибке
        if chat_id is not None and user_id is not None:
            await unregister_validation(chat_id, user_id)
    return state


async def _node_validate_task_changing(state: RouterState) -> RouterState:
    """Минимальное обращение к LLM валидации уточнения задачи, результат в state."""
    logger.info("→ node: validate_task_changing | msg_id=%s", getattr(state.get("message"), "message_id", None))
    try:
        # Обновляем chat_history свежими сообщениями из БД
        await _refresh_context_chat_history(state)
        
        # Не выводим сообщение "думаю над изменением" здесь, так как оно уже было выведено в _node_validate_task_change
        try:
            message = state.get("message")
            text: str = (state.get("text") or "").strip()
            try:
                chat_id = int(getattr(getattr(message, "chat", None), "id", None))
            except Exception:
                chat_id = None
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
            pld_msg: Dict[str, Any] = {
                "text": text,
                "username": (f"@{username}" if username else None),
                "date": date_unix
            }
            payload: Dict[str, Any] = state.get("context") or {}
            # Передаём список кортежей (text, username, date) напрямую
            chat_slice = payload.get("context") or []
            if not isinstance(chat_slice, list):
                chat_slice = []
            changing_task: Optional[Dict[str, Any]] = state.get("changing_task") or {}
            # Получаем trace из changing_task или из состояния
            trace = []
            if changing_task and changing_task.get("trace"):
                trace = changing_task["trace"].get("interactions", [])
            elif state.get("trace"):
                trace = state["trace"].get("interactions", [])

            # Достаём тройки (username, nickname, tg_user_id) для этого чата
            chat_user_pairs = []
            try:
                if chat_id is not None:
                    async with get_session() as session:
                        rows = await session.execute(
                            select(User_group.username, User_group.nickname, User_group.tg_user_id).where(User_group.chat_id == chat_id)
                        )
                        chat_user_pairs = [(r[0], r[1], r[2]) for r in rows.all()]
            except Exception:
                chat_user_pairs = []
            
            original_pending = state.get("original_pending") if state.get("original_pending") else []
            # Собираем контекст для LLM при изменении задачи
            # 1) Базовый контекст из state["context"]
            base_context = state.get("context") or {}
            if not isinstance(base_context, dict):
                base_context = {}
            context = dict(base_context)

            # 2) Задача в changing-состоянии (человекочитаемый вид)
            task_fields = {}
            try:
                if changing_task:
                    task_fields = {
                        "task": changing_task.get("task"),
                        "from": changing_task.get("from"),
                        "to": changing_task.get("to"),
                        "status": changing_task.get("status"),
                        "priority": changing_task.get("priority"),
                        "deadline": changing_task.get("expiration"),
                    }
            except Exception:
                task_fields = {}

            context["message"] = pld_msg
            context["changing_task"] = task_fields
            context["user_aliases"] = chat_user_pairs
            context["task_trace"] = trace
            
            start_ms = int(time.monotonic() * 1000)
            result = await validate_task_changing(text, context, changing_task, chat_id, chat_user_pairs, trace, original_pending, state.get("original"))
            duration_ms = int(time.monotonic() * 1000) - start_ms
            
            await log_llm_timing(
                state=state,
                request_type="changing_validation",
                duration_ms=duration_ms,
                success=result is not None,
                payload={"from_voice": state.get("from_voice")},
                openai_processing_ms=getattr(result, "openai_processing_ms", None) if result else None,
                x_request_id=getattr(result, "x_request_id", None) if result else None,
                model=getattr(result, "model", None) if result else None,
                prompt_tokens=getattr(result, "prompt_tokens", None) if result else None,
                completion_tokens=getattr(result, "completion_tokens", None) if result else None,
            )
            
            state["changing_result"] = {
                "is_sufficient": bool(getattr(result, "is_sufficient", False)),
                "present_fields": list(getattr(result, "present_fields", []) or []),
                "missing_fields": list(getattr(result, "missing_fields", []) or []),
                "clarification_question": getattr(result, "clarification_question", None),
                "normalized": dict(getattr(result, "normalized", {}) or {}),
                "reasoning": getattr(result, "reasoning", None),
            }
        finally:
            # Не удаляем thinking_message здесь, так как оно не было создано в этом узле
            # Оно будет удалено в _node_validate_task_change после завершения валидации
            pass
    except Exception as e:
        logger.warning(f"_node_validate_task_changing error: {e}")
    return state


async def _node_validate_task_complete(state: RouterState) -> RouterState:
    """Валидация завершения задачи: определяет, какую задачу завершить."""
    logger.info("→ node: validate_task_complete | msg_id=%s", getattr(state.get("message"), "message_id", None))
    try:
        # Обновляем chat_history свежими сообщениями из БД
        await _refresh_context_chat_history(state)
        
        payload: Dict[str, Any] = state.get("context") or {}
        text: str = (state.get("text") or "").strip()
        
        # Извлекаем chat_id и user_id из сообщения
        message = state.get("message")
        try:
            chat_id = int(getattr(getattr(message, "chat", None), "id", None))
        except Exception:
            chat_id = None
        try:
            user_id = int(getattr(getattr(message, "from_user", None), "id", None))
        except Exception:
            user_id = None

        if chat_id is None or user_id is None:
            logger.warning("_node_validate_task_complete: missing chat_id or user_id")
            state["complete_validation_result"] = {
                "is_sufficient": False,
                "present_fields": [],
                "missing_fields": ["task_id"],
                "clarification_question": "Не удалось определить пользователя",
                "normalized": {},
                "reasoning": "Отсутствуют chat_id или user_id",
            }
            return state

        # Получаем задачи, где пользователь — исполнитель или автор (для умной сдачи и для «сдать как автор»)
        user_tasks = []
        try:
            username = None
            try:
                u = getattr(getattr(message, "from_user", None), "username", None)
                username = (u or "").strip() or ""
            except Exception:
                username = ""

            assignee_tasks = await fetch_user_tasks_strict(
                chat_id=chat_id,
                user_id=user_id,
                assignee_username=username,
                task_filter="current",
                sort_dir="desc",
                assignee_user_id=user_id,
            )
            manager_tasks = await fetch_manager_tasks_strict(
                chat_id=chat_id,
                user_id=user_id,
                task_filter="current",
                sort_dir="desc",
            )
            assignee_ids = {t.task_id for t in assignee_tasks}
            user_tasks = list(assignee_tasks) + [t for t in manager_tasks if t.task_id not in assignee_ids]
        except Exception as e:
            logger.warning(f"_node_validate_task_complete: failed to fetch tasks: {e}")

        # Достаём тройки (username, nickname, tg_user_id) для этого чата
        chat_user_pairs = []
        try:
            if chat_id is not None:
                async with get_session() as session:
                    rows = await session.execute(
                        select(User_group.username, User_group.nickname, User_group.tg_user_id).where(User_group.chat_id == chat_id)
                    )
                    chat_user_pairs = [(r[0], r[1], r[2]) for r in rows.all()]
        except Exception:
            chat_user_pairs = []

        # Получаем trace из состояния
        trace = state.get("trace", {}).get("interactions", []) if state.get("trace") else []
        original_pending = state.get("original_pending") if state.get("original_pending") else []

        # Собираем контекст для LLM
        base_context = state.get("context") or {}
        if not isinstance(base_context, dict):
            base_context = {}
        context = dict(base_context)
        context["user_aliases"] = chat_user_pairs
        context["task_trace"] = trace

        start_ms = int(time.monotonic() * 1000)
        complete_clarification_trigger_text = state.get("complete_clarification_trigger_text") or ""
        result = await validate_task_complete(
            text, context, user_tasks, chat_id, chat_user_pairs,
            trace, original_pending, state.get("original"),
            complete_clarification_trigger_text=complete_clarification_trigger_text,
        )
        duration_ms = int(time.monotonic() * 1000) - start_ms
        
        await log_llm_timing(
            state=state,
            request_type="complete_validation",
            duration_ms=duration_ms,
            success=result is not None,
            payload={"from_voice": state.get("from_voice")},
            openai_processing_ms=getattr(result, "openai_processing_ms", None) if result else None,
            x_request_id=getattr(result, "x_request_id", None) if result else None,
            model=getattr(result, "model", None) if result else None,
            prompt_tokens=getattr(result, "prompt_tokens", None) if result else None,
            completion_tokens=getattr(result, "completion_tokens", None) if result else None,
        )
        
        state["complete_validation_result"] = {
            "is_sufficient": bool(getattr(result, "is_sufficient", False)),
            "present_fields": list(getattr(result, "present_fields", []) or []),
            "missing_fields": list(getattr(result, "missing_fields", []) or []),
            "clarification_question": getattr(result, "clarification_question", None),
            "normalized": dict(getattr(result, "normalized", {}) or {}),
            "reasoning": getattr(result, "reasoning", None),
        }
        logger.info(f"_node_validate_task_complete.state['complete_validation_result']: {state['complete_validation_result']}")
    except Exception as e:
        logger.warning(f"_node_validate_task_complete error: {e}")
    return state


async def _node_validate_task_accept(state: RouterState) -> RouterState:
    """Валидация принятия задачи: определяет, какую задачу принять и какого исполнителя."""
    logger.info("→ node: validate_task_accept | msg_id=%s", getattr(state.get("message"), "message_id", None))
    try:
        # Обновляем chat_history свежими сообщениями из БД
        await _refresh_context_chat_history(state)
        
        payload: Dict[str, Any] = state.get("context") or {}
        text: str = (state.get("text") or "").strip()
        
        # Извлекаем chat_id и user_id из сообщения
        message = state.get("message")
        try:
            chat_id = int(getattr(getattr(message, "chat", None), "id", None))
        except Exception:
            chat_id = None
        try:
            user_id = int(getattr(getattr(message, "from_user", None), "id", None))
        except Exception:
            user_id = None

        if chat_id is None or user_id is None:
            logger.warning("_node_validate_task_accept: missing chat_id or user_id")
            state["accept_validation_result"] = {
                "is_sufficient": False,
                "present_fields": [],
                "missing_fields": ["task_id", "executor_user_id"],
                "clarification_question": "Не удалось определить пользователя",
                "normalized": {},
                "reasoning": "Отсутствуют chat_id или user_id",
            }
            return state

        # Получаем список задач автора в статусе done_waiting
        author_tasks = []
        try:
            # Получаем все задачи автора с фильтром "current" (включает done_waiting)
            all_manager_tasks = await fetch_manager_tasks_strict(
                chat_id=chat_id,
                user_id=user_id,
                task_filter="current",
                sort_dir="desc",
            )
            # Фильтруем только задачи в статусе done_waiting
            author_tasks = [task for task in all_manager_tasks if task.status == "done_waiting"]
        except Exception as e:
            logger.warning(f"_node_validate_task_accept: failed to fetch tasks: {e}")

        # Достаём тройки (username, nickname, tg_user_id) для этого чата
        chat_user_pairs = []
        try:
            if chat_id is not None:
                async with get_session() as session:
                    rows = await session.execute(
                        select(User_group.username, User_group.nickname, User_group.tg_user_id).where(User_group.chat_id == chat_id)
                    )
                    chat_user_pairs = [(r[0], r[1], r[2]) for r in rows.all()]
        except Exception:
            chat_user_pairs = []

        # Получаем trace из состояния
        trace = state.get("trace", {}).get("interactions", []) if state.get("trace") else []
        original_pending = state.get("original_pending") if state.get("original_pending") else []

        # Собираем контекст для LLM
        base_context = state.get("context") or {}
        if not isinstance(base_context, dict):
            base_context = {}
        context = dict(base_context)
        context["user_aliases"] = chat_user_pairs
        context["task_trace"] = trace

        start_ms = int(time.monotonic() * 1000)
        result = await validate_task_accept(text, context, author_tasks, chat_id, chat_user_pairs, trace, original_pending, state.get("original"))
        duration_ms = int(time.monotonic() * 1000) - start_ms
        
        await log_llm_timing(
            state=state,
            request_type="accept_validation",
            duration_ms=duration_ms,
            success=result is not None,
            payload={"from_voice": state.get("from_voice")},
            openai_processing_ms=getattr(result, "openai_processing_ms", None) if result else None,
            x_request_id=getattr(result, "x_request_id", None) if result else None,
            model=getattr(result, "model", None) if result else None,
            prompt_tokens=getattr(result, "prompt_tokens", None) if result else None,
            completion_tokens=getattr(result, "completion_tokens", None) if result else None,
        )
        
        state["accept_validation_result"] = {
            "is_sufficient": bool(getattr(result, "is_sufficient", False)),
            "present_fields": list(getattr(result, "present_fields", []) or []),
            "missing_fields": list(getattr(result, "missing_fields", []) or []),
            "clarification_question": getattr(result, "clarification_question", None),
            "normalized": dict(getattr(result, "normalized", {}) or {}),
            "reasoning": getattr(result, "reasoning", None),
        }
        logger.info(f"_node_validate_task_accept.state['accept_validation_result']: {state['accept_validation_result']}")
    except Exception as e:
        logger.warning(f"_node_validate_task_accept error: {e}")
    return state
