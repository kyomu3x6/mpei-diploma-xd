"""Message handlers module."""

from __future__ import annotations

import uuid
from aiogram import Router, F
from aiogram.types import Message, ReplyKeyboardRemove, FSInputFile, ReactionTypeEmoji
from aiogram.filters import Command
from aiogram.types import ChatMemberUpdated, ChatMemberAdministrator, ChatMemberOwner
from aiogram.enums import ChatType, ChatMemberStatus
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from datetime import datetime, timedelta
from langgraph.graph import StateGraph

from bot.utils.logger import logger
from bot.services.runtime import registry
from bot.services.runtime.registry import (
    ClarifyCandidate,
)
from bot.keyboards.inline import get_clarify_prev_keyboard
from bot.keyboards.inline import get_tasks_keyboard
from bot.keyboards.inline import get_my_tasks_keyboard
from bot.keyboards.inline import get_others_tasks_keyboard
from bot.keyboards.inline import get_chat_select_keyboard
# from bot.keyboards.reply import get_main_keyboard
from bot.services.tasks.task_queries import (
    fetch_user_tasks_strict,
    fetch_manager_tasks_strict,
    get_task_list_header,
    get_user_groups_with_names,
)
from bot.services.analytics.metrics import upsert_user_group
# from bot.services.llm_router import route_group_message
from database.engine import get_session
from database.models import Group, User_new, User_reg
from bot.services.messaging.group_history import (
    append_group_message,
    get_last_user_messages,
    get_last_messages_excluding_user,
)
from bot.services.messaging.messages_store import record_message_metadata, answer_and_record
from bot.services.llm.validator import llm_style_creator
from bot.handlers.voice import process_group_voice
from bot.services.llm.media_extractor import extract_from_photo, extract_from_document
from bot.services.infra.locale_loader import get_text
from bot.utils.helpers import format_group_link

import re
import asyncio
from sqlalchemy import update
from bot.utils.retry import safe_call

router = Router(name="messages")


async def _touch_user_dm_activity(user_id: int) -> None:
    """Обновить время активности пользователя в ЛС (только UPDATE существующих строк)."""
    try:
        now_ts = datetime.now().astimezone()
        async with get_session() as session:
            await session.execute(
                update(User_new)
                .where(User_new.tg_user_id == int(user_id))
                .values(time_last_dm_activity=now_ts)
            )
            await session.execute(
                update(User_reg)
                .where(User_reg.tg_user_id == int(user_id))
                .values(time_last_dm_activity=now_ts)
            )
    except Exception as e:
        logger.warning(f"_touch_user_dm_activity failed for user_id={user_id}: {e}")

async def extract_and_upsert_text_mentions(message: Message) -> None:
    """Извлечь text_mention entities и создать/обновить записи в User_group.
    
    Когда пользователя без @username упоминают через клик на имя,
    Telegram создаёт text_mention entity с user.id. Мы сохраняем эти данные
    в User_group, чтобы LLM мог получить их через chat_user_pairs.
    
    Args:
        message: Сообщение Telegram, которое может содержать text_mention entities
    """
    try:
        # Для медиа-сообщений entities находятся в caption_entities, а не entities
        entities = getattr(message, "entities", None) or getattr(message, "caption_entities", None) or []
        if not entities:
            return
        
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        if chat_id is None:
            return
        
        # Для медиа-сообщений текст находится в caption
        text = message.text or message.caption or ""
        
        for entity in entities:
            try:
                # Ищем только text_mention entities
                if getattr(entity, "type", None) != "text_mention":
                    continue
                
                # Извлекаем user_id из entity.user
                user_obj = getattr(entity, "user", None)
                if user_obj is None:
                    continue
                
                tg_user_id = getattr(user_obj, "id", None)
                if tg_user_id is None:
                    continue
                
                # Извлекаем текст упоминания (nickname)
                offset = getattr(entity, "offset", 0)
                length = getattr(entity, "length", 0)
                
                # Telegram использует UTF-16 для подсчёта offset/length
                text_utf16 = text.encode('utf-16-le')
                mention_text_bytes = text_utf16[offset*2:(offset+length)*2]
                mention_text = mention_text_bytes.decode('utf-16-le').strip()
                
                if not mention_text:
                    # Фолбэк: пробуем first_name + last_name
                    first_name = getattr(user_obj, "first_name", None) or ""
                    last_name = getattr(user_obj, "last_name", None) or ""
                    mention_text = f"{first_name} {last_name}".strip()
                
                if not mention_text:
                    continue
                
                # Извлекаем username (если есть)
                username = getattr(user_obj, "username", None)
                
                # Создаём/обновляем запись в User_group
                async with get_session() as session:
                    await upsert_user_group(
                        session,
                        tg_user_id=int(tg_user_id),
                        username=username,
                        nickname=mention_text,
                        chat_id=int(chat_id),
                        update_last_activity=False,  # Не обновляем активность, т.к. пользователь не писал
                    )
                
                logger.info(
                    f"extract_text_mentions: upserted user_id={tg_user_id}, "
                    f"nickname='{mention_text}', username={username}, chat_id={chat_id}"
                )
            
            except Exception as e:
                logger.warning(f"extract_text_mentions: failed to process entity: {e}")
                continue
    
    except Exception as e:
        logger.warning(f"extract_and_upsert_text_mentions error: {e}")


def enrich_text_with_user_mentions(message: Message) -> str:
    """Обогатить текст сообщения информацией о user_id из text_mention entities.
    
    Заменяет упоминания пользователей без username на формат с ссылкой:
    "Сергей" → "Сергей (tg://user?id=123456)"
    
    Это позволяет LLM однозначно связать имя в тексте с конкретным user_id,
    даже если у пользователя нет @username.
    
    Args:
        message: Telegram сообщение с entities
        
    Returns:
        Обогащенный текст для передачи в LLM
    """
    try:
        # Для медиа-сообщений entities находятся в caption_entities, а не entities
        entities = getattr(message, "entities", None) or getattr(message, "caption_entities", None) or []
        if not entities:
            # Нет entities - возвращаем исходный текст
            return message.text or message.caption or ""
        
        # Для медиа-сообщений текст находится в caption
        text = message.text or message.caption or ""
        if not text:
            return ""
        
        # Собираем все text_mention entities с их позициями и user_id
        mentions = []
        for entity in entities:
            try:
                # Ищем только text_mention entities
                if getattr(entity, "type", None) != "text_mention":
                    continue
                
                # Извлекаем user_id из entity.user
                user_obj = getattr(entity, "user", None)
                if user_obj is None:
                    continue
                
                tg_user_id = getattr(user_obj, "id", None)
                if tg_user_id is None:
                    continue
                
                # Извлекаем позицию упоминания
                offset = getattr(entity, "offset", 0)
                length = getattr(entity, "length", 0)
                
                mentions.append({
                    "offset": offset,
                    "length": length,
                    "user_id": tg_user_id,
                })
            except Exception as e:
                logger.warning(f"enrich_text_with_user_mentions: failed to process entity: {e}")
                continue
        
        if not mentions:
            # Нет text_mention - возвращаем исходный текст
            return text
        
        # Сортируем упоминания по offset в обратном порядке
        # Это позволяет заменять текст с конца, не сбивая offset'ы
        mentions.sort(key=lambda m: m["offset"], reverse=True)
        
        # Telegram использует UTF-16 для подсчёта offset/length
        text_utf16 = text.encode('utf-16-le')
        result_text = text
        
        for mention in mentions:
            offset = mention["offset"]
            length = mention["length"]
            user_id = mention["user_id"]
            
            try:
                # Извлекаем текст упоминания (имя пользователя)
                mention_text_bytes = text_utf16[offset*2:(offset+length)*2]
                mention_text = mention_text_bytes.decode('utf-16-le').strip()
                
                if not mention_text:
                    continue
                
                # Формируем обогащенный текст: "Имя (tg://user?id=123456)"
                enriched_mention = f"{mention_text} (tg://user?id={user_id})"
                
                # Заменяем в тексте (используем UTF-16 для точного позиционирования)
                # Преобразуем в UTF-16, заменяем, возвращаем в UTF-8
                before_bytes = text_utf16[:offset*2]
                after_bytes = text_utf16[(offset+length)*2:]
                enriched_bytes = enriched_mention.encode('utf-16-le')
                
                text_utf16 = before_bytes + enriched_bytes + after_bytes
                result_text = text_utf16.decode('utf-16-le')
            except Exception as e:
                logger.warning(f"enrich_text_with_user_mentions: failed to enrich mention at offset {offset}: {e}")
                continue
        
        return result_text
    
    except Exception as e:
        logger.warning(f"enrich_text_with_user_mentions error: {e}")
        # В случае ошибки возвращаем исходный текст
        return message.text or message.caption or ""


# async def _start_task_context_collection(message: Message, *, prefix: str = "") -> None:
#     """Собирает контекст и запускает окно сбора сообщений для последующей постановки задачи."""
#     try:
#         chat_id = int(message.chat.id) if message.chat else None
#         user_id = int(message.from_user.id) if message.from_user and getattr(message.from_user, "id", None) else None
#         username = (
#             f"@{message.from_user.username}"
#             if message.from_user and getattr(message.from_user, "username", None)
#             else (str(user_id) if user_id is not None else None)
#         )

#         triggered_message = {
#             "text": prefix + (message.text or "").strip(),
#             "user_id": user_id,
#             "username": username,
#             "message_id": int(getattr(message, "message_id", 0) or 0),
#             "date": int(getattr(getattr(message, "date", None), "timestamp", lambda: 0)() or 0),
#         }

#         last_user_messages = []
#         last_other_messages = []
#         try:
#             if chat_id is not None and user_id is not None:
#                 last_user_messages = await get_last_user_messages(chat_id, user_id, limit=10)
#                 last_other_messages = await get_last_messages_excluding_user(chat_id, user_id, limit=2)
#         except Exception:
#             pass

#         base_payload = {
#             "type": "message",
#             "user_id": user_id,
#             "username": username,
#             "chat_id": chat_id,
#             "message_id": int(getattr(message, "message_id", 0) or 0),
#             "text": prefix + (message.text or "").strip(),
#             "date": int(getattr(getattr(message, "date", None), "timestamp", lambda: 0)() or 0),
#             "context": {
#                 "triggered_message": triggered_message,
#                 "last_user_messages": last_user_messages,
#                 "last_other_messages": last_other_messages,
#                 "window_messages": [],
#             },
#         }

#         if chat_id is not None:
#             try:
#                 await start_or_extend_context_collector(chat_id, base_payload, timeout_sec=10)
#                 logger.info(
#                     "context collector started | chat=%s user=%s msg=%s",
#                     getattr(message.chat, "id", None),
#                     getattr(message.from_user, "id", None),
#                     getattr(message, "message_id", None),
#                 )
#             except Exception:
#                 logger.warning("failed to start_or_extend_context_collector for chat %s", chat_id)
#     except Exception as e:
#         logger.warning(f"_start_task_context_collection error: {e}")

@router.message(Command("tasks"))
async def handle_tasks(message: Message):
    chat_id = message.chat.id
    # if message.from_user.id == chat_id: # Пока в лс нельзя смотреть задачи
    #     return
    # Зафиксируем активность пользователя в групповой таблице
    try:
        if message.from_user and message.chat and message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
            async with get_session() as session:
                await upsert_user_group(
                    session,
                    tg_user_id=int(message.from_user.id),
                    username=(message.from_user.username or "").strip() or None,
                    nickname=(message.from_user.full_name or "").strip() or None,
                    chat_id=int(message.chat.id),
                )
    except Exception:
        pass
    
    # Сохраняем команду в историю (только если это действительно команда)
    if message.text and message.text.startswith("/"):
        try:
            await record_message_metadata(message)
        except Exception:
            pass
    
    if not message.from_user:
        return
    
    username = (message.from_user.username or "").strip()
    user_id = message.from_user.id
    is_private_chat = (chat_id == user_id)

    if is_private_chat:
        await _touch_user_dm_activity(int(user_id))

    # Fallback: если username пустой или не начинается с "@", используем user_id
    # Проверяем валидность username
    username_valid = username and (username.startswith("@") or username)
    
    if not username_valid and not user_id:
        # Редкий случай: нет ни username, ни user_id
        await safe_call(
            message.answer,
            get_text("tasks.no_username_error"),
        )
        return
    
    # В личном чате показываем выбор чата
    if is_private_chat:
        chats = await get_user_groups_with_names(user_id)
        
        # Первый элемент всегда "Себе 📌", реальные чаты начинаются с индекса 1
        real_chats_count = len(chats) - 1
        
        # Если 0 или 1 реальный чат - показываем задачи сразу без выбора
        if real_chats_count <= 1:
            if real_chats_count == 0:
                # Нет групп - показываем только задачи себе
                effective_chat_id = user_id
            else:
                # Есть 1 группа - используем её chat_id
                effective_chat_id = chats[1][0]
            
            tasks = await fetch_user_tasks_strict(
                chat_id=effective_chat_id,
                user_id=user_id,
                assignee_username=username,
                task_filter="current",
                sort_dir="desc",
                assignee_user_id=user_id,
            )
            
            from bot.handlers.callbacks.helpers import _enrich_tasks_with_group
            header = get_text("tasks.list_assignee_header_private")
            filters_legend = get_text("tasks.list_filters_legend")
            
            await answer_and_record(
                message,
                f"{header}\n\n{filters_legend}",
                reply_markup=get_tasks_keyboard(
                    _enrich_tasks_with_group(tasks),
                    owner_user_id=user_id,
                    page=1,
                    filter="current",
                    selected_chat_id=None,  # None означает отсутствие выбора
                    is_private_chat=True,
                ),
                parse_mode="HTML",
            )
            return
        
        # Есть 2+ реальных чата - показываем выбор
        header = get_text("tasks.chat_select_header")
        
        await answer_and_record(
            message,
            header,
            reply_markup=get_chat_select_keyboard(
                chats=chats,
                list_type="tasks",
                owner_user_id=user_id,
                page=1,
            ),
        )
        return

    tasks = await fetch_user_tasks_strict(
        chat_id=chat_id,
        user_id=user_id,
        assignee_username=username,
        task_filter="current",
        sort_dir="desc",
        assignee_user_id=user_id,  # Передаём user_id для fallback
    )

    # Получаем header с учётом типа чата (личный/групповой)
    header = await get_task_list_header(user_id, chat_id, "assignee")
    filters_legend = get_text("tasks.list_filters_legend")

    await answer_and_record(
        message,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_tasks_keyboard(
            tasks,
            owner_user_id=user_id,
            page=1,
            filter="current",
        ),
        parse_mode="HTML",
    )


async def handle_others_tasks(
    message: Message, 
    username: str = "",
    nickname: str = "",
    assignee_user_id: int | None = None
):
    """Показать задачи, назначенные на переданного пользователя.
    
    Args:
        message: Telegram сообщение
        username: username с @ или без (опционально)
        nickname: никнейм пользователя (опционально, для отображения)
        assignee_user_id: telegram user_id (опционально, для поиска без username)
    """
    chat_id = message.chat.id
    # Зафиксируем активность пользователя в групповой таблице (аналогично handle_tasks)
    try:
        if message.from_user and message.chat and message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
            async with get_session() as session:
                await upsert_user_group(
                    session,
                    tg_user_id=int(message.from_user.id),
                    username=(message.from_user.username or "").strip() or None,
                    nickname=(message.from_user.full_name or "").strip() or None,
                    chat_id=int(message.chat.id),
                )
    except Exception:
        pass

    requester_user_id = message.from_user.id if message.from_user else None

    # Нормализуем и валидируем переданные параметры
    # username приходит БЕЗ "@" из resolve_username, дополнительно убираем на всякий случай
    username = (username or "").strip().lstrip("@")
    nickname = (nickname or "").strip()

    # Проверяем что есть хотя бы один идентификатор (приоритет: username > user_id)
    if not username and not assignee_user_id:
        logger.warning("handle_others_tasks: no username and no user_id")
        return

    logger.info(
        f"handle_others_tasks - chat_id:{chat_id}, requester:{requester_user_id}, "
        f"assignee_username:{username}, assignee_user_id:{assignee_user_id}, nickname:{nickname}"
    )
    
    tasks = await fetch_user_tasks_strict(
        chat_id=chat_id,
        user_id=int(requester_user_id) if requester_user_id is not None else chat_id,
        assignee_username=username,
        task_filter="current",
        sort_dir="desc",
        assignee_user_id=assignee_user_id,
    )

    initiator_id = int(requester_user_id) if requester_user_id is not None else int(message.chat.id)
    
    # Формируем отображаемое имя пользователя
    # Если есть username - показываем его, иначе делаем ссылку через user_id
    if username:
        display_name = f"@{username}"
    elif assignee_user_id and nickname:
        # Ссылка на пользователя через tg://user?id=...
        display_name = f'<a href="tg://user?id={assignee_user_id}">{nickname}</a>'
    elif assignee_user_id:
        display_name = f'<a href="tg://user?id={assignee_user_id}">User {assignee_user_id}</a>'
    else:
        display_name = "пользователь"
    
    header = get_text("tasks.list_other_user_header").format(username=display_name)
    filters_legend = get_text("tasks.list_filters_legend")

    await answer_and_record(
        message,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_others_tasks_keyboard(
            tasks=tasks,
            initiator_user_id=initiator_id,
            assignee_username=username,
            assignee_user_id=assignee_user_id,
            page=1,
            filter="current",
        ),
        parse_mode="HTML",
    )

@router.message(Command("mytasks"))
async def handle_mytasks(message: Message):
    # if message.from_user.id == chat_id: # Пока в лс нельзя смотреть задачи
    #     return
    # Зафиксируем активность пользователя в групповой таблице
    try:
        if message.from_user and message.chat and message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
            async with get_session() as session:
                await upsert_user_group(
                    session,
                    tg_user_id=int(message.from_user.id),
                    username=(message.from_user.username or "").strip() or None,
                    nickname=(message.from_user.full_name or "").strip() or None,
                    chat_id=int(message.chat.id),
                )
    except Exception:
        pass

    # Сохраняем команду в историю (только если это действительно команда)
    if message.text and message.text.startswith("/"):
        try:
            await record_message_metadata(message)
        except Exception:
            pass

    user_id = message.from_user.id
    chat_id = message.chat.id
    is_private_chat = (chat_id == user_id)
    
    # В личном чате показываем выбор чата
    if is_private_chat:
        chats = await get_user_groups_with_names(user_id)
        
        # Первый элемент всегда "Себе 📌", реальные чаты начинаются с индекса 1
        real_chats_count = len(chats) - 1
        
        # Если 0 или 1 реальный чат - показываем задачи сразу без выбора
        if real_chats_count <= 1:
            if real_chats_count == 0:
                # Нет групп - показываем только задачи себе
                effective_chat_id = user_id
            else:
                # Есть 1 группа - используем её chat_id
                effective_chat_id = chats[1][0]
            
            tasks = await fetch_manager_tasks_strict(
                chat_id=effective_chat_id,
                user_id=user_id,
                task_filter="current",
                sort_dir="desc",
            )
            
            from bot.handlers.callbacks.helpers import _enrich_tasks_with_group
            header = get_text("tasks.list_manager_header_private")
            filters_legend = get_text("tasks.list_filters_legend")
            
            await answer_and_record(
                message,
                f"{header}\n\n{filters_legend}",
                reply_markup=get_my_tasks_keyboard(
                    _enrich_tasks_with_group(tasks),
                    owner_user_id=user_id,
                    page=1,
                    filter="current",
                    selected_chat_id=None,  # None означает отсутствие выбора
                    is_private_chat=True,
                ),
                parse_mode="HTML",
            )
            return
        
        # Есть 2+ реальных чата - показываем выбор
        header = get_text("tasks.chat_select_header")
        
        await answer_and_record(
            message,
            header,
            reply_markup=get_chat_select_keyboard(
                chats=chats,
                list_type="mytasks",
                owner_user_id=user_id,
                page=1,
            ),
        )
        return
    
    tasks = await fetch_manager_tasks_strict(
        chat_id=chat_id,
        user_id=user_id,
        task_filter="current",
        sort_dir="desc",
    )

    # Получаем header с учётом типа чата (личный/групповой)
    header = await get_task_list_header(user_id, chat_id, "manager")
    filters_legend = get_text("tasks.list_filters_legend")

    await answer_and_record(
        message,
        f"{header}\n\n{filters_legend}",
        reply_markup=get_my_tasks_keyboard(
            tasks,
            owner_user_id=user_id,
            page=1,
            filter="current",
        ),
        parse_mode="HTML",
    )


@router.message(F.text == "❓ Help")
async def handle_help(message: Message):
    """Handle help button."""
    chat = message.chat
    # Зафиксируем активность пользователя в групповой таблице
    try:
        if message.from_user and message.chat and message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
            async with get_session() as session:
                await upsert_user_group(
                    session,
                    tg_user_id=int(message.from_user.id),
                    username=(message.from_user.username or "").strip() or None,
                    nickname=(message.from_user.full_name or "").strip() or None,
                    chat_id=int(message.chat.id),
                )
    except Exception:
        pass
    # t = registry.HELLO_WAIT_TASKS.get(chat.id)
    # if t and not t.done():
    #     t.cancel()
    try:
        me = await safe_call(message.bot.get_me)
        bot_username = me.username if me and me.username else "TaskanaMVPBot"
    except Exception:
        bot_username = "TaskanaMVPBot"
    deep_link = f"https://t.me/{bot_username}?start={chat.id}"
    help_text = get_text("commands.help.group_help_text").format(deep_link=deep_link)
    await answer_and_record(message, help_text, parse_mode="Markdown")


# @router.message(F.text.startswith("@Taskana"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
# async def handle_text(message: Message):
#     """Handle any text message."""
#     # t = registry.HELLO_WAIT_TASKS.get(message.chat.id)
#     # if t and not t.done():
#     #     t.cancel()
#     # Зафиксируем активность пользователя в групповой таблице
#     try:
#         if message.from_user and message.chat:
#             async with get_session() as session:
#                 await upsert_user_group(
#                     session,
#                     tg_user_id=int(message.from_user.id),
#                     username=(message.from_user.username or "").strip() or None,
#                     chat_id=int(message.chat.id),
#                 )
#     except Exception:
#         pass
#     text = message.text
#     logger.info(f"🎯 DEBUG: TAGGED MESSAGE RECEIVED! User {message.from_user.id} sent: {text}")
#     logger.info(f"💬 DEBUG: Chat type: {message.chat.type}, Chat ID: {message.chat.id}")

#     reply_username = None
#     if message.reply_to_message:
#             user = message.reply_to_message.from_user
#             if user and user.username:
#                 reply_username = f"@{user.username}"
#     prefix = f"{reply_username} " if reply_username else ""
    
#     key = (message.chat.id, message.from_user.id)
#     if key in registry.PENDING:
#         registry.CLARIFY_CANDIDATES[key] = registry.ClarifyCandidate(
#             text=prefix + message.text, message_id=message.message_id
#         )
#         await message.answer(
#             "Это уточнение для прошлой задачи?",
#             reply_markup=get_clarify_prev_keyboard(target_user_id=message.from_user.id),
#         )
#         return

#     # if getattr(registry, "REQUEST_QUEUE", None):
#     #     payload = {
#     #         "type": "message",
#     #         "user_id": message.from_user.id if message.from_user else None,
#     #         "username": (
#     #             f"@{message.from_user.username}"
#     #             if message.from_user and message.from_user.username
#     #             else str(message.from_user.id)
#     #         ),
#     #         "chat_id": message.chat.id if message.chat else None,
#     #         "message_id": message.message_id,
#     #         "text": message.text,
#     #         "date": int(message.date.timestamp()) if message.date else None,
#     #     }
#     #     logger.info(f"messages.py 217 line {message.text}")
#     #     try:
#     #         await registry.REQUEST_QUEUE.put(payload)
#     #         await message.answer("Таска добавлена в очередь")
#     #     except Exception as e:
#     #         await message.answer(
#     #             "Проблема с очередью, смотри логи (messages.py 101 line)"
#     #         )
#     #         logger.error(f"Failed to enqueue message: {e}")
#     # else:
#     #     logger.warning("REQUEST_QUEUE is not initialized; skipping enqueue")


@router.my_chat_member()
async def handle_bot_added(event: ChatMemberUpdated):
    """Send greeting when the bot is added to a group/supergroup."""
    try:
        chat = event.chat
        if not chat or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return

        old = event.old_chat_member
        new = event.new_chat_member

        became_member = (
            (old.status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED, ChatMemberStatus.RESTRICTED))
            and (new.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR))
        ) or (
            # some cases: from restricted to administrator/member
            (old.status not in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR))
            and (new.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR))
        )

        # Проверка: бот получил права админа после добавления (member → administrator)
        became_admin = (
            old.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED)
            and new.status == ChatMemberStatus.ADMINISTRATOR
        )

        # Проверка: бота удалили из группы (member/administrator → left/kicked)
        was_removed = (
            old.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR)
            and new.status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED)
        )

        if not became_member and not became_admin and not was_removed:
            return

        tg_chat_id = int(chat.id)
        
        # ===== Обработка удаления бота из группы =====
        if was_removed:
            logger.info(
                f"Bot removed from group {tg_chat_id} | "
                f"status change: {old.status} → {new.status}"
            )
            
            try:
                async with get_session() as session:
                    # Получаем информацию о группе для UTM метки
                    from sqlalchemy import select
                    res = await session.execute(select(Group).where(Group.tg_chat_id == tg_chat_id))
                    existing_group = res.scalar_one_or_none()
                    
                    if existing_group:
                        # Определяем кто удалил (если доступно)
                        pass
                    else:
                        logger.warning(f"Bot removed from unknown group {tg_chat_id}")
            except Exception as e:
                logger.warning(f"Failed to handle bot removal for chat {tg_chat_id}: {e}")

            return  # Выходим после обработки удаления
        
        # ===== Проверка: первое добавление или повторное изменение статуса =====
        is_first_time = False
        group_created = False
        saved_group_name = None
        saved_invite_link = None
        saved_first_user_id = None
        saved_members_count = 0
        existing_group_invite_link = None
        existing_group_name = None
        
        try:
            async with get_session() as session:
                from sqlalchemy import select
                res = await session.execute(select(Group).where(Group.tg_chat_id == tg_chat_id))
                existing_group = res.scalar_one_or_none()
                
                if existing_group:
                    # Группа уже существует → обновляем members_count, но (по новому флоу)
                    # всё равно можем отправить DM инициатору с вопросом про описание чата.
                    logger.info(
                        f"Group {tg_chat_id} already exists | "
                        f"status change: {old.status} → {new.status}"
                    )
                    try:
                        members_count = int(await safe_call(event.bot.get_chat_member_count, chat.id))
                        if members_count and members_count != (existing_group.members_count or 0):
                            existing_group.members_count = members_count
                            logger.info(f"Updated members_count for group {tg_chat_id}: {members_count}")
                    except Exception as e:
                        logger.warning(f"Failed to update members_count for group {tg_chat_id}: {e}")
                    
                    # ВАЖНО: Telegram часто шлёт два события подряд при добавлении бота:
                    # 1) LEFT -> MEMBER (became_member)
                    # 2) MEMBER -> ADMINISTRATOR (became_admin)
                    # Нам нужно спрашивать описание чата только на реальном добавлении,
                    # а не на апгрейде прав до админа — иначе DM задваивается.
                    if became_admin and not became_member:
                        logger.info(
                            f"Skipping initiator description DM for group {tg_chat_id}: admin rights change only"
                        )
                        return
                    
                    # ONBOARDING V2: Логика админских прав больше не требуется
                    # (код удален в рамках миграции на Onboarding V2)

                    # Подготовим данные для DM (группа есть в БД)
                    existing_group_name = existing_group.tg_group_name
                    existing_group_invite_link = existing_group.invite_link
                    saved_members_count = int(existing_group.members_count or 0)

                    # Определяем инициатора (кто совершил действие)
                    first_user_id = None
                    try:
                        if getattr(event, "from_user", None) and getattr(event.from_user, "id", None):
                            first_user_id = int(event.from_user.id)
                    except Exception:
                        first_user_id = None

                    saved_first_user_id = first_user_id
                    saved_group_name = existing_group_name
                    saved_invite_link = existing_group_invite_link
                    group_created = True
                    is_first_time = False
                else:
                    # Новая группа → создаём запись
                    is_first_time = True
                    logger.info(f"New group {tg_chat_id} detected, will send greeting")
                    
                    group_name = chat.full_name
                    first_user_id = None
                    try:
                        if getattr(event, "from_user", None) and getattr(event.from_user, "id", None):
                            first_user_id = int(event.from_user.id)
                    except Exception:
                        first_user_id = None

                    members_count = 0
                    try:
                        members_count = int(await safe_call(event.bot.get_chat_member_count, chat.id))
                    except Exception as e:
                        logger.warning(f"get_chat_member_count failed for chat {chat.id}: {e}")

                    # Создаём invite-ссылку с запросом подтверждения админом
                    # Если нет прав админа, safe_call вернет None - это нормально
                    invite_link = None
                    try:
                        invite = await safe_call(
                            event.bot.create_chat_invite_link,
                            chat_id=tg_chat_id,
                            creates_join_request=True
                        )
                        if invite:
                            invite_link = invite.invite_link
                            logger.info(f"Created invite link for group {tg_chat_id}: {invite_link}")
                        else:
                            logger.info(f"Could not create invite link for group {tg_chat_id} (likely no admin rights), continuing without it")
                    except Exception as e:
                        logger.warning(f"Failed to create invite link for group {tg_chat_id}: {e}")

                    session.add(
                        Group(
                            tg_chat_id=tg_chat_id,
                            tg_group_name=group_name,
                            invite_link=invite_link,
                            first_user=first_user_id,
                            members_count=members_count,
                        )
                    )
                    logger.info(f"Created group record for {tg_chat_id} (members: {members_count}, invite_link: {bool(invite_link)})")
                    
                    # Фиксируем пользователя, который добавил бота, в users_group
                    if first_user_id:
                        try:
                            first_user_username = None
                            first_user_nickname = None
                            if getattr(event, "from_user", None):
                                first_user_username = (getattr(event.from_user, "username", None) or "").strip() or None
                                first_user_nickname = (getattr(event.from_user, "full_name", None) or "").strip() or None
                            
                            await upsert_user_group(
                                session,
                                tg_user_id=first_user_id,
                                username=first_user_username,
                                nickname=first_user_nickname,
                                chat_id=tg_chat_id,
                                update_last_activity=False,  # Пользователь только добавил бота, активности ещё не было
                            )
                            logger.info(
                                f"Recorded first_user in users_group: user_id={first_user_id}, "
                                f"username={first_user_username}, nickname={first_user_nickname}, chat_id={tg_chat_id}"
                            )
                        except Exception as e:
                            logger.warning(f"Failed to record first_user in users_group for chat {tg_chat_id}: {e}")
                    
                    # Сохраняем данные для использования после коммита
                    saved_group_name = group_name
                    saved_invite_link = invite_link
                    saved_first_user_id = first_user_id
                    saved_members_count = members_count
                    group_created = True
                    
        except Exception as e:
            logger.error(f"DB check/create failed for group {tg_chat_id}: {e}, will NOT send greeting (group not created)")
            # Если создание группы в БД упало - НЕ отправляем приветствие
            is_first_time = False
            group_created = False

        if not group_created:
            return

    except Exception as e:
        logger.warning(f"handle_bot_added error: {e}")


@router.message(F.new_chat_members, F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def handle_new_chat_members(message: Message):
    """Обработка добавления новых участников в группу.
    
    Создаёт/обновляет записи в users_group для всех новых участников,
    добавленных в группу.
    """
    try:
        # Проверяем наличие новых участников
        new_members = getattr(message, "new_chat_members", None)
        if not new_members:
            return
        
        chat_id = message.chat.id if message.chat else None
        if chat_id is None:
            return
        
        # Обрабатываем каждого нового участника
        for user in new_members:
            try:
                # Пропускаем ботов
                if getattr(user, "is_bot", False):
                    logger.info(f"Skipping bot user_id={getattr(user, 'id', None)} in chat {chat_id}")
                    continue
                
                # Извлекаем метаданные пользователя
                tg_user_id = getattr(user, "id", None)
                if tg_user_id is None:
                    logger.warning(f"New chat member without user_id in chat {chat_id}")
                    continue
                
                username = (getattr(user, "username", None) or "").strip() or None
                nickname = (getattr(user, "full_name", None) or "").strip() or None
                
                # Создаём/обновляем запись в users_group
                async with get_session() as session:
                    await upsert_user_group(
                        session,
                        tg_user_id=int(tg_user_id),
                        username=username,
                        nickname=nickname,
                        chat_id=int(chat_id),
                        update_last_activity=False,  # Пользователь только добавлен, активности ещё не было
                    )
                
                logger.info(
                    f"New member added to users_group: user_id={tg_user_id}, "
                    f"username={username}, nickname={nickname}, chat_id={chat_id}"
                )
            
            except Exception as e:
                logger.warning(
                    f"Failed to process new chat member user_id={getattr(user, 'id', None)} "
                    f"in chat {chat_id}: {e}"
                )
                continue
    
    except Exception as e:
        logger.warning(f"handle_new_chat_members error: {e}")


@router.message(F.text.startswith("/registry"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def handle_group_start_command(message: Message):
    """Регистрация"""
    chat = message.chat
    if not chat:
        return

    # Зафиксируем активность пользователя в групповой таблице
    try:
        if message.from_user and message.chat:
            async with get_session() as session:
                await upsert_user_group(
                    session,
                    tg_user_id=int(message.from_user.id),
                    username=(message.from_user.username or "").strip() or None,
                    nickname=(message.from_user.full_name or "").strip() or None,
                    chat_id=int(message.chat.id),
                )
    except Exception:
        pass

    # соберём deep-link, чтобы запустить бота в личке
    try:
        me = await safe_call(message.bot.get_me)
        bot_username = me.username if me and me.username else "TaskanaMVPBot"
    except Exception:
        bot_username = "TaskanaMVPBot"
    deep_link = f"https://t.me/{bot_username}?start={chat.id}"

    greeting_text = get_text("onboarding.group_registry_start").format(deep_link=deep_link)
    await safe_call(message.answer, greeting_text, parse_mode="Markdown")


# Универсальный роутер для групповых сообщений (текст и голос)
@router.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def handle_group_messages(message: Message):
    """Универсальный обработчик для всех сообщений в группе.

    Шаг 1: каркас с префильтрами, без вызова LLM. Не конфликтует с существующими хэндлерами.
    """
    try:
        transcribed = None
        # Ветка: голосовые сообщения — транскрибируем и обрабатываем как текст
        if getattr(message, "voice", None):
            transcribed = await process_group_voice(message) or ""
        # Ветка: фото без подписи — извлекаем текст через vision
        elif getattr(message, "photo", None) and not (message.caption or "").strip():
            transcribed = await extract_from_photo(message) or ""
        # Ветка: документ (PDF/DOCX/TXT) — извлекаем текст локально
        elif getattr(message, "document", None):
            transcribed = await extract_from_document(message) or ""

        logger.info(f"transcribed:{transcribed}")

        # Префильтры безопасности
        # Фоллбек на caption для медиа-сообщений (фото, документы, видео и т.д.)
        text = (message.text or message.caption or "").strip()
        
        # if len(text) < 5:
        #     return
        # Команды оставляем существующим обработчикам
        if text.startswith("/"):
            return
        # Явные упоминания бота в начале обрабатывает текущий handle_text
        # if text.startswith("@Taskana"):
        #     return
        
        # reply_username = None # Кому реплайнули

        # Если сообщение — реплай
        # if message.reply_to_message:
        #     user = message.reply_to_message.from_user
        #     if user and user.username:
        #         reply_username = f"@{user.username}"

        
        # if reply_username:
        #     text = f"{reply_username}. {text}"
        if transcribed:
            text = transcribed
        
        # Debug-логирование для медиа-сообщений
        if message.caption and not message.text:
            logger.debug(
                f"Processing media message with caption | "
                f"chat_id={message.chat.id} | user_id={message.from_user.id if message.from_user else None} | "
                f"caption_length={len(message.caption)}"
            )
        
        logger.info(f"text:{text}")

        if not text:
            return

        chat_id = message.chat.id if message.chat else None
        user_id = message.from_user.id if message.from_user else None
        
        # Проверяем, есть ли ожидание ручного ввода для этого пользователя
        from bot.services.llm.router import has_pending_text_input, resolve_text_input

        if chat_id and user_id and has_pending_text_input(chat_id, user_id):
            # Перехватываем сообщение для ручного ввода задачи
            resolved = await resolve_text_input(chat_id, user_id, text)
            if resolved:
                logger.info(f"Text input resolved for chat={chat_id}, user={user_id}")
                return  # Сообщение обработано, не передаем в LLM-роутер

        # Извлекаем text_mention entities и создаём записи в User_group (для пользователей без username)
        try:
            await extract_and_upsert_text_mentions(message)
        except Exception as e:
            logger.warning(f"handle_group_messages: extract_text_mentions failed: {e}")

        # Сохранение истории
        try:
            if message.chat and message.text:
                await append_group_message(
                    int(message.chat.id),
                    text,
                    getattr(message, "date", None),
                    int(message.from_user.id) if message.from_user and getattr(message.from_user, "id", None) else None,
                    (message.from_user.username or "").strip() if message.from_user and getattr(message.from_user, "username", None) else None,
                )
        except Exception:
            pass
        # Запись метаданных сообщения
        try:
            await record_message_metadata(message, text=text)
        except Exception:
            pass
        # Зафиксируем активность пользователя в групповой таблице (идемпотентно)
        try:
            if message.from_user and message.chat:
                async with get_session() as session:
                    await upsert_user_group(
                        session,
                        tg_user_id=int(message.from_user.id),
                        username=(message.from_user.username or "").strip() or None,
                        nickname=(message.from_user.full_name or "").strip() or None,
                        chat_id=int(message.chat.id),
                        update_last_activity=False,
                    )
        except Exception:
            pass
        
        # Проверяем, было ли это первое сообщение в группе (first_message event)
        try:
            if message.chat and message.from_user:
                chat_id = int(message.chat.id)
                user_id = int(message.from_user.id)
                async with get_session() as session:
                    # Получаем группу
                    from sqlalchemy import select
                    group_result = await session.execute(
                        select(Group).where(Group.tg_chat_id == chat_id)
                    )
                    group = group_result.scalar()
                    
                    # Если time_first_usage ещё NULL — это первое сообщение
                    if group and group.time_first_usage is None:
                        group.time_first_usage = datetime.now().astimezone()
        except Exception:
            pass
    
        # Вызов графа маршрутизации LLM
        try:
            from bot.services.llm.router import build_llm_router_graph
            graph = build_llm_router_graph()
            
            # # Получаем Mermaid-код (текстовое описание блок-схемы)
            # graph_data = graph.get_graph()
            # mermaid_code = graph_data.draw_mermaid()
            # print(mermaid_code)

            # Обогащаем текст ссылками на пользователей из text_mention entities
            enriched_text = enrich_text_with_user_mentions(message)

            await graph.ainvoke({
                "message": message,
                "text": enriched_text,
                # "bot": 
                "from_voice": bool(transcribed),
                "voice_duration": (getattr(message.voice, "duration", None) if getattr(message, "voice", None) else None),
                "llm_session_id": str(uuid.uuid4()),
            })
        except Exception as e:
            logger.warning(f"llm_router graph invocation error: {e}")
        return
        
    except Exception as e:
        logger.warning(f"handle_group_messages error: {e}")
        return


@router.message(F.chat.type == ChatType.PRIVATE)
async def handle_direct_messages(message: Message):
    try:
        transcribed = None
        user_id = int(message.from_user.id) if message.from_user else None
        if user_id is not None:
            await _touch_user_dm_activity(user_id)
        if getattr(message, "voice", None):
            try:
                transcribed = await process_group_voice(message)
            except Exception:
                transcribed = None
        elif getattr(message, "photo", None) and not (message.caption or "").strip():
            try:
                transcribed = await extract_from_photo(message)
            except Exception:
                transcribed = None
        elif getattr(message, "document", None):
            try:
                transcribed = await extract_from_document(message)
            except Exception:
                transcribed = None

        # Фоллбек на caption для медиа-сообщений (фото, документы, видео и т.д.)
        text = message.text or message.caption or ""

        if transcribed:    
            text = transcribed
        
        # Debug-логирование для медиа-сообщений
        if message.caption and not message.text:
            logger.debug(
                f"Processing media message with caption in DM | "
                f"user_id={message.from_user.id if message.from_user else None} | "
                f"caption_length={len(message.caption)}"
            )
        
        if text and text.startswith("/"):
            return

        # Проверяем, есть ли ожидание ручного ввода для этого пользователя
        from bot.services.llm.router import has_pending_text_input, resolve_text_input

        chat_id = message.chat.id if message.chat else None
        user_id = message.from_user.id if message.from_user else None

        if text and chat_id and user_id and has_pending_text_input(chat_id, user_id):
            # Перехватываем сообщение для ручного ввода задачи
            resolved = await resolve_text_input(chat_id, user_id, text)
            if resolved:
                logger.info(f"Text input resolved for DM chat={chat_id}, user={user_id}")
                return  # Сообщение обработано, не передаем в LLM-роутер

        if not text:
            return

        # TODO: Для приватных чатов text_mention entities пока не обрабатываются,
        # так как chat_id группы неизвестен до выбора пользователем.
        # Можно добавить обработку позже в _node_route_task_to_group.

        # Ветка: текстовые сообщения — прежняя логика
        # Сохранение истории сообщений группы (до префильтров)
        try:
            if message.chat and message.text:
                await append_group_message(
                    int(message.chat.id),
                    text,
                    getattr(message, "date", None),
                    int(message.from_user.id) if message.from_user and getattr(message.from_user, "id", None) else None,
                    (message.from_user.username or "").strip() if message.from_user and getattr(message.from_user, "username", None) else None,
                )
        except Exception:
            pass
        # Запись метаданных сообщения
        try:
            await record_message_metadata(message, text=text)
        except Exception:
            pass

        try:
            from bot.services.llm.router import build_llm_router_graph
            graph = build_llm_router_graph()

            # Обогащаем текст ссылками на пользователей из text_mention entities
            enriched_text = enrich_text_with_user_mentions(message)

            await graph.ainvoke({
                "message": message,
                "text": enriched_text,
                "from_voice": bool(transcribed),
                "voice_duration": (getattr(message.voice, "duration", None) if getattr(message, "voice", None) else None),
                "llm_session_id": str(uuid.uuid4()),
            })
        except Exception as e:
            logger.warning(f"llm_router graph invocation error: {e}")

        return
    except Exception as e:
        logger.warning(f"handle_direct_messages error: {e}")
        return
