"""Вспомогательные функции для llm_router."""

from typing import Any, Dict, Optional, Tuple, List
from datetime import datetime

from sqlalchemy import select, func
from aiogram.types import Message

from bot.utils.logger import logger
from bot.utils.helpers import escape_html, format_group_link
from bot.services.llm.validator import (
    build_trace_entry,
    append_to_trace,
    llm_style_creator,
    llm_style_creator_with_metrics,
)
from bot.services.infra.locale_loader import get_text
from bot.services.messaging.messages_store import answer_and_record
from bot.utils.retry import safe_call
from database.engine import get_session
from database.models import Task, User_group, User_reg, User_new, Group, LLMTimingLog

from .state import RouterState


async def log_llm_timing(
    state: RouterState,
    request_type: str,
    duration_ms: int,
    success: bool = True,
    task_id: Optional[int] = None,
    payload: Optional[Dict[str, Any]] = None,
    openai_processing_ms: Optional[int] = None,
    x_request_id: Optional[str] = None,
    model: Optional[str] = None,
    prompt_tokens: Optional[int] = None,
    completion_tokens: Optional[int] = None,
) -> None:
    """Сохраняет время выполнения LLM-запроса в БД.
    
    Args:
        state: Текущее состояние графа (для session_id, chat_id, user_id)
        request_type: Тип запроса (router, creation_validation, etc.)
        duration_ms: Время выполнения в миллисекундах (полное время от отправки до получения ответа)
        success: Успешность запроса
        task_id: ID задачи (если известен)
        payload: Дополнительные данные (from_voice, retry_attempt, etc.)
        openai_processing_ms: Время обработки на стороне OpenAI (из заголовка openai-processing-ms)
        x_request_id: ID запроса от OpenAI (из заголовка x-request-id)
        model: Название модели (grok-4-fast, grok-4, etc.)
        prompt_tokens: Количество токенов в промпте
        completion_tokens: Количество токенов в ответе
    """
    try:
        session_id = state.get("llm_session_id")
        if not session_id:
            logger.warning("log_llm_timing: missing llm_session_id")
            return
        
        chat_id, user_id, _ = _extract_message_identities(state)
        
        # Берём task_id из аргумента или из state
        if task_id is None:
            task_id = state.get("created_task_id") or state.get("updated_task_id")
        
        # Вычисляем network_overhead_ms если есть openai_processing_ms
        network_overhead_ms = None
        if openai_processing_ms is not None:
            network_overhead_ms = duration_ms - openai_processing_ms
        
        async with get_session() as session:
            log_entry = LLMTimingLog(
                session_id=session_id,
                task_id=task_id,
                chat_id=chat_id,
                user_id=user_id,
                request_type=request_type,
                duration_ms=duration_ms,
                openai_processing_ms=openai_processing_ms,
                network_overhead_ms=network_overhead_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=model,
                x_request_id=x_request_id,
                success=success,
                payload=payload,
            )
            session.add(log_entry)
    except Exception as e:
        logger.warning(f"log_llm_timing error: {e}")


def _update_trace_in_state(state: RouterState, user_message: str, assistant_response: str, reasoning: str) -> None:
    """Обновляет trace в состоянии, добавляя новую запись взаимодействия."""
    if "trace" not in state:
        state["trace"] = {"interactions": []}
    
    new_entry = build_trace_entry(user_message, assistant_response, reasoning)
    current_interactions = state["trace"].get("interactions", [])
    state["trace"]["interactions"] = append_to_trace(current_interactions, new_entry)


async def _send_thinking_message(state: RouterState, text_key: str) -> None:
    """Отправляет временное сообщение о том, что бот «думает», и сохраняет его в state."""
    msg = state.get("message")
    if not msg:
        return
    try:
        text = get_text(text_key)
    except Exception as e:
        logger.warning(f"_send_thinking_message: get_text error for key={text_key}: {e}")
        return
    if not text:
        return
    reply_to_id = getattr(msg, "message_id", None)
    try:
        sent = await answer_and_record(msg, text, reply_to_message_id=reply_to_id)
        state["thinking_message"] = sent
    except Exception as e:
        logger.warning(f"_send_thinking_message: failed to send thinking message: {e}")


async def _delete_thinking_message(state: RouterState) -> None:
    """Удаляет временное thinking-сообщение, если оно есть, и очищает state."""
    thinking = state.get("thinking_message")
    if not thinking:
        return
    try:
        delete_method = getattr(thinking, "delete", None)
        if callable(delete_method):
            await safe_call(delete_method)
    except Exception as e:
        logger.warning(f"_delete_thinking_message: failed to delete thinking message: {e}")
    finally:
        state["thinking_message"] = None


async def _send_trash_apology_message(state: RouterState) -> None:
    """Отправляет извинение пользователю, когда сообщение определено как 'мусор' (trash)."""
    import time
    
    msg = state.get("message")
    if not msg:
        return
    
    # Извлекаем chat_id для llm_style_creator
    try:
        chat_id = int(getattr(getattr(msg, "chat", None), "id", None)) if msg and getattr(msg, "chat", None) else None
    except Exception:
        chat_id = None
    
    # Получаем базовый текст из локализации
    try:
        base_text = get_text("llm_router.trash_message_apology")
    except Exception as e:
        logger.warning(f"_send_trash_apology_message: get_text error: {e}")
        return
    
    if not base_text:
        logger.warning("_send_trash_apology_message: empty text from localization")
        return
    
    # Стилизуем через LLM
    start_ms = int(time.monotonic() * 1000)
    style_result = None
    try:
        style_result = await llm_style_creator_with_metrics(base_text, chat_id)
        styled_text = style_result.content
    except Exception as e:
        logger.warning(f"_send_trash_apology_message: llm_style_creator error: {e}")
        styled_text = base_text  # Фолбэк на базовый текст
    duration_ms = int(time.monotonic() * 1000) - start_ms
    
    await log_llm_timing(
        state=state,
        request_type="style_trash",
        duration_ms=duration_ms,
        success=styled_text is not None and styled_text != base_text,
        openai_processing_ms=style_result.openai_processing_ms if style_result else None,
        x_request_id=style_result.x_request_id if style_result else None,
        model=style_result.model if style_result else None,
        prompt_tokens=style_result.prompt_tokens if style_result else None,
        completion_tokens=style_result.completion_tokens if style_result else None,
    )
    
    # Отправляем сообщение
    try:
        reply_to_id = getattr(msg, "message_id", None)
        await answer_and_record(msg, styled_text, reply_to_message_id=reply_to_id)
    except Exception as e:
        logger.warning(f"_send_trash_apology_message: failed to send apology message: {e}")


def _parse_deadline_iso(dt: Optional[str]) -> Optional[datetime]:
    """Пытаемся распарсить ISO-дату/время; при ошибке возвращаем None.

    Всегда интерпретируем время как московское (Europe/Moscow, UTC+3):
    - Если таймзоны нет — считаем, что это московское время
    - Если есть UTC/другая таймзона — конвертируем в московскую
    """
    if not dt:
        return None
    try:
        from zoneinfo import ZoneInfo
        moscow_tz = ZoneInfo("Europe/Moscow")
        parsed = datetime.fromisoformat(dt)
        if parsed.tzinfo is None:
            # Naive datetime — считаем что это московское время
            parsed = parsed.replace(tzinfo=moscow_tz)
        else:
            # Есть таймзона (UTC или другая) — конвертируем в Москву
            parsed = parsed.astimezone(moscow_tz)
        return parsed
    except Exception:
        return None


def _extract_message_identities(state: RouterState) -> Tuple[Optional[int], Optional[int], Optional[str]]:
    """Извлечь chat_id, user_id и username из state["message"]."""
    message = state.get("message")
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None)) if message and getattr(message, "chat", None) else None
    except Exception:
        chat_id = None
    try:
        user_id = int(getattr(getattr(message, "from_user", None), "id", None)) if message and getattr(message, "from_user", None) else None
    except Exception:
        user_id = None
    try:
        u = getattr(getattr(message, "from_user", None), "username", None)
        username = (u or "").strip() or None
    except Exception:
        username = None
    return chat_id, user_id, username


def _build_from_field(username: Optional[str], user_id: Optional[int], nickname: Optional[str] = None) -> Optional[str]:
    """Собрать поле from_: приоритет username, затем nickname, затем user_id, иначе None.
    
    Args:
        username: Telegram username пользователя (без @)
        user_id: Telegram user_id
        nickname: Полное имя пользователя из User_group
    
    Returns:
        @username, nickname, или str(user_id)
    """
    if username:
        return f"@{username}"
    if nickname:
        return nickname
    if user_id is not None:
        return str(user_id)
    return None


def _format_assignee_display(assignee: Optional[str], assignee_user_id: Optional[int]) -> str:
    """Форматировать assignee для отображения в сообщениях.
    
    Если assignee начинается с "@" (username), возвращает как есть.
    Если assignee - никнейм/число и есть assignee_user_id, форматирует как HTML-ссылку.
    Сохраняет регистр никнейма.
    
    Args:
        assignee: Имя назначенного пользователя (@username, никнейм или user_id)
        assignee_user_id: Telegram user_id назначенного пользователя
        
    Returns:
        Форматированная строка для HTML-вывода (экранированная)
    """
    if not assignee:
        return ""
    
    # Если это username (начинается с @), оставляем как есть
    if assignee.startswith("@"):
        return escape_html(assignee)
    
    # Если есть user_id, создаём кликабельную ссылку
    if assignee_user_id is not None:
        try:
            # Создаём HTML-ссылку с сохранением регистра
            return f'<a href="tg://user?id={int(assignee_user_id)}">{escape_html(assignee)}</a>'
        except Exception:
            # Если что-то пошло не так, возвращаем экранированный текст
            return escape_html(assignee)
    
    # Fallback: просто экранированный текст
    return escape_html(assignee)


async def _get_user_nickname(user_id: int, chat_id: int) -> Optional[str]:
    """Получить nickname пользователя из User_group по user_id и chat_id.
    
    Args:
        user_id: Telegram user_id
        chat_id: ID чата
        
    Returns:
        nickname или None
    """
    try:
        async with get_session() as session:
            row = await session.execute(
                select(User_group.nickname)
                .where(User_group.tg_user_id == user_id, User_group.chat_id == chat_id)
                .limit(1)
            )
            return row.scalars().first()
    except Exception as e:
        logger.warning(f"_get_user_nickname error for user_id={user_id}, chat_id={chat_id}: {e}")
        return None


async def _get_display_name(user_id: Optional[int], username: Optional[str], chat_id: Optional[int]) -> str:
    """Получить отображаемое имя пользователя с fallback-логикой.
    
    Приоритет: @username → nickname → user_id
    
    Args:
        user_id: Telegram user_id
        username: Telegram username (без @)
        chat_id: ID чата для поиска nickname
        
    Returns:
        Отображаемое имя (всегда возвращает строку)
    """
    if username:
        return f"@{username}"
    
    if user_id is not None and chat_id is not None:
        nickname = await _get_user_nickname(user_id, chat_id)
        if nickname:
            return nickname
    
    if user_id is not None:
        return str(user_id)
    
    return "unknown_user"


async def _enrich_messages_with_nicknames(
    messages: list[Dict[str, Any]], 
    chat_id: int
) -> list[Dict[str, Any]]:
    """Обогатить список сообщений nickname из User_group.
    
    Добавляет поле display_name в каждое сообщение на основе username или nickname.
    
    Args:
        messages: Список словарей с ключами {from_user: username, user_id: int, ...}
        chat_id: ID чата
        
    Returns:
        Обогащённый список сообщений с добавленным полем display_name
    """
    if not messages:
        return messages
    
    try:
        # Извлекаем все user_id из сообщений
        user_ids = set()
        for msg in messages:
            uid = msg.get("user_id")
            if uid is not None:
                try:
                    user_ids.add(int(uid))
                except Exception:
                    pass
        
        if not user_ids:
            # Если нет user_id, просто используем username
            for msg in messages:
                username = msg.get("from_user")
                msg["display_name"] = f"@{username}" if username else "unknown"
            return messages
        
        # Один запрос: получить все записи User_group для данного chat_id
        async with get_session() as session:
            rows = await session.execute(
                select(User_group.tg_user_id, User_group.username, User_group.nickname)
                .where(User_group.chat_id == chat_id, User_group.tg_user_id.in_(user_ids))
            )
            user_data = {row[0]: {"username": row[1], "nickname": row[2]} for row in rows.all()}
        
        # Обогащаем каждое сообщение
        for msg in messages:
            uid = msg.get("user_id")
            username_from_msg = msg.get("from_user")
            
            if uid and uid in user_data:
                data = user_data[uid]
                # Приоритет: username из БД → nickname → username из msg → user_id
                if data.get("username"):
                    msg["display_name"] = data["username"]
                elif data.get("nickname"):
                    msg["display_name"] = data["nickname"]
                elif username_from_msg:
                    msg["display_name"] = f"@{username_from_msg}"
                else:
                    msg["display_name"] = str(uid)
            elif username_from_msg:
                msg["display_name"] = f"@{username_from_msg}"
            elif uid:
                msg["display_name"] = str(uid)
            else:
                msg["display_name"] = "unknown"
        
        return messages
    except Exception as e:
        logger.warning(f"_enrich_messages_with_nicknames error: {e}")
        # Фолбэк: оставляем как есть, добавляя display_name = username
        for msg in messages:
            if "display_name" not in msg:
                username = msg.get("from_user")
                msg["display_name"] = f"@{username}" if username else "unknown"
        return messages


async def _resolve_assignee_to_user_id(assignee: str, chat_id: int) -> Optional[int]:
    """Разрешить assignee (username/nickname/user_id) в tg_user_id.
    
    Пытается найти пользователя по username, nickname или числовому user_id.
    
    Args:
        assignee: Строка вида "@username", "nickname" или "12345678"
        chat_id: ID чата для поиска в User_group
        
    Returns:
        tg_user_id или None
    """
    if not assignee:
        return None
    
    # Очищаем assignee
    assignee_clean = assignee.strip()
    if assignee_clean.startswith("@"):
        assignee_clean = assignee_clean[1:]
    assignee_lower = assignee_clean.lower()
    
    try:
        # Попытка 1: Поиск по username в User_reg
        async with get_session() as session:
            row = await session.execute(
                select(User_reg.tg_user_id)
                .where(func.lower(User_reg.username) == f"@{assignee_lower}")
                .limit(1)
            )
            result = row.scalars().first()
            if result is not None:
                return int(result)
        
        # Попытка 2: Поиск по username в User_new
        async with get_session() as session:
            row = await session.execute(
                select(User_new.tg_user_id)
                .where(func.concat("@", func.lower(User_new.username)) == f"@{assignee_lower}")
                .limit(1)
            )
            result = row.scalars().first()
            if result is not None:
                return int(result)
        
        # Попытка 3 (НОВАЯ): Поиск по nickname в User_group для данного чата
        async with get_session() as session:
            row = await session.execute(
                select(User_group.tg_user_id)
                .where(
                    User_group.chat_id == chat_id,
                    func.lower(User_group.nickname) == assignee_lower
                )
                .limit(1)
            )
            result = row.scalars().first()
            if result is not None:
                return int(result)
        
        # Попытка 4 (НОВАЯ): Попытка преобразовать в int и найти по tg_user_id
        try:
            assignee_as_int = int(assignee_clean)
            async with get_session() as session:
                row = await session.execute(
                    select(User_group.tg_user_id)
                    .where(
                        User_group.chat_id == chat_id,
                        User_group.tg_user_id == assignee_as_int
                    )
                    .limit(1)
                )
                result = row.scalars().first()
                if result is not None:
                    return int(result)
        except ValueError:
            # Не число, пропускаем
            pass
        
        return None
    except Exception as e:
        logger.warning(f"_resolve_assignee_to_user_id error for assignee={assignee}, chat_id={chat_id}: {e}")
        return None


def _get_normalized(state: RouterState) -> Dict[str, Any]:
    """Безопасно получить normalized из state["validation_result"]."""
    try:
        vr = state.get("validation_result") or {}
        normalized = dict(vr.get("normalized") or {})
        return normalized
    except Exception:
        return {}


def _get_clarification_normalized(state: RouterState) -> Dict[str, Any]:
    """Безопасно получить normalized из state["clarification_result"]."""
    try:
        vr = state.get("clarification_result") or {}
        normalized = dict(vr.get("normalized") or {})
        return normalized
    except Exception:
        return {}


def _get_changing_normalized(state: RouterState) -> Dict[str, Any]:
    """Безопасно получить normalized из state["changing_result"]."""
    try:
        vr = state.get("changing_result") or {}
        normalized = dict(vr.get("normalized") or {})
        return normalized
    except Exception:
        return {}


def _get_change_validation_normalized(state: RouterState) -> Dict[str, Any]:
    """Безопасно получить normalized из state["change_validation_result"]."""
    try:
        vr = state.get("change_validation_result") or {}
        normalized = dict(vr.get("normalized") or {})
        return normalized
    except Exception:
        return {}


async def _notify_assignee_dm_from_state(state: RouterState) -> None:
    """Пробует отправить DM назначенному пользователю по последней задаче в state.

    Источники данных:
      - bot: из state['message'].bot
      - chat_id: из state['message']
      - task_id: state['updated_task_id'] или state['created_task_id'] → Task
      - assignee/action: из Task.to_/Task.task
    """
    try:
        msg = state.get("message")
        bot = getattr(msg, "bot", None)
        if bot is None:
            return

        task_id = state.get("updated_task_id") or state.get("created_task_id")
        if not task_id:
            return

        # Достаём Task и необходимые поля
        action: Optional[str] = None
        from_pm: Optional[str] = None 
        chat_id: Optional[int] = None
        priority: Optional[str] = None
        assignees_list: Optional[list] = None
        legacy_assignee_raw: Optional[str] = None
        
        try:
            async with get_session() as session:
                stmt = select(Task).where(Task.task_id == int(task_id)).limit(1)
                res = await session.execute(stmt)
                task: Optional[Task] = res.scalars().first()
                if task is None:
                    return
                action = (task.task or "").strip() or None
                from_pm = (task.from_ or "").strip() or None
                assignees_list = getattr(task, 'assignees', None)
                legacy_assignee_raw = (task.to_ or "").strip() or None
                chat_id = task.chat_id or None
                priority = (task.priority or "").strip() or None
        except Exception as e:
            logger.warning(f"notify_dm: fetch task error: {e}")
            return

        # Проверяем есть ли хоть один адресат
        if not assignees_list and not legacy_assignee_raw:
            return
        
        # Извлекаем список tg_user_id для отправки DM
        dm_user_ids = []
        
        if assignees_list and isinstance(assignees_list, list):
            # Новый формат: извлекаем user_id из каждого адресата
            for assignee_obj in assignees_list:
                if isinstance(assignee_obj, dict):
                    uid = assignee_obj.get("user_id")
                    if uid is not None:
                        try:
                            dm_user_ids.append(int(uid))
                        except (ValueError, TypeError):
                            pass
        
        # Fallback на legacy если assignees пустой
        if not dm_user_ids and legacy_assignee_raw:
            # Проверяем что это не задача самому себе
            if legacy_assignee_raw == from_pm:
                return

        # Отправляем уведомление о высоком приоритете в группу (если есть)
        if priority == "высокий" or priority == "high":
            try:
                # Форматируем список адресатов для отображения
                assignee_display = format_assignees_display(assignees_list) if assignees_list else escape_html(legacy_assignee_raw or "")
                text = get_text("llm_router.high_priority_assignee_dm").format(
                    assignee_raw=assignee_display,
                    action=escape_html(action or ""),
                )
                text = await llm_style_creator(text, chat_id)
                await safe_call(
                    bot.send_message,
                    chat_id=int(chat_id),
                    text=text,
                )
                logger.info(f"БОТ ОТПРАВИЛ СООБЩЕНИЕ {assignee_display}")
            except Exception as e:
                logger.warning(f"group notify high priority failed: {e}")

        # Legacy fallback: разрешаем assignee через username
        if not dm_user_ids and legacy_assignee_raw:
            assignee_username = legacy_assignee_raw.strip()
            if not assignee_username:
                logger.warning("notify_dm: assignee is empty")
                return
            logger.info(f"notify_dm: trying to resolve legacy assignee={assignee_username}")

            # Разрешаем assignee → tg_user_id (поддерживаем username, nickname, user_id)
            try:
                tg_user_id = await _resolve_assignee_to_user_id(assignee_username, chat_id)
                if tg_user_id is None:
                    logger.info(f"notify_dm: не удалось разрешить исполнителя {assignee_username}")
                    return
                logger.info(f"notify_dm: resolved assignee={assignee_username} to tg_user_id={tg_user_id}")
                dm_user_ids.append(tg_user_id)
            except Exception as e:
                logger.warning(f"notify_dm: assignee lookup error: {e}")
                return
        
        # Если нет ни одного user_id для DM - выходим
        if not dm_user_ids:
            logger.info("notify_dm: no dm_user_ids found")
            return

        # Имя чата и invite-ссылка для текста уведомления (DM - это всегда личка)
        chat_name = str(chat_id)
        invite_link = None
        try:
            async with get_session() as session_group:
                group_res = await session_group.execute(
                    select(Group).where(Group.tg_chat_id == chat_id).limit(1)
                )
                group = group_res.scalars().first()
                if group:
                    chat_name = group.tg_group_name or str(chat_id)
                    invite_link = group.invite_link
                else:
                    ch = await safe_call(bot.get_chat, chat_id)
                    chat_name = ch.title or (f"@{ch.username}" if getattr(ch, "username", None) else str(chat_id))
        except Exception:
            chat_name = str(chat_id)
        
        formatted_chat_name = format_group_link(chat_name, invite_link, is_private=True)

        # Отправляем DM каждому адресату
        for tg_user_id in dm_user_ids:
            try:
                text = get_text("llm_router.new_task_assignee_dm").format(
                    action=escape_html(action or ""),
                    chat_name=formatted_chat_name,
                )
                styled_text = await llm_style_creator(text, tg_user_id)
                await safe_call(
                    bot.send_message,
                    chat_id=int(tg_user_id),
                    text=styled_text or text,
                    parse_mode="HTML",
                )
                logger.info(f"notify_dm: успешно отправлено DM для tg_user_id={tg_user_id}")
            except Exception as e:
                logger.warning(f"notify_dm: DM send failed for tg_user_id={tg_user_id}: {e}")
    except Exception as e:
        logger.warning(f"notify_dm: unexpected error: {e}")


async def _get_chat_display_name(bot, chat_id: int) -> str:
    """Возвращает отформатированное имя чата с ссылкой (если есть)."""
    chat_name = str(chat_id)
    invite_link = None
    try:
        async with get_session() as session:
            res = await session.execute(
                select(Group).where(Group.tg_chat_id == chat_id).limit(1)
            )
            group = res.scalars().first()
            if group:
                chat_name = group.tg_group_name or str(chat_id)
                invite_link = group.invite_link
            else:
                ch = await safe_call(bot.get_chat, chat_id)
                chat_name = ch.title or (f"@{ch.username}" if getattr(ch, "username", None) else str(chat_id))
    except Exception:
        pass
    return format_group_link(chat_name, invite_link, is_private=True)


async def _notify_assignee_task_changed_dm(state: RouterState) -> None:
    """Уведомляет исполнителя об изменении задачи (DM)."""
    try:
        msg = state.get("message")
        bot = getattr(msg, "bot", None)
        if bot is None:
            return

        task_id = state.get("updated_task_id") or state.get("created_task_id")
        if not task_id:
            return

        async with get_session() as session:
            res = await session.execute(
                select(Task).where(Task.task_id == int(task_id)).limit(1)
            )
            task: Optional[Task] = res.scalars().first()
            if task is None:
                return

        action = (task.task or "").strip() or "задача"
        chat_id = task.chat_id
        assignees_list = getattr(task, "assignees", None)
        legacy_assignee_raw = (task.to_ or "").strip() or None

        dm_user_ids: List[int] = []
        if assignees_list and isinstance(assignees_list, list):
            for a in assignees_list:
                if isinstance(a, dict) and a.get("user_id") is not None:
                    try:
                        dm_user_ids.append(int(a["user_id"]))
                    except (ValueError, TypeError):
                        pass
        if not dm_user_ids and legacy_assignee_raw:
            uid = await _resolve_assignee_to_user_id(legacy_assignee_raw, chat_id)
            if uid:
                dm_user_ids.append(uid)

        if not dm_user_ids:
            return

        chat_display = await _get_chat_display_name(bot, chat_id)

        for uid in dm_user_ids:
            try:
                text = (get_text("llm_router.task_changed_assignee_dm") or "📝 Задача обновлена:\n{action}\nЧат: {chat_name}").format(
                    action=escape_html(action),
                    chat_name=chat_display,
                )
                await safe_call(bot.send_message, chat_id=uid, text=text, parse_mode="HTML")
                logger.info("task_changed_dm: sent to uid=%s for task_id=%s", uid, task_id)
            except Exception as e:
                logger.warning("task_changed_dm: failed for uid=%s: %s", uid, e)
    except Exception as e:
        logger.warning("task_changed_dm: unexpected error: %s", e)


async def _notify_workload_reassignment_dm(
    bot,
    task_id: int,
    action: str,
    chat_id: int,
    old_assignee_user_id: Optional[int],
    old_assignee_raw: Optional[str],
    new_assignee_user_id: Optional[int],
) -> None:
    """Уведомления при смене исполнителя через workload defender."""
    try:
        chat_display = await _get_chat_display_name(bot, chat_id)

        old_uid: Optional[int] = None
        if old_assignee_user_id is not None:
            try:
                old_uid = int(old_assignee_user_id)
            except (ValueError, TypeError):
                logger.warning(
                    "workload_relieved_dm: invalid old_assignee_user_id=%r for task_id=%s",
                    old_assignee_user_id,
                    task_id,
                )

        if old_uid is None and old_assignee_raw:
            logger.info(
                "workload_relieved_dm: old uid missing, resolving by raw assignee=%r task_id=%s",
                old_assignee_raw,
                task_id,
            )
            try:
                resolved_uid = await _resolve_assignee_to_user_id(old_assignee_raw, chat_id)
                if resolved_uid is not None:
                    old_uid = int(resolved_uid)
                    logger.info(
                        "workload_relieved_dm: resolved old assignee uid=%s from raw=%r task_id=%s",
                        old_uid,
                        old_assignee_raw,
                        task_id,
                    )
                else:
                    logger.warning(
                        "workload_relieved_dm: failed to resolve old assignee from raw=%r task_id=%s",
                        old_assignee_raw,
                        task_id,
                    )
            except Exception as e:
                logger.warning(
                    "workload_relieved_dm: resolve old assignee error raw=%r task_id=%s: %s",
                    old_assignee_raw,
                    task_id,
                    e,
                )

        if old_uid:
            try:
                text = (get_text("llm_router.workload_relieved_dm") or "💚 Задача «{action}» больше не на тебе.").format(
                    action=escape_html(action),
                )
                await safe_call(bot.send_message, chat_id=old_uid, text=text, parse_mode="HTML")
                logger.info("workload_relieved_dm: sent to uid=%s task_id=%s", old_uid, task_id)
            except Exception as e:
                logger.warning("workload_relieved_dm: failed for uid=%s task_id=%s: %s", old_uid, task_id, e)
        else:
            logger.info("workload_relieved_dm: skipped, no old assignee recipient task_id=%s", task_id)

        if new_assignee_user_id:
            try:
                text = (get_text("llm_router.workload_new_assignee_dm") or "🔔 Тебе назначена задача:\n{action}\nЧат: {chat_name}").format(
                    action=escape_html(action),
                    chat_name=chat_display,
                )
                await safe_call(bot.send_message, chat_id=new_assignee_user_id, text=text, parse_mode="HTML")
                logger.info("workload_new_assignee_dm: sent to uid=%s", new_assignee_user_id)
            except Exception as e:
                logger.warning("workload_new_assignee_dm: failed for uid=%s: %s", new_assignee_user_id, e)
    except Exception as e:
        logger.warning("workload_reassignment_dm: unexpected error: %s", e)



async def _style_intro_and_format(template_key: str, chat_id: int, state: Optional[RouterState] = None, **kwargs) -> str:
    """Стилизует вводную часть шаблона и форматирует с остальными данными.
    
    Args:
        template_key: Ключ шаблона из локализации
        chat_id: ID чата для стилизации
        state: Состояние графа (опционально, для логирования)
        **kwargs: Параметры для форматирования шаблона
        
    Returns:
        Отформатированное сообщение с стилизованной вводной частью
    """
    import time
    
    try:
        # Получаем полный шаблон
        template = get_text(template_key)
        
        # Разделяем на intro (первая строка) и остальное
        lines = template.split('\n', 1)
        intro = lines[0] if lines else ""
        rest = lines[1] if len(lines) > 1 else ""
        
        # Стилизуем только intro
        start_ms = int(time.monotonic() * 1000)
        style_result = await llm_style_creator_with_metrics(intro, chat_id)
        styled_intro = style_result.content or intro
        duration_ms = int(time.monotonic() * 1000) - start_ms
        
        if state:
            await log_llm_timing(
                state=state,
                request_type="style_intro",
                duration_ms=duration_ms,
                success=styled_intro != intro,
                openai_processing_ms=style_result.openai_processing_ms,
                x_request_id=style_result.x_request_id,
                model=style_result.model,
                prompt_tokens=style_result.prompt_tokens,
                completion_tokens=style_result.completion_tokens,
            )
        
        # Добавляем жирное форматирование
        styled_intro = f"<b>{styled_intro}</b>"
        
        # Собираем обратно и форматируем
        styled_template = styled_intro + ('\n' + rest if rest else '')
        return styled_template.format(**kwargs)
    except Exception as e:
        logger.warning(f"_style_intro_and_format error for {template_key}: {e}")
        # Фолбэк на обычное форматирование без стилизации
        try:
            template = get_text(template_key)
            return template.format(**kwargs)
        except Exception:
            return ""


# ==================== ФУНКЦИИ ДЛЯ РАБОТЫ С МНОЖЕСТВЕННЫМИ АДРЕСАТАМИ ====================

def parse_llm_assignees(normalized: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """Парсит assignees из normalized ответа LLM.
    
    Поддерживает:
    - Старый формат: assignee + assignee_user_id (один адресат)
    - Новый формат: assignees (список адресатов)
    
    Args:
        normalized: Словарь с нормализованными данными от LLM
        
    Returns:
        Список словарей вида [{username, user_id, nickname}, ...] или None
    """
    # Проверяем новый формат (приоритет)
    if "assignees" in normalized:
        assignees = normalized["assignees"]
        if isinstance(assignees, list) and len(assignees) > 0:
            # Валидируем структуру
            result = []
            for item in assignees:
                if isinstance(item, dict):
                    result.append({
                        "username": item.get("username"),
                        "user_id": item.get("user_id"),
                        "nickname": item.get("nickname"),
                    })
            return result if result else None
    
    # Fallback на старый формат (assignee + assignee_user_id)
    assignee = normalized.get("assignee")
    assignee_user_id = normalized.get("assignee_user_id")
    
    if assignee or assignee_user_id:
        # Определяем тип assignee
        username = None
        nickname = None
        user_id = assignee_user_id
        
        if assignee:
            assignee_str = str(assignee).strip()
            if assignee_str.startswith("@"):
                username = assignee_str
            else:
                # Пытаемся определить: число или никнейм
                try:
                    user_id = int(assignee_str)
                except ValueError:
                    nickname = assignee_str
        
        return [{
            "username": username,
            "user_id": user_id,
            "nickname": nickname,
        }]
    
    return None


def format_assignees_display(
    assignees: Optional[List[Dict[str, Any]]], 
    separator: str = ", "
) -> str:
    """Форматирует список адресатов для HTML-вывода.
    
    Для каждого адресата использует _format_assignee_display для форматирования.
    
    Args:
        assignees: Список словарей [{username, user_id, nickname}, ...]
        separator: Разделитель между адресатами (по умолчанию ", ")
        
    Returns:
        Форматированная строка для HTML (экранированная)
    """
    if not assignees:
        return ""
    
    formatted_parts = []
    for assignee in assignees:
        if not isinstance(assignee, dict):
            continue
        
        username = assignee.get("username")
        user_id = assignee.get("user_id")
        nickname = assignee.get("nickname")
        
        # Определяем displayable значение
        if username:
            display_str = username
        elif nickname:
            display_str = nickname
        elif user_id:
            display_str = str(user_id)
        else:
            continue  # Пропускаем пустые записи
        
        # Форматируем через существующую функцию
        formatted = _format_assignee_display(display_str, user_id)
        if formatted:
            formatted_parts.append(formatted)
    
    return separator.join(formatted_parts)


def is_user_assignee(
    assignees: Optional[List[Dict[str, Any]]], 
    user_id: int, 
    username: Optional[str],
    legacy_to: Optional[str] = None,
    legacy_to_user_id: Optional[int] = None,
) -> bool:
    """Проверяет, является ли пользователь одним из адресатов.
    
    Args:
        assignees: Список адресатов [{username, user_id, nickname}, ...]
        user_id: Telegram user_id проверяемого пользователя
        username: Telegram username проверяемого пользователя (без @)
        legacy_to: Legacy-поле to_ для обратной совместимости
        legacy_to_user_id: Legacy-поле to_user_id для обратной совместимости
        
    Returns:
        True если пользователь является адресатом, иначе False
    """
    # Проверяем новый формат
    if assignees and isinstance(assignees, list):
        for assignee in assignees:
            if not isinstance(assignee, dict):
                continue
            
            # Проверка по user_id
            assignee_uid = assignee.get("user_id")
            if assignee_uid is not None:
                try:
                    if int(assignee_uid) == int(user_id):
                        return True
                except (ValueError, TypeError):
                    pass
            
            # Проверка по username
            assignee_username = assignee.get("username")
            if assignee_username and username:
                # Нормализуем для сравнения
                au_clean = assignee_username.strip().lower()
                if au_clean.startswith("@"):
                    au_clean = au_clean[1:]
                u_clean = username.strip().lower()
                if u_clean.startswith("@"):
                    u_clean = u_clean[1:]
                
                if au_clean == u_clean:
                    return True
    
    # Fallback на legacy-поля
    if legacy_to_user_id is not None:
        try:
            if int(legacy_to_user_id) == int(user_id):
                return True
        except (ValueError, TypeError):
            pass
    
    if legacy_to and username:
        legacy_clean = legacy_to.strip().lower()
        if legacy_clean.startswith("@"):
            legacy_clean = legacy_clean[1:]
        u_clean = username.strip().lower()
        if u_clean.startswith("@"):
            u_clean = u_clean[1:]
        
        if legacy_clean == u_clean:
            return True
    
    return False


def extract_primary_assignee(assignees: Optional[List[Dict[str, Any]]]) -> Tuple[Optional[str], Optional[int]]:
    """Извлекает первого адресата для обратной совместимости с to_/to_user_id.
    
    Args:
        assignees: Список адресатов [{username, user_id, nickname}, ...]
        
    Returns:
        Кортеж (to_, to_user_id) для первого адресата
    """
    if not assignees or not isinstance(assignees, list) or len(assignees) == 0:
        return None, None
    
    first = assignees[0]
    if not isinstance(first, dict):
        return None, None
    
    username = first.get("username")
    user_id = first.get("user_id")
    nickname = first.get("nickname")
    
    # to_: приоритет username → nickname → user_id
    to_ = None
    if username:
        to_ = username
    elif nickname:
        to_ = nickname
    elif user_id:
        to_ = str(user_id)
    
    # to_user_id: берём как есть
    to_user_id = user_id
    
    return to_, to_user_id


async def _resolve_single_assignee_to_user_id(
    assignee: Dict[str, Any], 
    chat_id: int
) -> Optional[int]:
    """Разрешить один объект assignee в tg_user_id.
    
    Args:
        assignee: Словарь {username, user_id, nickname}
        chat_id: ID чата для поиска
        
    Returns:
        tg_user_id или None
    """
    if not isinstance(assignee, dict):
        return None
    
    # Если user_id уже есть - возвращаем его
    user_id = assignee.get("user_id")
    if user_id is not None:
        try:
            return int(user_id)
        except (ValueError, TypeError):
            pass
    
    # Иначе резолвим через username или nickname
    username = assignee.get("username")
    nickname = assignee.get("nickname")
    
    if username:
        # Используем существующую функцию
        return await _resolve_assignee_to_user_id(username, chat_id)
    elif nickname:
        return await _resolve_assignee_to_user_id(nickname, chat_id)
    
    return None

