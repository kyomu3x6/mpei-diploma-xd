"""Узлы графа для операций с задачами (create/update)."""

from typing import Optional, Dict, Any, Tuple
from datetime import datetime

from sqlalchemy import select, update

from bot.utils.logger import logger
from bot.utils.helpers import escape_html
from bot.services.messaging.group_history import append_group_message
from bot.services.infra.locale_loader import get_text
from bot.services.messaging.messages_store import answer_and_record
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from bot.keyboards.callback_data import ConfirmCallback
from bot.services.analytics.metrics import upsert_user_group, record_from_task, record_task_event
from bot.utils.retry import safe_call
from bot.services.llm.validator import resolve_username, llm_style_creator
from database.engine import get_session
from database.models import Task, Group, User_group

from ..state import RouterState
from ..helpers import (
    _extract_message_identities,
    _get_normalized,
    _get_clarification_normalized,
    _get_changing_normalized,
    _get_change_validation_normalized,
    _parse_deadline_iso,
    _build_from_field,
    _format_assignee_display,
    _update_trace_in_state,
    _style_intro_and_format,
    _notify_assignee_task_changed_dm,
    # Новые хелперы для множественных адресатов
    parse_llm_assignees,
    format_assignees_display,
    extract_primary_assignee,
)
from bot.services.tasks.task_queries import set_task_status_changing_for_user


async def _node_keep_changing(state: RouterState) -> RouterState:
    logger.info("→ node: _node_keep_changing | msg_id=%s", getattr(state.get("message"), "message_id", None))
    # task_id из changing_task
    changing = state.get("changing_task") or {}
    task_id = changing.get("task_id")
    if not task_id:
        logger.warning("_node_keep_changing: missing task_id in state.changing_task")
        return state

    # Идентификаторы
    _, user_id, _ = _extract_message_identities(state)
    msg = state.get("message")

    # Поля из changing_result с аккуратным мерджем поверх changing_task
    changing = state.get("changing_task") or {}
    normalized = _get_changing_normalized(state)
    action = (normalized.get("action") or changing.get("task") or None)
    
    # Обработка assignees (множественные адресаты)
    assignees = parse_llm_assignees(normalized)
    if not assignees and changing.get("assignees"):
        assignees = changing.get("assignees")
    assignee, assignee_user_id = extract_primary_assignee(assignees)
    if not assignee and not assignee_user_id:
        assignee = changing.get("to_")
        assignee_user_id = changing.get("to_user_id")
    
    deadline_src = (normalized.get("deadline") or changing.get("expiration"))
    deadline = _parse_deadline_iso(deadline_src)
    priority = (normalized.get("priority") or changing.get("priority"))
    result = state.get("changing_result") or {}
    llm_question = result.get("clarification_question")
    if not llm_question:
        try:
            llm_question = get_text("llm_router.clarify_fallback_question").format(
                fallback_question=""
            ).strip()
        except Exception:
            llm_question = "Надо уточнить"

    try:
        async with get_session() as session:
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    task=action,
                    assignees=assignees,
                    to_=assignee,  # Legacy-поле
                    to_user_id=assignee_user_id,  # Legacy-поле
                    expiration=deadline,
                    priority=priority,
                )
            )
            state["updated_task_id"] = task_id
            state["updated_task_status"] = f"changing:{user_id}"
            logger.info("_node_keep_changing: keeps task_id=%s changing", task_id)
        reply_to_id = getattr(msg, "message_id", None)
        sent = await answer_and_record(msg, f"{llm_question}", reply_to_message_id=reply_to_id)
        await append_group_message(sent.chat.id, sent.text, sent.date, sent.from_user.id, sent.from_user.username)
    except Exception as e:
        logger.warning(f"_node_keep_changing DB error: {e}")

    return state


async def update_task_fields_in_db(
    task_id: int,
    *,
    task_text: Optional[str] = None,
    assignees: Optional[list] = None,
    assignee: Optional[str] = None,
    assignee_user_id: Optional[int] = None,
    deadline=None,
    priority: Optional[str] = None,
    status: Optional[str] = None,
    trace: Optional[Dict] = None,
) -> None:
    """Обновляет поля задачи в БД через ORM."""
    field_map: Dict[str, Any] = {}
    if task_text is not None:
        field_map["task"] = task_text
    if assignees is not None:
        field_map["assignees"] = assignees
    if assignee is not None:
        field_map["to_"] = assignee
    if assignee_user_id is not None:
        field_map["to_user_id"] = assignee_user_id
    if deadline is not None:
        field_map["expiration"] = deadline
    if priority is not None:
        field_map["priority"] = priority
    if status is not None:
        field_map["status"] = status
    if trace is not None:
        field_map["trace"] = trace
    if not field_map:
        return
    async with get_session() as session:
        task = await session.get(Task, task_id)
        if task is None:
            logger.warning("update_task_fields_in_db: task_id=%s not found", task_id)
            return
        for attr, val in field_map.items():
            setattr(task, attr, val)
    logger.info("update_task_fields_in_db: task_id=%s updated %s", task_id, list(field_map.keys()))



async def _node_update_active_from_changing(state: RouterState) -> RouterState:
    logger.info("→ node: update_active_from_changing | msg_id=%s", getattr(state.get("message"), "message_id", None))
    # task_id из changing_task
    changing = state.get("changing_task") or {}
    task_id = changing.get("task_id")
    if not task_id:
        logger.warning("_node_update_active_from_changing: missing task_id in state.changing_task")
        return state

    # Извлечь идентификаторы из сообщения
    chat_id, user_id, username = _extract_message_identities(state)
    msg = state.get("message")

    # Поля из changing_result с аккуратным мерджем поверх changing_task
    changing = state.get("changing_task") or {}
    normalized = _get_changing_normalized(state)
    action = (normalized.get("action") or changing.get("task") or None)
    
    # Обработка assignees (множественные адресаты)
    assignees = parse_llm_assignees(normalized)
    if not assignees and changing.get("assignees"):
        assignees = changing.get("assignees")
    assignee, assignee_user_id = extract_primary_assignee(assignees)
    if not assignee and not assignee_user_id:
        assignee = changing.get("to_")
        assignee_user_id = changing.get("to_user_id")
    
    deadline_src = (normalized.get("deadline") or changing.get("expiration"))
    deadline = _parse_deadline_iso(deadline_src)
    priority = (normalized.get("priority") or changing.get("priority"))

    # Обновляем trace с результатом изменения
    changing_result = state.get("changing_result", {})
    reasoning = changing_result.get("reasoning", "Задача изменена и активирована")
    _update_trace_in_state(state, state.get("text", ""), f"Задача изменена: {action}", reasoning)

    try:
        await update_task_fields_in_db(
            task_id,
            task_text=action,
            assignees=assignees,
            assignee=assignee,
            assignee_user_id=assignee_user_id,
            status="active",
            deadline=deadline,
            priority=priority,
            trace=state.get("trace"),
        )
        state["updated_task_id"] = task_id
        state["updated_task_status"] = "active"
        priority_line = ""
        if priority:
            try:
                p_norm = str(priority).strip().lower()
                if p_norm not in ("средний", "medium"):
                    priority_tpl = get_text("tasks.task_details_priority")
                    priority_line = "\n" + priority_tpl.format(priority=escape_html(priority))
            except Exception:
                pass
        deadline_line = ""
        if isinstance(deadline, datetime):
            try:
                deadline_tpl = get_text("tasks.task_details_deadline")
                deadline_line = "\n" + deadline_tpl.format(
                    date=deadline.strftime("%d.%m")
                )
            except Exception:
                deadline_line = f"\n{deadline.strftime('%d.%m')}"
        msg_text = await _style_intro_and_format(
            "llm_router.change_success_group_message",
            chat_id,
            state=state,
            action=escape_html(action or ""),
            assignee=format_assignees_display(assignees),
            priority_line=priority_line,
            deadline_line=deadline_line,
        )
        reply_to_id = getattr(msg, "message_id", None)
        sent = await answer_and_record(msg, msg_text, reply_to_message_id=reply_to_id, parse_mode="HTML")
        await append_group_message(sent.chat.id, sent.text, sent.date, sent.from_user.id, sent.from_user.username)
        try:
            await _notify_assignee_task_changed_dm(state)
        except Exception as e_notify:
            logger.warning("_node_update_active_from_changing notify error: %s", e_notify)
    except Exception as e:
        logger.warning(f"_node_update_active_from_changing DB error: {e}")

    return state


async def _node_create_active_task(state: RouterState) -> RouterState:
    logger.info("→ node: create_active_task | msg_id=%s", getattr(state.get("message"), "message_id", None))
    # Извлечь идентификаторы из сообщения
    chat_id, user_id, username = _extract_message_identities(state)
    if chat_id is None or user_id is None:
        logger.warning("_node_create_active_task: missing chat_id or user_id")
        return state
    msg = state.get("message")

    # Достаём nickname пользователя из User_group (для from_)
    from_nickname = None
    if not username and user_id and chat_id:
        try:
            async with get_session() as session:
                row = await session.execute(
                    select(User_group.nickname)
                    .where(User_group.tg_user_id == user_id, User_group.chat_id == chat_id)
                    .limit(1)
                )
                from_nickname = row.scalars().first()
        except Exception as e:
            logger.warning(f"_node_create_active_task: failed to fetch nickname for user_id={user_id}: {e}")

    # Нормализованные поля LLM
    normalized = _get_normalized(state)
    action = (normalized.get("action") or "").strip() or None
    
    # Обработка assignees (множественные адресаты)
    assignees = parse_llm_assignees(normalized)
    assignee, assignee_user_id = extract_primary_assignee(assignees)
    
    deadline = _parse_deadline_iso(normalized.get("deadline"))
    priority = normalized.get("priority")

    # Fallback для nickname: если nickname не получен из БД, пробуем из msg.from_user
    if not from_nickname:
        try:
            if msg and hasattr(msg, "from_user") and msg.from_user:
                from_nickname = (msg.from_user.full_name or "").strip() or None
        except Exception:
            pass

    from_user = _build_from_field(username, user_id, from_nickname)

    # Обновляем trace с финальным результатом
    validation_result = state.get("validation_result", {})
    reasoning = validation_result.get("reasoning", "Задача создана успешно")
    _update_trace_in_state(state, state.get("text", ""), f"Задача создана: {action}", reasoning)
    
    # Создать запись Task со статусом active
    try:
        async with get_session() as session:
            task = Task(
                user=user_id,
                chat_id=chat_id,
                task=action,
                from_=from_user,
                assignees=assignees,
                to_=assignee,  # Legacy-поле
                to_user_id=assignee_user_id,  # Legacy-поле
                status="active",
                expiration=deadline,
                priority=priority,
                trace=state.get("trace"),
            )
            session.add(task)
            await session.flush()
            try:
                await record_from_task(
                    session,
                    task=task,
                    event_type="created",
                    source="llm_router",
                    payload={
                        "reason": "sufficient_message",
                        "from_voice": state.get("from_voice"),
                        "voice_duration": state.get("voice_duration"),
                    },
                )
            except Exception as e:
                logger.warning(f"_node_create_active_task metrics error: {e}")
            # Фиксируем активность пользователя в группе
            try:
                nickname = None
                if msg and hasattr(msg, "from_user") and msg.from_user:
                    nickname = (msg.from_user.full_name or "").strip() or None
                await upsert_user_group(
                    session,
                    tg_user_id=user_id,
                    username=username,
                    nickname=nickname,
                    chat_id=chat_id,
                )
            except Exception as e:
                logger.warning(f"_node_create_active_task upsert_user_group error: {e}")
            # Отметим первое использование группы (если не инициатор и ещё не отмечено)
            try:
                row = await session.execute(select(Group).where(Group.tg_chat_id == chat_id))
                grp = row.scalars().first()
                if grp is not None and getattr(grp, "first_user", None) and grp.first_user != user_id and getattr(grp, "time_first_usage", None) is None:
                    await session.execute(
                        update(Group).where(Group.tg_chat_id == chat_id).values(time_first_usage=datetime.now().astimezone())
                    )
            except Exception:
                pass
            state["created_task_id"] = task.task_id
            state["created_task_status"] = "active"
            logger.info("_node_create_active_task: created task_id=%s chat_id=%s user_id=%s", task.task_id, chat_id, user_id)
        priority_line = ""
        if priority:
            try:
                p_norm = str(priority).strip().lower()
                if p_norm not in ("средний", "medium"):
                    priority_tpl = get_text("tasks.task_details_priority")
                    priority_line = "\n" + priority_tpl.format(priority=escape_html(priority))
            except Exception:
                pass
        deadline_line = ""
        if isinstance(deadline, datetime):
            try:
                deadline_tpl = get_text("tasks.task_details_deadline")
                deadline_line = "\n" + deadline_tpl.format(
                    date=deadline.strftime("%d.%m")
                )
            except Exception:
                deadline_line = f"\n{deadline.strftime('%d.%m')}"
        msg_text = await _style_intro_and_format(
            "llm_router.create_active_success_group_message",
            chat_id,
            state=state,
            action=escape_html(action or ""),
            assignee=format_assignees_display(assignees),
            priority_line=priority_line,
            deadline_line=deadline_line,
        )
        reply_to_id = getattr(msg, "message_id", None)
        sent = await answer_and_record(msg, msg_text, reply_to_message_id=reply_to_id, parse_mode="HTML")
        await append_group_message(sent.chat.id, sent.text, sent.date, sent.from_user.id, sent.from_user.username)
        state["task_summary_message"] = sent
    except Exception as e:
        logger.warning(f"_node_create_active_task DB error: {e}")

    return state


async def _node_create_pending_task(state: RouterState) -> RouterState:
    logger.info("→ node: create_pending_task | msg_id=%s", getattr(state.get("message"), "message_id", None))
    # Извлечь идентификаторы из сообщения
    chat_id, user_id, username = _extract_message_identities(state)
    if chat_id is None or user_id is None:
        logger.warning("_node_create_pending_task: missing chat_id or user_id")
        return state
    msg = state.get("message")
    val_rez = state.get("validation_result") or {}
    clar_question = val_rez.get("clarification_question")
    if not clar_question:
        try:
            clar_question = get_text("llm_router.clarify_fallback_question").format(
                fallback_question=""
            ).strip()
        except Exception:
            clar_question = "Надо уточнить"

    # Достаём nickname пользователя из User_group (для from_)
    from_nickname = None
    if not username and user_id and chat_id:
        try:
            async with get_session() as session:
                row = await session.execute(
                    select(User_group.nickname)
                    .where(User_group.tg_user_id == user_id, User_group.chat_id == chat_id)
                    .limit(1)
                )
                from_nickname = row.scalars().first()
        except Exception as e:
            logger.warning(f"_node_create_pending_task: failed to fetch nickname for user_id={user_id}: {e}")

    # Нормализованные поля LLM
    normalized = _get_normalized(state)
    action = (normalized.get("action") or "").strip() or None
    
    # Обработка assignees (множественные адресаты)
    assignees = parse_llm_assignees(normalized)
    assignee, assignee_user_id = extract_primary_assignee(assignees)
    
    deadline = _parse_deadline_iso(normalized.get("deadline"))
    priority = normalized.get("priority")

    # Fallback для nickname: если nickname не получен из БД, пробуем из msg.from_user
    if not from_nickname:
        try:
            if msg and hasattr(msg, "from_user") and msg.from_user:
                from_nickname = (msg.from_user.full_name or "").strip() or None
        except Exception:
            pass

    from_user = _build_from_field(username, user_id, from_nickname)

    # Фолбэки для pending-состояния
    task_text = action or "task_is_being_clarified"
    to_user = assignee or "undefined_user"

    # Обновляем trace с вопросом для уточнения
    validation_result = state.get("validation_result", {})
    reasoning = validation_result.get("reasoning", "Требуется уточнение задачи")
    _update_trace_in_state(state, state.get("text", ""), clar_question, reasoning)

    try:
        async with get_session() as session:
            task = Task(
                user=user_id,
                chat_id=chat_id,
                task=task_text,
                from_=from_user,
                assignees=assignees,
                to_=to_user,  # Legacy-поле
                to_user_id=assignee_user_id,  # Legacy-поле
                status="pending",
                expiration=deadline,
                priority=priority,
                trace=state.get("trace"),
            )
            session.add(task)
            await session.flush()
            try:
                await record_from_task(
                    session,
                    task=task,
                    event_type="created",
                    source="llm_router",
                    payload={
                        "reason": "insufficient_message",
                        "clarify_needed": True,
                        "from_voice": state.get("from_voice"),
                        "voice_duration": state.get("voice_duration"),
                    },
                )
            except Exception as e:
                logger.warning(f"_node_create_pending_task metrics error: {e}")
            # Отметим первое использование группы (если не инициатор и ещё не отмечено)
            try:
                row = await session.execute(select(Group).where(Group.tg_chat_id == chat_id))
                grp = row.scalars().first()
                if grp is not None and getattr(grp, "first_user", None) and grp.first_user != user_id and getattr(grp, "time_first_usage", None) is None:
                    await session.execute(
                        update(Group).where(Group.tg_chat_id == chat_id).values(time_first_usage=datetime.now().astimezone())
                    )
            except Exception:
                pass
            state["created_task_id"] = task.task_id
            state["created_task_status"] = "pending"
            logger.info("_node_create_pending_task: created task_id=%s chat_id=%s user_id=%s", task.task_id, chat_id, user_id)
        reply_to_id = getattr(msg, "message_id", None)
        sent = await answer_and_record(msg, f"{clar_question}", reply_to_message_id=reply_to_id)
        await append_group_message(sent.chat.id, sent.text, sent.date, sent.from_user.id, sent.from_user.username)
        # Сохраняем первую пару (trigger -> answer) в Task.trigger_and_answer
        try:
            trigger_id = getattr(msg, "message_id", None)
            answer_id = getattr(sent, "message_id", None)
            task_id = state.get("created_task_id")
            if task_id and trigger_id and answer_id:
                async with get_session() as session:
                    row = await session.execute(select(Task).where(Task.task_id == task_id))
                    t = row.scalars().first()
                    if t:
                        pairs = list(t.trigger_and_answer or [])
                        pairs.append({"trigger_message_id": int(trigger_id), "answer_message_id": int(answer_id)})
                        await session.execute(
                            update(Task)
                            .where(Task.task_id == task_id)
                            .values(trigger_and_answer=pairs)
                        )
                        logger.info("_node_create_pending_task: saved trigger/answer pair for task_id=%s", task_id)
            else:
                logger.warning("_node_create_pending_task: cannot save trigger/answer pair (task_id=%s, trigger=%s, answer=%s)", task_id, trigger_id, answer_id)
        except Exception as e:
            logger.warning(f"_node_create_pending_task trigger/answer save error: {e}")
    except Exception as e:
        logger.warning(f"_node_create_pending_task DB error: {e}")

    return state


async def _node_update_active_from_clarification(state: RouterState) -> RouterState:
    logger.info("→ node: update_active_from_clarification | msg_id=%s", getattr(state.get("message"), "message_id", None))
    # task_id из pending_task
    pending = state.get("pending_task") or {}
    task_id = pending.get("task_id")
    if not task_id:
        logger.warning("_node_update_active_from_clarification: missing task_id in state.pending_task")
        return state

    # Идентификаторы
    chat_id, user_id, _ = _extract_message_identities(state)
    if chat_id is None or user_id is None:
        logger.warning("_node_update_active_from_clarification: missing chat_id or user_id")
        return state
    msg = state.get("message")

    # Поля из clarification_result с аккуратным мерджем поверх pending_task
    normalized = _get_clarification_normalized(state)
    action = (normalized.get("action") or pending.get("task") or None)
    
    # Обработка assignees (множественные адресаты)
    assignees = parse_llm_assignees(normalized)
    if not assignees and pending.get("assignees"):
        assignees = pending.get("assignees")
    assignee, assignee_user_id = extract_primary_assignee(assignees)
    if not assignee and not assignee_user_id:
        assignee = pending.get("to_")
        assignee_user_id = pending.get("to_user_id")
    
    deadline_src = (normalized.get("deadline") or pending.get("expiration"))
    deadline = _parse_deadline_iso(deadline_src)
    priority = (normalized.get("priority") or pending.get("priority"))

    # Обновляем trace с результатом уточнения
    clarification_result = state.get("clarification_result", {})
    reasoning = clarification_result.get("reasoning", "Задача уточнена и активирована")
    _update_trace_in_state(state, state.get("text", ""), f"Задача уточнена: {action}", reasoning)

    try:
        await update_task_fields_in_db(
            task_id,
            task_text=action,
            assignees=assignees,
            assignee=assignee,
            assignee_user_id=assignee_user_id,
            status="active",
            deadline=deadline,
            priority=priority,
            trace=state.get("trace"),
        )
        try:
            async with get_session() as session:
                await record_task_event(
                    session,
                    event_type="clarify",
                    task_id=task_id,
                    user_id=user_id,
                    chat_id=chat_id,
                    status="active",
                    priority=priority,
                    expiration=deadline,
                    to_=assignee,
                    task_text=action,
                    source="llm_router",
                    payload={"reason": "clarification_completed"},
                    created_at=datetime.now().astimezone(),
                )
        except Exception as e:
            logger.warning(f"_node_update_active_from_clarification metrics error: {e}")
        state["updated_task_id"] = task_id
        state["updated_task_status"] = "active"
        priority_line = ""
        if priority:
            try:
                p_norm = str(priority).strip().lower()
                if p_norm not in ("средний", "medium"):
                    priority_tpl = get_text("tasks.task_details_priority")
                    priority_line = "\n" + priority_tpl.format(priority=escape_html(priority))
            except Exception:
                pass
        deadline_line = ""
        if isinstance(deadline, datetime):
            try:
                deadline_tpl = get_text("tasks.task_details_deadline")
                deadline_line = "\n" + deadline_tpl.format(
                    date=deadline.strftime("%d.%m")
                )
            except Exception:
                deadline_line = f"\n{deadline.strftime('%d.%m')}"
        msg_text = await _style_intro_and_format(
            "llm_router.clarify_to_active_success_group_message",
            chat_id,
            state=state,
            action=escape_html(action or ""),
            assignee=format_assignees_display(assignees),
            priority_line=priority_line,
            deadline_line=deadline_line,
        )
        reply_to_id = getattr(msg, "message_id", None)
        sent = await answer_and_record(msg, msg_text, reply_to_message_id=reply_to_id, parse_mode="HTML")
        await append_group_message(sent.chat.id, sent.text, sent.date, sent.from_user.id, sent.from_user.username)
        state["task_summary_message"] = sent
    except Exception as e:
        logger.warning(f"_node_update_active_from_clarification DB error: {e}")

    return state


async def _node_update_pending_from_clarification(state: RouterState) -> RouterState:
    logger.info("→ node: update_pending_from_clarification | msg_id=%s", getattr(state.get("message"), "message_id", None))
    # task_id из pending_task
    pending = state.get("pending_task") or {}
    task_id = pending.get("task_id")
    if not task_id:
        logger.warning("_node_update_pending_from_clarification: missing task_id in state.pending_task")
        return state

    # Идентификаторы
    chat_id, user_id, _ = _extract_message_identities(state)
    if chat_id is None or user_id is None:
        logger.warning("_node_update_pending_from_clarification: missing chat_id or user_id")
        return state
    msg = state.get("message")
    clar_rez = state.get("clarification_result") or {}
    clar_question = clar_rez.get("clarification_question")
    if not clar_question:
        try:
            clar_question = get_text("llm_router.clarify_fallback_question").format(
                fallback_question=""
            ).strip()
        except Exception:
            clar_question = "Надо уточнить"

    # Поля из clarification_result с аккуратным мерджем поверх pending_task
    pending = state.get("pending_task") or {}
    normalized = _get_clarification_normalized(state)
    action = (normalized.get("action") or pending.get("task") or None)
    assignee = (normalized.get("assignee") or pending.get("to_") or None)
    assignee_user_id = (
        normalized.get("assignee_user_id") or 
        pending.get("to_user_id") or 
        None
    )
    deadline_src = (normalized.get("deadline") or pending.get("expiration"))
    deadline = _parse_deadline_iso(deadline_src)
    priority = (normalized.get("priority") or pending.get("priority"))

    # Обновляем trace с новым вопросом для уточнения
    clarification_result = state.get("clarification_result", {})
    reasoning = clarification_result.get("reasoning", "Требуется дополнительное уточнение")
    _update_trace_in_state(state, state.get("text", ""), clar_question, reasoning)

    try:
        async with get_session() as session:
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    task=action,
                    to_=assignee,
                    to_user_id=assignee_user_id,
                    status="pending",
                    expiration=deadline,
                    priority=priority,
                    trace=state.get("trace"),
                )
            )
            try:
                await record_task_event(
                    session,
                    event_type="clarify",
                    task_id=task_id,
                    user_id=user_id,
                    chat_id=chat_id,
                    status="pending",
                    priority=priority,
                    expiration=deadline,
                    to_=assignee,
                    task_text=action,
                    source="llm_router",
                    payload={"reason": "insufficient_message"},
                    created_at=datetime.now().astimezone(),
                )
            except Exception as e:
                logger.warning(f"_node_update_pending_from_clarification metrics error: {e}")
            state["updated_task_id"] = task_id
            state["updated_task_status"] = "pending"
            logger.info("_node_update_pending_from_clarification: updated task_id=%s to pending", task_id)
        reply_to_id = getattr(msg, "message_id", None)
        sent = await answer_and_record(msg, f"{clar_question}", reply_to_message_id=reply_to_id)
        await append_group_message(sent.chat.id, sent.text, sent.date, sent.from_user.id, sent.from_user.username)
        # Добавляем новую пару (trigger -> answer) в Task.trigger_and_answer
        try:
            trigger_id = getattr(msg, "message_id", None)
            answer_id = getattr(sent, "message_id", None)
            if task_id and trigger_id and answer_id:
                async with get_session() as session:
                    row = await session.execute(select(Task).where(Task.task_id == task_id))
                    t = row.scalars().first()
                    if t:
                        pairs = list(t.trigger_and_answer or [])
                        pairs.append({"trigger_message_id": int(trigger_id), "answer_message_id": int(answer_id)})
                        await session.execute(
                            update(Task)
                            .where(Task.task_id == task_id)
                            .values(trigger_and_answer=pairs)
                        )
                        logger.info("_node_update_pending_from_clarification: appended trigger/answer pair for task_id=%s", task_id)
            else:
                logger.warning("_node_update_pending_from_clarification: cannot save trigger/answer pair (task_id=%s, trigger=%s, answer=%s)", task_id, trigger_id, answer_id)
        except Exception as e:
            logger.warning(f"_node_update_pending_from_clarification trigger/answer save error: {e}")
    except Exception as e:
        logger.warning(f"_node_update_pending_from_clarification DB error: {e}")

    return state


async def _node_update_changing_from_clarification(state: RouterState) -> RouterState:
    """Обновление changing-задачи из уточнения (когда информации достаточно)."""
    logger.info("→ node: update_changing_from_clarification | msg_id=%s", getattr(state.get("message"), "message_id", None))
    # task_id из pending_task.trace.target_task_id
    pending = state.get("pending_task") or {}
    trace = pending.get("trace") or {}
    target_task_id = trace.get("target_task_id")
    
    if not target_task_id:
        logger.warning("_node_update_changing_from_clarification: missing target_task_id in pending_task.trace")
        return state

    # Идентификаторы
    chat_id, user_id, _ = _extract_message_identities(state)
    if chat_id is None or user_id is None:
        logger.warning("_node_update_changing_from_clarification: missing chat_id or user_id")
        return state
    
    msg = state.get("message")
    clar_rez = state.get("change_clarification_result") or {}
    
    # Получаем исходную задачу для мерджа
    original_task = None
    try:
        async with get_session() as session:
            stmt = select(Task).where(Task.task_id == target_task_id)
            res = await session.execute(stmt)
            original_task = res.scalars().first()
    except Exception as e:
        logger.warning(f"_node_update_changing_from_clarification: failed to fetch original task {target_task_id}: {e}")
        return state
    
    if not original_task:
        logger.warning(f"_node_update_changing_from_clarification: original task {target_task_id} not found")
        return state

    # Поля из change_clarification_result с мерджем поверх исходной задачи
    normalized = clar_rez.get("normalized") or {}
    
    # Мерджим изменения: берем из normalized, если есть, иначе из original_task
    action = normalized.get("action") or original_task.task
    assignee = normalized.get("assignee") or original_task.to_
    assignee_user_id = normalized.get("assignee_user_id")
    if assignee_user_id is None:
        assignee_user_id = original_task.to_user_id
    deadline_src = normalized.get("deadline") or (original_task.expiration.isoformat() if original_task.expiration else None)
    deadline = _parse_deadline_iso(deadline_src)
    priority = normalized.get("priority") or original_task.priority

    # Обновляем trace
    reasoning = clar_rez.get("reasoning", "Уточнение для изменения задачи получено")
    _update_trace_in_state(state, state.get("text", ""), "", reasoning)

    # Подготавливаем данные для подтверждения изменения
    # Не обновляем задачу сразу - это будет сделано после подтверждения
    # Загружаем текущую задачу и обновляем changing_task с новыми данными
    try:
        async with get_session() as session:
            stmt = select(Task).where(Task.task_id == target_task_id)
            res = await session.execute(stmt)
            current_task = res.scalars().first()
            
            if current_task:
                # Обновляем changing_task с новыми данными для подтверждения
                state["changing_task"] = {
                    "task_id": current_task.task_id,
                    "user": current_task.user,
                    "chat_id": current_task.chat_id,
                    "task": action,  # Новое значение задачи
                    "from_": current_task.from_,
                    "to_": assignee,  # Новое значение исполнителя
                    "to_user_id": assignee_user_id,  # Новое значение ID исполнителя
                    "status": current_task.status,  # Пока оставляем текущий статус
                    "priority": priority,  # Новое значение приоритета
                    "expiration": deadline.isoformat() if deadline else None,  # Новое значение дедлайна
                    "trace": state.get("trace"),
                }
                
                # Сохраняем нормализованные данные в changing_result для использования в подтверждении
                state["changing_result"] = {
                    "normalized": {
                        "action": action,
                        "assignee": assignee,
                        "assignee_user_id": assignee_user_id,
                        "deadline": deadline.isoformat() if deadline else None,
                        "priority": priority,
                    },
                    "reasoning": reasoning,
                }
                
                state["updated_task_id"] = target_task_id
                logger.info("_node_update_changing_from_clarification: prepared task_id=%s for confirmation", target_task_id)
    except Exception as e:
        logger.warning(f"_node_update_changing_from_clarification DB error: {e}")
        return state
    
    # Не выводим задачу в чат здесь - это будет сделано после подтверждения в update_active_from_changing

    return state


async def _node_update_pending_from_change_clarification(state: RouterState) -> RouterState:
    """Обновление pending-задачи из уточнения изменения (когда информации недостаточно)."""
    logger.info("→ node: update_pending_from_change_clarification | msg_id=%s", getattr(state.get("message"), "message_id", None))
    # task_id из pending_task
    pending = state.get("pending_task") or {}
    task_id = pending.get("task_id")
    if not task_id:
        logger.warning("_node_update_pending_from_change_clarification: missing task_id in state.pending_task")
        return state

    # Идентификаторы
    chat_id, user_id, _ = _extract_message_identities(state)
    if chat_id is None or user_id is None:
        logger.warning("_node_update_pending_from_change_clarification: missing chat_id or user_id")
        return state
    msg = state.get("message")
    clar_rez = state.get("change_clarification_result") or {}
    clar_question = clar_rez.get("clarification_question")
    if not clar_question:
        try:
            clar_question = get_text("llm_router.clarify_fallback_question").format(
                fallback_question=""
            ).strip()
        except Exception:
            clar_question = "Надо уточнить"

    # Получаем target_task_id из trace
    trace = pending.get("trace") or {}
    target_task_id = trace.get("target_task_id")
    
    if not target_task_id:
        logger.warning("_node_update_pending_from_change_clarification: missing target_task_id in trace")
        return state

    # Получаем исходную задачу для мерджа
    original_task = None
    try:
        async with get_session() as session:
            stmt = select(Task).where(Task.task_id == target_task_id)
            res = await session.execute(stmt)
            original_task = res.scalars().first()
    except Exception as e:
        logger.warning(f"_node_update_pending_from_change_clarification: failed to fetch original task {target_task_id}: {e}")
        original_task = None

    # Поля из change_clarification_result с мерджем поверх исходной задачи
    normalized = clar_rez.get("normalized") or {}
    
    # Мерджим изменения: берем из normalized, если есть, иначе из original_task (если есть)
    if original_task:
        action = normalized.get("action") or original_task.task
        assignee = normalized.get("assignee") or original_task.to_
        assignee_user_id = normalized.get("assignee_user_id")
        if assignee_user_id is None:
            assignee_user_id = original_task.to_user_id
        deadline_src = normalized.get("deadline") or (original_task.expiration.isoformat() if original_task.expiration else None)
        deadline = _parse_deadline_iso(deadline_src)
        priority = normalized.get("priority") or original_task.priority
    else:
        action = normalized.get("action") or pending.get("task")
        assignee = normalized.get("assignee") or pending.get("to_")
        assignee_user_id = normalized.get("assignee_user_id") or pending.get("to_user_id")
        deadline_src = normalized.get("deadline") or pending.get("expiration")
        deadline = _parse_deadline_iso(deadline_src)
        priority = normalized.get("priority") or pending.get("priority")

    # Обновляем trace
    clarification_result = state.get("change_clarification_result", {})
    reasoning = clarification_result.get("reasoning", "Требуется дополнительное уточнение для изменения задачи")
    _update_trace_in_state(state, state.get("text", ""), clar_question, reasoning)
    
    # Сохраняем target_task_id в trace
    trace_data = state.get("trace") or {}
    if not trace_data.get("target_task_id"):
        trace_data["target_task_id"] = target_task_id
        state["trace"] = trace_data

    try:
        async with get_session() as session:
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(
                    task="task_change_is_being_clarified",
                    to_=assignee,
                    to_user_id=assignee_user_id,
                    status="pending",
                    expiration=deadline,
                    priority=priority,
                    trace=state.get("trace"),
                )
            )
            try:
                await record_task_event(
                    session,
                    event_type="clarify",
                    task_id=task_id,
                    user_id=user_id,
                    chat_id=chat_id,
                    status="pending",
                    priority=priority,
                    expiration=deadline,
                    to_=assignee,
                    task_text="task_change_is_being_clarified",
                    source="llm_router",
                    payload={"reason": "insufficient_message_for_change", "target_task_id": target_task_id},
                    created_at=datetime.now().astimezone(),
                )
            except Exception as e:
                logger.warning(f"_node_update_pending_from_change_clarification metrics error: {e}")
            state["updated_task_id"] = task_id
            state["updated_task_status"] = "pending"
            logger.info("_node_update_pending_from_change_clarification: updated task_id=%s to pending", task_id)
        reply_to_id = getattr(msg, "message_id", None)
        sent = await answer_and_record(msg, f"{clar_question}", reply_to_message_id=reply_to_id)
        await append_group_message(sent.chat.id, sent.text, sent.date, sent.from_user.id, sent.from_user.username)
        # Добавляем новую пару (trigger -> answer) в Task.trigger_and_answer
        try:
            trigger_id = getattr(msg, "message_id", None)
            answer_id = getattr(sent, "message_id", None)
            if task_id and trigger_id and answer_id:
                async with get_session() as session:
                    row = await session.execute(select(Task).where(Task.task_id == task_id))
                    t = row.scalars().first()
                    if t:
                        pairs = list(t.trigger_and_answer or [])
                        pairs.append({"trigger_message_id": int(trigger_id), "answer_message_id": int(answer_id)})
                        await session.execute(
                            update(Task)
                            .where(Task.task_id == task_id)
                            .values(trigger_and_answer=pairs)
                        )
                        logger.info("_node_update_pending_from_change_clarification: appended trigger/answer pair for task_id=%s", task_id)
            else:
                logger.warning("_node_update_pending_from_change_clarification: cannot save trigger/answer pair (task_id=%s, trigger=%s, answer=%s)", task_id, trigger_id, answer_id)
        except Exception as e:
            logger.warning(f"_node_update_pending_from_change_clarification trigger/answer save error: {e}")
    except Exception as e:
        logger.warning(f"_node_update_pending_from_change_clarification DB error: {e}")

    return state


async def _node_create_pending_task_change(state: RouterState) -> RouterState:
    """Создание pending-задачи для уточнения изменения задачи."""
    logger.info("→ node: create_pending_task_change | msg_id=%s", getattr(state.get("message"), "message_id", None))
    # Извлечь идентификаторы из сообщения
    chat_id, user_id, username = _extract_message_identities(state)
    if chat_id is None or user_id is None:
        logger.warning("_node_create_pending_task_change: missing chat_id or user_id")
        return state
    
    msg = state.get("message")
    change_val_rez = state.get("change_validation_result") or {}
    clar_question = change_val_rez.get("clarification_question")
    if not clar_question:
        try:
            clar_question = get_text("llm_router.clarify_fallback_question").format(
                fallback_question=""
            ).strip()
        except Exception:
            clar_question = "Надо уточнить"

    # Получаем task_id из change_validation_result (задача, которую нужно изменить)
    normalized = change_val_rez.get("normalized") or {}
    target_task_id = normalized.get("task_id")
    
    if not target_task_id:
        logger.warning("_node_create_pending_task_change: missing task_id in change_validation_result")
        return state

    # Получаем информацию о целевой задаче
    target_task = None
    try:
        async with get_session() as session:
            stmt = select(Task).where(Task.task_id == target_task_id)
            res = await session.execute(stmt)
            target_task = res.scalars().first()
    except Exception as e:
        logger.warning(f"_node_create_pending_task_change: failed to fetch target task {target_task_id}: {e}")
        return state

    if not target_task:
        logger.warning(f"_node_create_pending_task_change: target task {target_task_id} not found")
        return state

    # Достаём nickname пользователя из User_group (для from_)
    from_nickname = None
    if not username and user_id and chat_id:
        try:
            async with get_session() as session:
                row = await session.execute(
                    select(User_group.nickname)
                    .where(User_group.tg_user_id == user_id, User_group.chat_id == chat_id)
                    .limit(1)
                )
                from_nickname = row.scalars().first()
        except Exception as e:
            logger.warning(f"_node_create_pending_task_change: failed to fetch nickname for user_id={user_id}: {e}")

    # Fallback для nickname
    if not from_nickname:
        try:
            if msg and hasattr(msg, "from_user") and msg.from_user:
                from_nickname = (msg.from_user.full_name or "").strip() or None
        except Exception:
            pass
    
    from_user = _build_from_field(username, user_id, from_nickname)

    # Используем данные из целевой задачи как основу
    # Но task_text будет специальным маркером для pending-задачи изменения
    task_text = "task_change_is_being_clarified"
    to_user = target_task.to_ or "undefined_user"
    assignee_user_id = target_task.to_user_id
    deadline = target_task.expiration
    priority = target_task.priority

    # Обновляем trace с вопросом для уточнения
    reasoning = change_val_rez.get("reasoning", "Требуется уточнение для изменения задачи")
    _update_trace_in_state(state, state.get("text", ""), clar_question, reasoning)

    try:
        async with get_session() as session:
            # Создаем pending-задачу для уточнения изменения
            # В trace сохраняем информацию о целевой задаче
            trace_data = state.get("trace") or {}
            if not trace_data.get("target_task_id"):
                trace_data["target_task_id"] = target_task_id
                state["trace"] = trace_data

            task = Task(
                user=user_id,
                chat_id=chat_id,
                task=task_text,
                from_=from_user,
                to_=to_user,
                to_user_id=assignee_user_id,
                status="pending",
                expiration=deadline,
                priority=priority,
                trace=trace_data,
            )
            session.add(task)
            await session.flush()
            try:
                await record_from_task(
                    session,
                    task=task,
                    event_type="created",
                    source="llm_router",
                    payload={
                        "reason": "insufficient_message_for_change",
                        "target_task_id": target_task_id,
                        "clarify_needed": True,
                        "from_voice": state.get("from_voice"),
                        "voice_duration": state.get("voice_duration"),
                    },
                )
            except Exception as e:
                logger.warning(f"_node_create_pending_task_change metrics error: {e}")
            # Отметим первое использование группы (если не инициатор и ещё не отмечено)
            try:
                row = await session.execute(select(Group).where(Group.tg_chat_id == chat_id))
                grp = row.scalars().first()
                if grp is not None and getattr(grp, "first_user", None) and grp.first_user != user_id and getattr(grp, "time_first_usage", None) is None:
                    await session.execute(
                        update(Group).where(Group.tg_chat_id == chat_id).values(time_first_usage=datetime.now().astimezone())
                    )
            except Exception:
                pass
            state["created_task_id"] = task.task_id
            state["created_task_status"] = "pending"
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
            logger.info("_node_create_pending_task_change: created pending task_id=%s for changing task_id=%s", task.task_id, target_task_id)
        reply_to_id = getattr(msg, "message_id", None)
        sent = await answer_and_record(msg, f"{clar_question}", reply_to_message_id=reply_to_id)
        await append_group_message(sent.chat.id, sent.text, sent.date, sent.from_user.id, sent.from_user.username)
        # Сохраняем первую пару (trigger -> answer) в Task.trigger_and_answer
        try:
            trigger_id = getattr(msg, "message_id", None)
            answer_id = getattr(sent, "message_id", None)
            task_id = state.get("created_task_id")
            if task_id and trigger_id and answer_id:
                async with get_session() as session:
                    row = await session.execute(select(Task).where(Task.task_id == task_id))
                    t = row.scalars().first()
                    if t:
                        pairs = list(t.trigger_and_answer or [])
                        pairs.append({"trigger_message_id": int(trigger_id), "answer_message_id": int(answer_id)})
                        await session.execute(
                            update(Task)
                            .where(Task.task_id == task_id)
                            .values(trigger_and_answer=pairs)
                        )
                        logger.info("_node_create_pending_task_change: saved trigger/answer pair for task_id=%s", task_id)
            else:
                logger.warning("_node_create_pending_task_change: cannot save trigger/answer pair (task_id=%s, trigger=%s, answer=%s)", task_id, trigger_id, answer_id)
        except Exception as e:
            logger.warning(f"_node_create_pending_task_change trigger/answer save error: {e}")
    except Exception as e:
        logger.warning(f"_node_create_pending_task_change DB error: {e}")

    return state


async def _node_offer_complete_task(state: RouterState) -> RouterState:
    """Показывает сообщение с информацией о задаче и кнопками подтверждения/отмены."""
    logger.info("→ node: offer_complete_task | msg_id=%s", getattr(state.get("message"), "message_id", None))
    try:
        # Получаем результат валидации
        complete_result = state.get("complete_validation_result") or {}
        normalized = complete_result.get("normalized") or {}
        task_id = normalized.get("task_id")
        
        if not task_id:
            logger.warning("_node_offer_complete_task: task_id not found in validation result")
            return state
        
        # Получаем задачу из БД
        message = state.get("message")
        chat_id, user_id, _ = _extract_message_identities(state)
        
        if not message or not chat_id:
            logger.warning("_node_offer_complete_task: missing message or chat_id")
            return state
        
        task = None
        try:
            async with get_session() as session:
                result = await session.execute(
                    select(Task).where(Task.task_id == task_id)
                )
                task = result.scalar_one_or_none()
        except Exception as e:
            logger.warning(f"_node_offer_complete_task: failed to fetch task {task_id}: {e}")
            return state
        
        if not task:
            logger.warning(f"_node_offer_complete_task: task {task_id} not found")
            return state
        
        # Форматируем информацию о задаче
        info_lines = []
        
        if task.task:
            info_lines.append(
                get_text("tasks.task_details_task").format(task=escape_html(task.task))
            )
        # Отображение адресатов (с fallback на legacy-поля)
        assignees_display = format_assignees_display(task.assignees if task.assignees else None)
        if not assignees_display and task.to_:
            # Fallback на legacy-поля
            assignees_display = _format_assignee_display(task.to_, task.to_user_id)
        if assignees_display:
            info_lines.append(
                get_text("tasks.task_details_to").format(to_=assignees_display)
            )
        if task.from_:
            info_lines.append(
                get_text("tasks.task_details_from").format(from_=escape_html(task.from_))
            )
        if task.expiration:
            try:
                info_lines.append(
                    get_text("tasks.task_details_deadline").format(
                        date=task.expiration.replace(tzinfo=None).strftime("%d.%m")
                    )
                )
            except Exception:
                pass
        if task.priority and task.priority != "средний":
            info_lines.append(
                get_text("tasks.task_details_priority").format(priority=escape_html(task.priority))
            )
        
        task_info = "\n".join(info_lines)
        
        # Формируем сообщение
        prompt_text = get_text("llm_router.complete_task_prompt") or "Завершить задачу?"
        message_text = f"{prompt_text}\n\n{task_info}"
        
        # Создаем клавиатуру с кнопками подтверждения и отмены
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=get_text("llm_router.complete_task_confirm") or "✅ Подтвердить",
                    callback_data=ConfirmCallback(
                        action="complete_task",
                        confirmed=True,
                        data=str(task_id)
                    ).pack()
                ),
                InlineKeyboardButton(
                    text=get_text("llm_router.complete_task_cancel") or "❌ Отмена",
                    callback_data=ConfirmCallback(
                        action="complete_task",
                        confirmed=False,
                        data=str(task_id)
                    ).pack()
                ),
            ]
        ])
        
        # Отправляем сообщение
        try:
            await answer_and_record(message, message_text, reply_markup=keyboard, parse_mode="HTML")
        except Exception as e:
            logger.warning(f"_node_offer_complete_task: failed to send message: {e}")
        
    except Exception as e:
        logger.warning(f"_node_offer_complete_task error: {e}")
    
    return state


async def _node_clarify_complete_task(state: RouterState) -> RouterState:
    """Отправляет уточняющий вопрос пользователю, если LLM не может однозначно определить задачу для завершения."""
    logger.info("→ node: clarify_complete_task | msg_id=%s", getattr(state.get("message"), "message_id", None))
    try:
        # Получаем результат валидации
        complete_result = state.get("complete_validation_result") or {}
        clar_question = complete_result.get("clarification_question")
        
        if not clar_question:
            # Fallback вопрос, если LLM не предоставил clarification_question
            try:
                clar_question = get_text("llm_router.clarify_fallback_question").format(
                    fallback_question="Какую именно задачу вы завершили?"
                ).strip()
            except Exception:
                clar_question = "Какую именно задачу вы завершили?"
        
        message = state.get("message")
        if not message:
            logger.warning("_node_clarify_complete_task: missing message")
            return state
        
        # Отправляем уточняющий вопрос
        reply_to_id = getattr(message, "message_id", None)
        sent = await answer_and_record(message, clar_question, reply_to_message_id=reply_to_id)
        await append_group_message(sent.chat.id, sent.text, sent.date, sent.from_user.id, sent.from_user.username)
        
        # Сохраняем пару (trigger, answer) в trigger_and_answer активных задач пользователя
        # Это нужно для определения, что следующее сообщение - ответ на clarification для complete_task
        chat_id, user_id, username = _extract_message_identities(state)
        if chat_id and user_id and reply_to_id and hasattr(sent, 'message_id'):
            try:
                from bot.services.tasks.task_queries import fetch_user_tasks_strict
                # Получаем активные задачи пользователя (где он исполнитель)
                user_tasks = await fetch_user_tasks_strict(
                    chat_id=chat_id,
                    user_id=user_id,
                    assignee_username=username or "",
                    task_filter="current",
                    sort_dir="desc",
                    assignee_user_id=user_id,
                )
                
                # Сохраняем пару в trigger_and_answer каждой активной задачи пользователя
                # с маркером complete_clarification=True и исходным текстом пользователя (аналогично pending_task для create_task)
                original_trigger_text = (state.get("text") or "").strip()
                async with get_session() as session:
                    for task in user_tasks:
                        try:
                            pairs = list(task.trigger_and_answer or [])
                            # Добавляем пару с маркером и исходным сообщением (как pending_task хранит контекст для create_task)
                            pairs.append({
                                "trigger_message_id": int(reply_to_id),
                                "answer_message_id": int(sent.message_id),
                                "complete_clarification": True,
                                "original_trigger_text": original_trigger_text,  # Исходное сообщение пользователя, вызвавшее уточнение
                            })
                            await session.execute(
                                update(Task)
                                .where(Task.task_id == task.task_id)
                                .values(trigger_and_answer=pairs)
                            )
                            logger.info(f"_node_clarify_complete_task: saved trigger/answer pair with complete_clarification marker for task_id={task.task_id}")
                        except Exception as e:
                            logger.warning(f"_node_clarify_complete_task: failed to save pair for task_id={getattr(task, 'task_id', None)}: {e}")
                    await session.commit()
            except Exception as e:
                logger.warning(f"_node_clarify_complete_task: failed to save trigger/answer pairs: {e}")
        
        logger.info(f"_node_clarify_complete_task: sent clarification question to user")
    except Exception as e:
        logger.warning(f"_node_clarify_complete_task error: {e}")
    
    return state


async def _node_accept_task(state: RouterState) -> RouterState:
    """Принимает сдачу задачи автором (умное принятие из группового чата)."""
    logger.info("→ node: accept_task | msg_id=%s", getattr(state.get("message"), "message_id", None))
    try:
        # Получаем результат валидации
        accept_result = state.get("accept_validation_result") or {}
        normalized = accept_result.get("normalized") or {}
        task_id = normalized.get("task_id")
        executor_user_id = normalized.get("executor_user_id")
        
        if not task_id:
            logger.warning("_node_accept_task: task_id not found in validation result")
            return state
        
        if not executor_user_id:
            logger.warning("_node_accept_task: executor_user_id not found in validation result")
            return state
        
        # Получаем сообщение и автора
        message = state.get("message")
        if not message:
            logger.warning("_node_accept_task: missing message")
            return state
        
        try:
            author_user_id = int(getattr(getattr(message, "from_user", None), "id", None))
        except Exception:
            logger.warning("_node_accept_task: missing author_user_id")
            return state
        
        # Вызываем внутреннюю функцию принятия задачи
        from bot.handlers.callbacks.executor_flow import _accept_task_internal
        await _accept_task_internal(
            bot=message.bot,
            task_id=task_id,
            author_user_id=author_user_id,
            executor_user_id=executor_user_id,
            message=message,
            is_callback=False,
            callback_message=None,
        )
        
    except Exception as e:
        logger.warning(f"_node_accept_task error: {e}")
    
    return state
