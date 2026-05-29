"""Узлы графа: оценка загруженности исполнителя и предложение перераспределения (workload defender)."""

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from sqlalchemy import select

from bot.utils.logger import logger
from bot.services.infra.locale_loader import get_text
from bot.services.llm.validator import assess_workload, suggest_redistribution
from bot.utils.retry import safe_call
from database.engine import get_session
from database.models import Task, User_group

_CURRENT_STATUSES = ["active", "done_waiting", "deadline_waiting", "cancel_waiting"]
_INTERNAL_CHANGING_PREFIX = "internal_changing"

from ..state import RouterState
from ..helpers import (
    _extract_message_identities,
    _get_normalized,
    _parse_deadline_iso,
    _notify_assignee_task_changed_dm,
    _notify_workload_reassignment_dm,
    parse_llm_assignees,
    extract_primary_assignee,
    format_assignees_display,
)
from ..waiters import await_inline_choice, INLINE_CHOICE_CONFIRM, INLINE_CHOICE_IGNORE

WORKLOAD_CHOICE_PREFIX = "wlchoice"


async def _fetch_assignee_tasks(
    chat_id: int,
    assignee_user_id: Optional[int],
    assignee_username: Optional[str],
) -> List[Dict[str, Any]]:
    """Получает активные задачи исполнителя в чате."""
    tasks: List[Dict[str, Any]] = []
    try:
        async with get_session() as session:
            conditions = [
                Task.chat_id == chat_id,
                Task.status.in_(_CURRENT_STATUSES),
            ]
            if assignee_user_id:
                from sqlalchemy import or_
                user_conditions = [Task.to_user_id == assignee_user_id]
                if assignee_username:
                    user_conditions.append(Task.to_ == f"@{assignee_username}")
                conditions.append(or_(*user_conditions))
            elif assignee_username:
                conditions.append(Task.to_ == f"@{assignee_username}")
            else:
                return tasks

            rows = await session.execute(
                select(Task).where(*conditions).order_by(Task.expiration.asc().nullslast())
            )
            for t in rows.scalars().all():
                tasks.append({
                    "task_id": t.task_id,
                    "task": t.task,
                    "status": t.status,
                    "priority": t.priority,
                    "deadline": t.expiration.isoformat() if t.expiration else None,
                })
    except Exception as e:
        logger.warning("_fetch_assignee_tasks error: %s", e)
    return tasks


async def _fetch_all_chat_members_tasks(chat_id: int) -> Dict[str, Any]:
    """Получает задачи всех участников чата (username -> задачи)."""
    members_tasks: Dict[str, Any] = {}
    try:
        async with get_session() as session:
            rows = await session.execute(
                select(User_group.tg_user_id, User_group.username, User_group.nickname)
                .where(User_group.chat_id == chat_id)
            )
            members = rows.all()

            task_rows = await session.execute(
                select(Task).where(
                    Task.chat_id == chat_id,
                    Task.status.in_(_CURRENT_STATUSES),
                )
            )
            all_tasks = task_rows.scalars().all()

            for uid, uname, nickname in members:
                display = f"@{uname}" if uname else (nickname or str(uid))
                user_tasks = []
                for t in all_tasks:
                    is_assignee = (
                        (t.to_user_id and t.to_user_id == uid)
                        or (uname and t.to_ and t.to_.lstrip("@").lower() == uname.lower())
                    )
                    if is_assignee:
                        user_tasks.append({
                            "task_id": t.task_id,
                            "task": t.task,
                            "priority": t.priority,
                            "deadline": t.expiration.isoformat() if t.expiration else None,
                        })
                members_tasks[display] = {
                    "user_id": uid,
                    "username": uname,
                    "nickname": nickname,
                    "tasks_count": len(user_tasks),
                    "tasks": user_tasks,
                }
    except Exception as e:
        logger.warning("_fetch_all_chat_members_tasks error: %s", e)
    return members_tasks


async def _node_assess_workload(state: RouterState) -> RouterState:
    """Оценивает загруженность исполнителя после создания задачи (перед inline_choice)."""
    logger.info("→ node: assess_workload | msg_id=%s", getattr(state.get("message"), "message_id", None))

    chat_id, user_id, _ = _extract_message_identities(state)
    if chat_id is None:
        logger.info("assess_workload: skip — no chat_id")
        return state

    normalized = _get_normalized(state)
    action = (normalized.get("action") or "").strip()
    deadline_str = normalized.get("deadline") or ""
    priority = normalized.get("priority") or "средний"

    assignees = parse_llm_assignees(normalized)
    assignee, assignee_user_id = extract_primary_assignee(assignees)
    assignee_display = format_assignees_display(assignees) or assignee or "не указан"

    assignee_username = None
    if assignee and assignee.startswith("@"):
        assignee_username = assignee[1:]

    if not assignee and not assignee_user_id:
        logger.info("assess_workload: skip — no assignee info")
        return state

    assignee_tasks = await _fetch_assignee_tasks(chat_id, assignee_user_id, assignee_username)
    assignee_tasks_json = json.dumps(assignee_tasks, ensure_ascii=False, default=str)

    logger.info(
        "assess_workload: assignee=%s, current_tasks=%d, new_task=%s...",
        assignee_display,
        len(assignee_tasks),
        (action[:80] + "…") if len(action) > 80 else action,
    )

    assessment = await assess_workload(
        new_task_description=action,
        new_task_deadline=deadline_str,
        new_task_priority=priority,
        assignee_display=assignee_display,
        assignee_tasks_json=assignee_tasks_json,
    )

    state["workload_assessment"] = {
        "is_overloaded": assessment.is_overloaded,
        "severity": assessment.severity,
        "reasoning": assessment.reasoning,
    }

    logger.info(
        "assess_workload: result overloaded=%s severity=%s",
        assessment.is_overloaded,
        assessment.severity,
    )
    return state


async def _node_suggest_redistribution(state: RouterState) -> RouterState:
    """Если исполнитель перегружен — отправляет предложение в ЛС автору и ждёт решения."""
    logger.info("→ node: suggest_redistribution | msg_id=%s", getattr(state.get("message"), "message_id", None))

    assessment = state.get("workload_assessment") or {}
    if not assessment.get("is_overloaded"):
        logger.info("suggest_redistribution: skip — not overloaded")
        return state

    chat_id, user_id, _ = _extract_message_identities(state)
    msg = state.get("message")
    if chat_id is None or msg is None or user_id is None:
        return state

    bot = getattr(msg, "bot", None)
    if bot is None:
        logger.warning("suggest_redistribution: no bot instance")
        return state

    task_id = state.get("created_task_id") or state.get("updated_task_id")

    normalized = _get_normalized(state)
    action = (normalized.get("action") or "").strip()
    deadline_str = normalized.get("deadline") or ""
    priority = normalized.get("priority") or "средний"

    assignees = parse_llm_assignees(normalized)
    assignee, assignee_user_id = extract_primary_assignee(assignees)
    assignee_display = format_assignees_display(assignees) or assignee or "не указан"
    assignee_username = None
    if assignee and assignee.startswith("@"):
        assignee_username = assignee[1:]

    severity = assessment.get("severity", "moderate")
    overload_reasoning = assessment.get("reasoning", "")

    assignee_tasks = await _fetch_assignee_tasks(chat_id, assignee_user_id, assignee_username)
    assignee_tasks_json = json.dumps(assignee_tasks, ensure_ascii=False, default=str)

    all_members = await _fetch_all_chat_members_tasks(chat_id)
    all_members_json = json.dumps(all_members, ensure_ascii=False, default=str)

    author_username = ""
    try:
        if msg and hasattr(msg, "from_user") and msg.from_user:
            author_username = f"@{msg.from_user.username}" if msg.from_user.username else (msg.from_user.full_name or str(user_id))
    except Exception:
        author_username = str(user_id)

    suggestion = await suggest_redistribution(
        new_task_description=action,
        current_deadline=deadline_str,
        new_task_priority=priority,
        current_assignee=assignee_display,
        task_author=author_username,
        current_assignee_tasks_json=assignee_tasks_json,
        all_members_tasks_json=all_members_json,
        severity=severity,
        overload_reasoning=overload_reasoning,
    )

    state["workload_suggestion"] = {
        "suggest_type": suggestion.suggest_type,
        "suggested_deadline": suggestion.suggested_deadline,
        "suggested_assignee_username": suggestion.suggested_assignee_username,
        "suggested_assignee_nickname": suggestion.suggested_assignee_nickname,
        "suggested_assignee_user_id": suggestion.suggested_assignee_user_id,
        "reasoning": suggestion.reasoning,
    }

    task_name = action[:120] if action else "задача"
    reasoning_short = (suggestion.reasoning or "").strip()

    if suggestion.suggest_type == "new_assignee" and (suggestion.suggested_assignee_username or suggestion.suggested_assignee_nickname):
        new_assignee_display = suggestion.suggested_assignee_username or suggestion.suggested_assignee_nickname or "другой"
        deadline_display = suggestion.suggested_deadline or deadline_str or "без изменений"
        text = (get_text("llm_router.workload_suggest_new_assignee") or "⚠️ {assignee} загружен.\n\nПредложение: «{task_name}» на <b>{new_assignee}</b> с дедлайном <b>{deadline}</b>.\n\n{reasoning}").format(
            assignee=assignee_display,
            task_name=task_name,
            new_assignee=new_assignee_display,
            deadline=deadline_display,
            reasoning=reasoning_short,
        )
    else:
        deadline_display = suggestion.suggested_deadline or deadline_str or "без изменений"
        text = (get_text("llm_router.workload_suggest_new_deadline") or "⚠️ {assignee} загружен.\n\nПредложение: «{task_name}» — дедлайн <b>{deadline}</b>.\n\n{reasoning}").format(
            assignee=assignee_display,
            task_name=task_name,
            deadline=deadline_display,
            reasoning=reasoning_short,
        )

    accept_text = get_text("llm_router.workload_accept_btn") or "✅ Принять"
    decline_text = get_text("llm_router.workload_decline_btn") or "❌ Оставить как есть"

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=accept_text, callback_data=f"{WORKLOAD_CHOICE_PREFIX}:{INLINE_CHOICE_CONFIRM}"),
            InlineKeyboardButton(text=decline_text, callback_data=f"{WORKLOAD_CHOICE_PREFIX}:{INLINE_CHOICE_IGNORE}"),
        ],
    ])

    internal_status = f"{_INTERNAL_CHANGING_PREFIX}:{user_id}"
    lock_set = False
    if task_id:
        try:
            async with get_session() as session:
                from sqlalchemy import update as sa_update
                await session.execute(
                    sa_update(Task)
                    .where(Task.task_id == task_id, Task.status == "active")
                    .values(status=internal_status)
                )
            lock_set = True
        except Exception as e:
            logger.warning("suggest_redistribution: internal_changing lock error: %s", e)

    try:
        sent = await safe_call(
            bot.send_message,
            chat_id=int(user_id),
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
        sent_message_id = getattr(sent, "message_id", 0) or 0

        choice = await await_inline_choice(
            int(user_id),
            sent_message_id,
            allowed_user_id=user_id,
            timeout_s=300,
        )
        state["workload_choice"] = choice
        logger.info("suggest_redistribution: user chose %s", choice)

        if choice == INLINE_CHOICE_CONFIRM:
            result_text = get_text("llm_router.workload_accepted") or "✅ Изменения приняты"
            _apply_suggestion_to_state(state, suggestion)
            if task_id:
                await _persist_suggestion_to_db(task_id, suggestion, deadline_str)
                try:
                    if suggestion.suggest_type == "new_assignee":
                        await _notify_workload_reassignment_dm(
                            bot,
                            task_id=task_id,
                            action=action,
                            chat_id=chat_id,
                            old_assignee_user_id=assignee_user_id,
                            old_assignee_raw=assignee,
                            new_assignee_user_id=suggestion.suggested_assignee_user_id,
                        )
                    else:
                        await _notify_assignee_task_changed_dm(state)
                except Exception as e_notify:
                    logger.warning("suggest_redistribution notify error: %s", e_notify)
        else:
            result_text = get_text("llm_router.workload_declined") or "Оставлено без изменений"

        try:
            await sent.edit_text(result_text, reply_markup=None)
        except Exception:
            pass
    except Exception as e:
        logger.warning("suggest_redistribution error: %s", e)
    finally:
        if lock_set and task_id:
            try:
                async with get_session() as session:
                    from sqlalchemy import update as sa_update
                    await session.execute(
                        sa_update(Task)
                        .where(Task.task_id == task_id, Task.status == internal_status)
                        .values(status="active")
                    )
            except Exception as e:
                logger.warning("suggest_redistribution: internal_changing unlock error: %s", e)

    return state


async def _persist_suggestion_to_db(task_id: int, suggestion, fallback_deadline: str) -> None:
    """Записывает принятое предложение (дедлайн / исполнитель) в БД через update_task_fields_in_db."""
    from .task_ops import update_task_fields_in_db
    try:
        new_deadline = _parse_deadline_iso(suggestion.suggested_deadline or fallback_deadline) if suggestion.suggested_deadline else None

        if suggestion.suggest_type == "new_assignee" and (suggestion.suggested_assignee_username or suggestion.suggested_assignee_user_id):
            raw_username = (suggestion.suggested_assignee_username or "").lstrip("@") or None
            new_assignees = [{
                "username": raw_username,
                "user_id": suggestion.suggested_assignee_user_id,
                "nickname": suggestion.suggested_assignee_nickname,
            }]
            assignee_str = f"@{raw_username}" if raw_username else None
            await update_task_fields_in_db(
                task_id,
                assignees=new_assignees,
                assignee=assignee_str,
                assignee_user_id=suggestion.suggested_assignee_user_id,
                deadline=new_deadline,
            )
        elif new_deadline:
            await update_task_fields_in_db(task_id, deadline=new_deadline)
    except Exception as e:
        logger.warning("persist_suggestion_to_db error: %s", e)


def _apply_suggestion_to_state(state: RouterState, suggestion) -> None:
    """Применяет предложенные изменения (дедлайн/исполнитель) к normalized в state."""
    vr = state.get("validation_result") or {}
    norm = dict(vr.get("normalized") or {})

    if suggestion.suggest_type == "new_assignee" and (suggestion.suggested_assignee_username or suggestion.suggested_assignee_user_id):
        new_assignees = []
        if suggestion.suggested_assignee_username:
            new_assignees.append({
                "username": suggestion.suggested_assignee_username,
                "user_id": suggestion.suggested_assignee_user_id,
                "nickname": suggestion.suggested_assignee_nickname,
            })
        elif suggestion.suggested_assignee_user_id:
            new_assignees.append({
                "username": None,
                "user_id": suggestion.suggested_assignee_user_id,
                "nickname": suggestion.suggested_assignee_nickname,
            })
        if new_assignees:
            norm["assignees"] = new_assignees
        if suggestion.suggested_deadline:
            norm["deadline"] = suggestion.suggested_deadline
    elif suggestion.suggested_deadline:
        norm["deadline"] = suggestion.suggested_deadline

    vr["normalized"] = norm
    state["validation_result"] = vr
