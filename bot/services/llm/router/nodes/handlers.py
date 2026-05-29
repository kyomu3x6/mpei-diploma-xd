"""Узлы графа для обработчиков команд."""

from datetime import datetime

from sqlalchemy import select, update

from bot.utils.logger import logger
from bot.services.llm.validator import resolve_username
from database.engine import get_session
from database.models import Group, User_group

from ..state import RouterState
from ..helpers import _extract_message_identities


async def _node_handle_list_tasks(state: RouterState) -> RouterState:
    logger.info("→ node: handle_list_tasks | msg_id=%s", getattr(state.get("message"), "message_id", None))
    message = state.get("message")
    # Отложенный импорт для избежания циклических зависимостей
    from bot.handlers.messages import handle_tasks
    await handle_tasks(message)
    # Отметим первое использование группы (если не инициатор и ещё не отмечено)
    try:
        chat_id, user_id, _ = _extract_message_identities(state)
        if chat_id is not None and user_id is not None and chat_id != user_id:
            async with get_session() as session:
                row = await session.execute(select(Group).where(Group.tg_chat_id == chat_id))
                grp = row.scalars().first()
                if grp is not None and getattr(grp, "first_user", None) and grp.first_user != user_id and getattr(grp, "time_first_usage", None) is None:
                    await session.execute(
                        update(Group).where(Group.tg_chat_id == chat_id).values(time_first_usage=datetime.now().astimezone())
                    )
    except Exception:
        pass
    return state


async def _node_handle_list_others_tasks(state: RouterState) -> RouterState:
    logger.info("→ node: handle_list_others_tasks | msg_id=%s", getattr(state.get("message"), "message_id", None))
    message = state.get("message")
    # Отложенный импорт для избежания циклических зависимостей
    from bot.handlers.messages import handle_others_tasks
    # Извлекаем необходимые данные
    # Фоллбек на caption для медиа-сообщений (фото, документы, видео и т.д.)
    text = (state.get("text") or getattr(message, "text", "") or getattr(message, "caption", "") or "").strip()
    try:
        chat_id = int(getattr(getattr(message, "chat", None), "id", None)) if message and getattr(message, "chat", None) else None
    except Exception:
        chat_id = None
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
    # Резолвим username/nickname/user_id и пробрасываем в хэндлер
    try:
        resolved = await resolve_username(text, chat_id, chat_user_pairs)
    except Exception as e:
        logger.warning(f"_node_handle_list_others_tasks resolve_username error: {e}")
        resolved = None
    
    # Извлекаем данные из результата резолва
    username = ""
    nickname = ""
    user_id = None
    if resolved:
        username = resolved.get("username", "")
        nickname = resolved.get("nickname", "")
        user_id = resolved.get("user_id", None)
    
    logger.info(f"resolved - username:{username}, nickname:{nickname}, user_id:{user_id}")
    await handle_others_tasks(
        message, 
        username=username,
        nickname=nickname,
        assignee_user_id=user_id
    )
    return state


async def _node_handle_list_mytasks(state: RouterState) -> RouterState:
    logger.info("→ node: handle_list_mytasks | msg_id=%s", getattr(state.get("message"), "message_id", None))
    message = state.get("message")
    # Отложенный импорт для избежания циклических зависимостей
    from bot.handlers.messages import handle_mytasks
    await handle_mytasks(message)
    # Отметим первое использование группы (если не инициатор и ещё не отмечено)
    try:
        chat_id, user_id, _ = _extract_message_identities(state)
        if chat_id is not None and user_id is not None and chat_id != user_id:
            async with get_session() as session:
                row = await session.execute(select(Group).where(Group.tg_chat_id == chat_id))
                grp = row.scalars().first()
                if grp is not None and getattr(grp, "first_user", None) and grp.first_user != user_id and getattr(grp, "time_first_usage", None) is None:
                    await session.execute(
                        update(Group).where(Group.tg_chat_id == chat_id).values(time_first_usage=datetime.now().astimezone())
                    )
    except Exception:
        pass
    return state


async def _node_handle_help(state: RouterState) -> RouterState:
    logger.info("→ node: handle_help | msg_id=%s", getattr(state.get("message"), "message_id", None))
    message = state.get("message")
    # Отложенный импорт для избежания циклических зависимостей
    from bot.handlers.commands import cmd_help, cmd_help_author
    chat_id, user_id, _ = _extract_message_identities(state)
    if chat_id != user_id:
        await cmd_help(message)
        # Отметим первое использование группы (если не инициатор и ещё не отмечено)
        try:
            if chat_id is not None and user_id is not None:
                async with get_session() as session:
                    row = await session.execute(select(Group).where(Group.tg_chat_id == chat_id))
                    grp = row.scalars().first()
                    if grp is not None and getattr(grp, "first_user", None) and grp.first_user != user_id and getattr(grp, "time_first_usage", None) is None:
                        await session.execute(
                            update(Group).where(Group.tg_chat_id == chat_id).values(time_first_usage=datetime.now().astimezone())
                        )
        except Exception:
            pass
    else:
        await cmd_help_author(message)
    return state


async def _node_handle_helper(state: RouterState) -> RouterState:
    """Обработчик help-запросов через LLM-агента.
    
    Использует helper_context и LLM для персонализированных ответов на вопросы пользователей.
    При ошибках LLM — fallback на статический cmd_help.
    """
    logger.info("→ node: handle_helper | msg_id=%s", getattr(state.get("message"), "message_id", None))
    
    message = state.get("message")
    helper_ctx = state.get("helper_context") or {}
    text = state.get("text") or ""
    context = state.get("context") or {}
    reply_to_id = getattr(message, "message_id", None)
    
    # Извлекаем chat_id, user_id
    chat_id, user_id, _ = _extract_message_identities(state)
    
    # (helper) Не логируем промежуточные debug-данные: оставляем только один финальный лог payload перед LLM.
    
    # Импортируем для отправки ответа и fallback
    from bot.services.messaging.messages_store import answer_and_record
    from bot.handlers.commands import send_help_group, send_help_private
    
    # Вызываем LLM helper
    try:
        from bot.services.llm.validator import generate_helper_response
        
        result = await generate_helper_response(
            user_question=text,
            helper_context=helper_ctx,
            chat_id=chat_id or 0,
            chat_history=context.get("chat_history"),
        )
        
        # Если получили ответ от LLM — отправляем его
        if result.response:
            await answer_and_record(message, result.response, parse_mode="HTML", reply_to_message_id=reply_to_id)
        else:
            # LLM не дал ответа — fallback на статический help
            raise RuntimeError("empty helper response")
            
    except Exception as e:
        # При любой ошибке — fallback на статический help
        logger.warning(f"❌ Helper LLM failed: {e}, using fallback cmd_help")
        
        if chat_id != user_id:
            await send_help_group(message, reply_to_message_id=reply_to_id)
        else:
            await send_help_private(message, reply_to_message_id=reply_to_id)
    
    # Отметим первое использование группы (если не инициатор и ещё не отмечено)
    try:
        if chat_id is not None and user_id is not None and chat_id != user_id:
            async with get_session() as session:
                row = await session.execute(select(Group).where(Group.tg_chat_id == chat_id))
                grp = row.scalars().first()
                if grp is not None and getattr(grp, "first_user", None) and grp.first_user != user_id and getattr(grp, "time_first_usage", None) is None:
                    await session.execute(
                        update(Group).where(Group.tg_chat_id == chat_id).values(time_first_usage=datetime.now().astimezone())
                    )
    except Exception:
        pass
    
    return state

