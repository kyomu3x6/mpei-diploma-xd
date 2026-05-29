"""Узлы графа для inline-клавиатур."""

from typing import Dict, Optional
from datetime import datetime

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from sqlalchemy import select, update

from bot.utils.logger import logger
from bot.utils.helpers import escape_html, format_group_link
from bot.services.infra.locale_loader import get_text
from bot.services.llm.validator import llm_style_creator
from bot.services.messaging.messages_store import record_message_metadata
from bot.services.messaging.group_history import append_group_message
from bot.services.tasks.task_queries import set_task_status_changing_for_user
from bot.services.analytics.metrics import record_task_event
from bot.utils.retry import safe_call
from database.engine import get_session
from database.models import Task, Group, User_group

from ..state import RouterState
from ..helpers import (
    _extract_message_identities,
    _notify_assignee_dm_from_state,
    _get_changing_normalized,
    _parse_deadline_iso,
    _format_assignee_display,
    _style_intro_and_format,
    # Новые хелперы для множественных адресатов
    parse_llm_assignees,
    format_assignees_display,
)
from ..waiters import (
    await_inline_choice,
    await_group_choice,
    await_text_input,
    INLINE_CHOICE_PREFIX,
    INLINE_CHOICE_CONFIRM,
    INLINE_CHOICE_CHANGE,
    INLINE_CHOICE_DELETE,
    INLINE_CHOICE_IGNORE,
    INLINE_CHOICE_MANUAL,
    GROUP_CHOICE_PREFIX,
)


async def _node_offer_inline_choice(state: RouterState) -> RouterState:
    logger.info("→ node: offer_inline_choice | msg_id=%s", getattr(state.get("message"), "message_id", None))
    chat_id, user_id, _ = _extract_message_identities(state)
    msg = state.get("message")
    if msg is None or chat_id is None or user_id is None:
        state["inline_choice"] = INLINE_CHOICE_IGNORE
        return state

    # Клавиатура: три кнопки в первом ряду, одна кнопка "Ввести вручную" во втором ряду
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅", callback_data=f"{INLINE_CHOICE_PREFIX}:{INLINE_CHOICE_CONFIRM}"),
            InlineKeyboardButton(text="✏️", callback_data=f"{INLINE_CHOICE_PREFIX}:{INLINE_CHOICE_CHANGE}"),
            InlineKeyboardButton(text="🚫", callback_data=f"{INLINE_CHOICE_PREFIX}:{INLINE_CHOICE_DELETE}"),
        ],
        [
            InlineKeyboardButton(
                text=get_text("llm_router.inline_manual_button") or "✍️ Ввести вручную",
                callback_data=f"{INLINE_CHOICE_PREFIX}:{INLINE_CHOICE_MANUAL}"
            ),
        ]
    ])

    try:
        summary_msg = state.get("task_summary_message")
        if summary_msg and hasattr(summary_msg, "edit_reply_markup"):
            sent = await safe_call(summary_msg.edit_reply_markup, reply_markup=keyboard)
            if not sent or not hasattr(sent, "message_id"):
                sent = summary_msg
        else:
            confirm_prompt = get_text("llm_router.inline_confirm_prompt") or "Подтверждаем задачу?"
            sent = await safe_call(msg.answer, confirm_prompt, reply_markup=keyboard)
    except Exception as e:
        logger.warning(f"_node_offer_inline_choice send error: {e}")
        state["inline_choice"] = INLINE_CHOICE_IGNORE
        return state

    try:
        value = await await_inline_choice(chat_id, getattr(sent, "message_id", 0) or 0, allowed_user_id=user_id, timeout_s=300)
        state["inline_choice"] = value
        # Нужен для reply с предложением дедлайна после подтверждения.
        if value in (INLINE_CHOICE_CONFIRM, INLINE_CHOICE_MANUAL):
            state["confirm_message_id"] = getattr(sent, "message_id", None)
        # Зафиксируем выбор команды в метриках (TaskMetricEvent.choice_*).
        # Для привязки к задаче используем updated_task_id / created_task_id из state,
        # если они есть; при отсутствии task_id событие не пишем.
        task_id = state.get("updated_task_id") or state.get("created_task_id")
        if task_id:
            try:
                async with get_session() as session:
                    await record_task_event(
                        session,
                        event_type=f"{INLINE_CHOICE_PREFIX}_{value}",
                        task_id=int(task_id),
                        user_id=user_id,
                        chat_id=chat_id,
                        source="inline_choice",
                        payload={
                            "inline_choice": value,
                        },
                        created_at=datetime.now().astimezone(),
                    )
            except Exception as e:
                logger.warning(f"_node_offer_inline_choice metrics error: {e}")
        # Снять клавиатуру в любом случае
        try:
            await safe_call(sent.edit_reply_markup, reply_markup=None)
        except Exception:
            pass
        # Оригинальный текст сообщения (для сохранения описания задачи)
        original_text = getattr(sent, "html_text", None) or getattr(sent, "text", None) or ""
        # На таймаут пометить сообщением
        if value == INLINE_CHOICE_IGNORE:
            try:
                prefix = get_text("llm_router.inline_reaction_in_progress") or "✅ Подтверждаю"
                new_text = f"{prefix}\n\n{original_text}" if original_text else prefix
                await safe_call(sent.edit_text, new_text, parse_mode="HTML")
            except Exception:
                pass
        elif value == INLINE_CHOICE_MANUAL:
            # Обработка "Ввести вручную"
            try:
                # 1. Отправить prompt для ввода
                manual_prompt = get_text("llm_router.inline_manual_input_prompt") or "✍️ Введите описание задачи:"
                await safe_call(sent.edit_text, manual_prompt)
                
                # 2. Дождаться текстового ввода через waiter
                user_text = await await_text_input(chat_id, user_id, timeout_s=300)
                
                if user_text:
                    # 3. Обновить task.task в БД
                    task_id = state.get("updated_task_id") or state.get("created_task_id")
                    if task_id:
                        async with get_session() as session:
                            await session.execute(
                                update(Task).where(Task.task_id == task_id).values(task=user_text)
                            )
                            await session.commit()
                    
                    # 4. Отправить подтверждение
                    confirm_text = (
                        get_text("llm_router.inline_manual_input_confirmed") or 
                        "✅ Задача сохранена!\nЗадача: {task}"
                    ).format(task=escape_html(user_text))
                    await safe_call(sent.edit_text, confirm_text, parse_mode="HTML")
                    
                    # Продолжить как confirm (роутинг в группу)
                    state["inline_choice"] = INLINE_CHOICE_CONFIRM
                else:
                    # Таймаут — продолжаем как ignore
                    state["inline_choice"] = INLINE_CHOICE_IGNORE
                    try:
                        timeout_text = get_text("llm_router.inline_manual_input_timeout") or "⏱ Время ожидания истекло"
                        await safe_call(sent.edit_text, timeout_text)
                    except Exception:
                        pass
            except Exception as e:
                logger.warning(f"_node_offer_inline_choice manual input error: {e}")
                state["inline_choice"] = INLINE_CHOICE_IGNORE
        elif value == INLINE_CHOICE_CONFIRM:
            try:
                prefix = get_text("llm_router.inline_reaction_confirmed") or "✅ Подтверждено"
                new_text = f"{prefix}\n\n{original_text}" if original_text else prefix
                edited = await safe_call(sent.edit_text, new_text, parse_mode="HTML")
                try:
                    await record_message_metadata(edited, text=new_text)
                except Exception:
                    pass
            except Exception:
                pass
        elif value == INLINE_CHOICE_CHANGE:
            try:
                change_prompt = get_text("llm_router.inline_change_prompt") or "✏️ Расскажите, что хотите изменить"
                edited = await safe_call(sent.edit_text, change_prompt)
                try:
                    await record_message_metadata(edited, text=change_prompt)
                except Exception:
                    pass
                try:
                    if sent.chat and sent.text:
                        await append_group_message(
                            int(sent.chat.id),
                            change_prompt,
                            getattr(sent, "date", None),
                            int(sent.from_user.id) if sent.from_user and getattr(sent.from_user, "id", None) else None,
                            (sent.from_user.username or "").strip() if sent.from_user and getattr(sent.from_user, "username", None) else None,
                        )
                except Exception:
                    pass
            except Exception:
                pass
        else:
            try:
                delete_text = get_text("llm_router.inline_delete_confirm") or "🚫 Задача отменена"
                edited = await safe_call(sent.edit_text, delete_text)
                try:
                    await record_message_metadata(edited, text=delete_text)
                except Exception:
                    pass
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"_node_offer_inline_choice await error: {e}")
        state["inline_choice"] = INLINE_CHOICE_IGNORE

    return state


async def _node_choice_change_placeholder(state: RouterState) -> RouterState:
    logger.info("→ node: choice_change_placeholder | choice=%s", state.get("inline_choice"))
    # Берём task_id из одного из состояний (updated_task_id приоритетнее)
    task_id = state.get("updated_task_id") or state.get("created_task_id")
    if not task_id:
        logger.warning("choice_change_placeholder: task_id is missing")
        return state

    # Определяем user_id из сообщения и выставляем changing:{user_id}
    _, user_id, _ = _extract_message_identities(state)
    if user_id is None:
        logger.warning("choice_change_placeholder: user_id is missing, skip changing status")
        return state

    try:
        await set_task_status_changing_for_user(task_id, user_id)
        state["updated_task_id"] = task_id
        state["updated_task_status"] = f"changing:{user_id}"
        logger.info("choice_change_placeholder: task_id=%s set to changing:%s", task_id, user_id)
    except Exception as e:
        logger.warning(f"choice_change_placeholder set changing failed: {e}")

    return state


async def _node_choice_delete_placeholder(state: RouterState) -> RouterState:
    logger.info("→ node: choice_delete_placeholder | choice=%s", state.get("inline_choice"))
    # Берём task_id из одного из состояний (updated_task_id приоритетнее)
    task_id = state.get("updated_task_id") or state.get("created_task_id")
    if not task_id:
        logger.warning("choice_delete_placeholder: task_id is missing")
        return state

    try:
        async with get_session() as session:
            await session.execute(
                update(Task)
                .where(Task.task_id == task_id)
                .values(status="ignored")
            )
            logger.info("choice_delete_placeholder: task_id=%s set to ignored", task_id)
    except Exception as e:
        logger.warning(f"choice_delete_placeholder DB error: {e}")

    return state


async def _node_offer_task_change_confirmation(state: RouterState) -> RouterState:
    """Узел подтверждения изменения задачи перед применением изменений."""
    logger.info("→ node: offer_task_change_confirmation | msg_id=%s", getattr(state.get("message"), "message_id", None))
    chat_id, user_id, _ = _extract_message_identities(state)
    msg = state.get("message")
    if msg is None or chat_id is None or user_id is None:
        state["change_confirmation"] = INLINE_CHOICE_IGNORE
        return state

    # Получаем информацию о задаче для отображения
    changing = state.get("changing_task") or {}
    task_id = changing.get("task_id")
    normalized = _get_changing_normalized(state)
    
    # Формируем текст задачи с изменениями
    action = normalized.get("action") or changing.get("task") or ""
    
    # Обработка assignees (множественные адресаты)
    assignees = parse_llm_assignees(normalized)
    if not assignees and changing.get("assignees"):
        assignees = changing.get("assignees")
    
    deadline_src = normalized.get("deadline") or (changing.get("expiration") if changing.get("expiration") else None)
    deadline = _parse_deadline_iso(deadline_src)
    priority = normalized.get("priority") or changing.get("priority")
    
    # Формируем сообщение с информацией о задаче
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
    
    # Формируем текст подтверждения
    assignees_display = format_assignees_display(assignees)
    try:
        confirm_text = await _style_intro_and_format(
            "llm_router.change_confirm_prompt",
            chat_id,
            state=state,
            action=escape_html(action or ""),
            assignee=assignees_display,
            priority_line=priority_line,
            deadline_line=deadline_line,
        )
    except Exception:
        confirm_text = get_text("llm_router.change_confirm_prompt") or "Изменить задачу?"
        try:
            confirm_text = confirm_text.format(
                action=escape_html(action or ""),
                assignee=assignees_display,
                priority_line=priority_line,
                deadline_line=deadline_line,
            )
        except Exception:
            confirm_text = "Изменить задачу?"

    # Клавиатура с двумя кнопками: подтвердить и отмена
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=get_text("llm_router.change_confirm_button") or "✅ Подтвердить",
                callback_data=f"{INLINE_CHOICE_PREFIX}:{INLINE_CHOICE_CONFIRM}"
            ),
            InlineKeyboardButton(
                text=get_text("llm_router.change_cancel_button") or "❌ Отмена",
                callback_data=f"{INLINE_CHOICE_PREFIX}:{INLINE_CHOICE_IGNORE}"
            ),
        ]
    ])

    try:
        sent = await safe_call(msg.answer, confirm_text, reply_markup=keyboard, parse_mode="HTML")
    except Exception as e:
        logger.warning(f"_node_offer_task_change_confirmation send error: {e}")
        state["change_confirmation"] = INLINE_CHOICE_IGNORE
        return state

    try:
        value = await await_inline_choice(chat_id, getattr(sent, "message_id", 0) or 0, allowed_user_id=user_id, timeout_s=300)
        state["change_confirmation"] = value
        
        # Зафиксируем выбор в метриках
        if task_id:
            try:
                async with get_session() as session:
                    await record_task_event(
                        session,
                        event_type=f"change_confirmation_{value}",
                        task_id=int(task_id),
                        user_id=user_id,
                        chat_id=chat_id,
                        source="change_confirmation",
                        payload={
                            "change_confirmation": value,
                        },
                        created_at=datetime.now().astimezone(),
                    )
            except Exception as e:
                logger.warning(f"_node_offer_task_change_confirmation metrics error: {e}")
        
        # Снять клавиатуру
        try:
            await safe_call(sent.edit_reply_markup, reply_markup=None)
        except Exception:
            pass
        
        # Обновить сообщение в зависимости от выбора
        if value == INLINE_CHOICE_IGNORE:
            try:
                cancel_text = get_text("llm_router.change_cancelled") or "❌ Изменение отменено"
                edited = await safe_call(sent.edit_text, cancel_text)
                try:
                    await record_message_metadata(edited, text=cancel_text)
                except Exception:
                    pass
            except Exception:
                pass
        elif value == INLINE_CHOICE_CONFIRM:
            try:
                confirmed_text = get_text("llm_router.change_confirmed") or "✅ Изменение подтверждено"
                edited = await safe_call(sent.edit_text, confirmed_text)
                try:
                    await record_message_metadata(edited, text=confirmed_text)
                except Exception:
                    pass
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"_node_offer_task_change_confirmation await error: {e}")
        state["change_confirmation"] = INLINE_CHOICE_IGNORE

    return state


async def _node_route_task_to_group(state: RouterState) -> RouterState:
    """Маршрутизация задачи в выбранный групповой чат пользователя (приватный сценарий).

    Правила:
    - Если текущий чат не приватный (chat_id != user_id) — ничего не делаем.
    - Иначе достаём все группы пользователя из users_group; 0/1/N:
      * 0 — статус задачи -> ignored, сообщение о необходимости добавить бота в чат
      * 1 — обновляем Task.chat_id, сообщение "Задача направлена"
      * N — показываем inline-клавиатуру по группам, ждём выбора без таймаута,
            обновляем Task.chat_id, сообщение "Задача направлена"
    - Если задача себе (from_ == to_ или user_id == to_user_id) — показываем кнопку "себе"
    - Если задача другому — исключаем приватный чат из списка
    """
    logger.info("→ node: route_task_to_group | msg_id=%s", getattr(state.get("message"), "message_id", None))
    msg = state.get("message")
    chat_id, user_id, _ = _extract_message_identities(state)
    if msg is None or chat_id is None or user_id is None:
        return state

    # Ничего не делаем, если текущий чат не приватный (требование)
    if chat_id != user_id:
        # Отправим DM назначенному исполнителю (по данным текущей задачи)
        try:
            await _notify_assignee_dm_from_state(state)
        except Exception as e:
            logger.warning(f"offer_inline_choice notify error: {e}")
        return state

    # Определяем task_id из state
    task_id = state.get("updated_task_id") or state.get("created_task_id")
    if not task_id:
        logger.warning("route_task_to_group: missing task_id in state")
        return state

    # Получаем данные задачи для проверки адресата
    task_from: str | None = None
    task_to: str | None = None
    task_to_user_id: int | None = None
    try:
        async with get_session() as session:
            task_row = await session.execute(
                select(Task.from_, Task.to_, Task.to_user_id).where(Task.task_id == task_id)
            )
            task_data = task_row.first()
            if task_data:
                task_from = task_data[0]
                task_to = task_data[1]
                task_to_user_id = task_data[2]
    except Exception as e:
        logger.warning(f"route_task_to_group: failed to fetch task data: {e}")

    # Определяем, ставит ли пользователь задачу себе
    is_self_task = False
    if task_to_user_id is not None and task_to_user_id == user_id:
        is_self_task = True
    elif task_from and task_to and task_from == task_to:
        is_self_task = True

    logger.info(f"route_task_to_group: is_self_task={is_self_task}, from={task_from}, to={task_to}, to_user_id={task_to_user_id}")

    # Достаём группы пользователя (уникальные chat_id) + имена чатов, если есть
    try:
        async with get_session() as session:
            rows = await session.execute(
                select(User_group.chat_id, Group.tg_group_name)
                .select_from(User_group)
                .outerjoin(Group, Group.tg_chat_id == User_group.chat_id)
                .where(User_group.tg_user_id == user_id)
            )
            mappings = rows.all()

            groups_map: Dict[int, Optional[str]] = {}
            for r in mappings:
                # r[0] -> chat_id, r[1] -> tg_group_name (может быть None)
                try:
                    gid = int(r[0])
                except Exception:
                    continue
                groups_map[gid] = r[1]

            # Формируем список групп с учётом is_self_task
            group_items: list[tuple[int, str]] = []
            self_option_text = get_text("llm_router.private_route_self_option") or "себе"
            
            for gid, name in groups_map.items():
                if gid == user_id:
                    # Это приватный чат (себе)
                    if is_self_task:
                        # Задача себе — показываем кнопку "себе"
                        group_items.append((gid, self_option_text))
                    # Если задача не себе — пропускаем эту опцию
                else:
                    # Обычная группа
                    group_items.append((gid, (name or str(gid))))

            if not group_items:
                # Нет подходящих групп — переводим задачу в ignored
                await session.execute(
                    update(Task).where(Task.task_id == task_id).values(
                        status="ignored",
                        updated_at=datetime.now().astimezone()
                    )
                )
                try:
                    warning_text = get_text("llm_router.private_no_groups_warning") or "Чтобы я могла поставить задачу, сначала добавьте меня в чат"
                    styled_text = await llm_style_creator(warning_text, user_id)
                    await safe_call(msg.answer, styled_text or warning_text)
                except Exception:
                    pass
                return state

            if len(group_items) == 1:
                # Единственная группа — направляем сразу
                selected_chat_id = group_items[0][0]
                await session.execute(
                    update(Task).where(Task.task_id == task_id).values(chat_id=selected_chat_id)
                )
                await session.commit()
                
                # Проверяем: это задача себе или в группу
                if selected_chat_id == user_id:
                    # Задача себе — специальное сообщение
                    try:
                        route_text = get_text("llm_router.private_route_success_self_message") or "Задача поставлена вам"
                        await safe_call(msg.answer, route_text, parse_mode="HTML")
                    except Exception:
                        pass
                else:
                    # Задача в группу
                    result = await session.execute(
                        select(Group).where(Group.tg_chat_id == selected_chat_id)
                    )
                    group = result.scalar_one_or_none()
                    tg_group_name = group.tg_group_name if group else str(selected_chat_id)
                    invite_link = group.invite_link if group else None
                    formatted_group = format_group_link(tg_group_name, invite_link, is_private=True)
                    try:
                        route_text = get_text(
                            "llm_router.private_route_success_group_message"
                        ).format(tg_group_name=formatted_group)
                        await safe_call(msg.answer, route_text, parse_mode="HTML")
                    except Exception:
                        pass
                try:
                    await _notify_assignee_dm_from_state(state)
                except Exception as e:
                    logger.warning(f"offer_inline_choice notify error: {e}")
                return state

    except Exception as e:
        logger.warning(f"route_task_to_group DB fetch error: {e}")
        return state

    # Если групп больше одной — предлагаем выбор
    # Сформируем клавиатуру: по одной кнопке на строку
    try:
        keyboard_rows: list[list[InlineKeyboardButton]] = []
        for gid, name in sorted(group_items, key=lambda x: str(x[1]).lower()):
            title = (name or str(gid))
            keyboard_rows.append([
                InlineKeyboardButton(text=title, callback_data=f"{GROUP_CHOICE_PREFIX}:{gid}")
            ])
        keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)

        select_prompt = get_text(
            "llm_router.private_route_select_group_prompt"
        ) or "Выберите чат для задачи:"
        sent = await safe_call(msg.answer, select_prompt, reply_markup=keyboard)
    except Exception as e:
        logger.warning(f"route_task_to_group send keyboard error: {e}")
        return state

    # Ждём выбор пользователя без таймаута
    try:
        value = await await_group_choice(chat_id, getattr(sent, "message_id", 0) or 0, allowed_user_id=user_id)
        try:
            await safe_call(sent.edit_reply_markup, reply_markup=None)
        except Exception:
            pass
        try:
            selected_chat_id = int(str(value).strip())
        except Exception:
            selected_chat_id = None
        if selected_chat_id is None:
            return state

        async with get_session() as session:
            await session.execute(
                update(Task).where(Task.task_id == task_id).values(chat_id=selected_chat_id)
            )
            
            # Проверяем: это задача себе или в группу
            if selected_chat_id == user_id:
                # Задача себе — специальное сообщение
                try:
                    route_text = get_text("llm_router.private_route_success_self_message") or "Задача поставлена вам"
                    await safe_call(msg.answer, route_text, parse_mode="HTML")
                except Exception:
                    pass
            else:
                # Задача в группу
                result = await session.execute(
                    select(Group).where(Group.tg_chat_id == selected_chat_id)
                )
                group = result.scalar_one_or_none()
                tg_group_name = group.tg_group_name if group else str(selected_chat_id)
                invite_link = group.invite_link if group else None
                formatted_group = format_group_link(tg_group_name, invite_link, is_private=True)
                try:
                    route_text = get_text(
                        "llm_router.private_route_success_group_message"
                    ).format(tg_group_name=formatted_group)
                    await safe_call(msg.answer, route_text, parse_mode="HTML")
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"route_task_to_group await error: {e}")

    # Отправим DM назначенному исполнителю (по данным текущей задачи)
    try:
        await _notify_assignee_dm_from_state(state)
    except Exception as e:
        logger.warning(f"offer_inline_choice notify error: {e}")

    return state
