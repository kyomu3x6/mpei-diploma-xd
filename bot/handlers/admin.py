"""Admin command handlers module."""

from __future__ import annotations

import asyncio
from typing import List, Dict, Optional
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InputMediaPhoto, InputMediaVideo, InputMediaDocument, MessageEntity
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.text_decorations import markdown_decoration as md

from config import config
from bot.filters.admin import AdminFilter
from bot.keyboards.inline import get_admin_keyboard, get_broadcast_confirm_keyboard
from bot.keyboards.callback_data import ActionCallback
from bot.utils.logger import logger
from bot.services.infra.locale_loader import get_text

from sqlalchemy import select, update
from database.engine import get_session
from database.models import (
    Group,
    ScheduledBroadcast,
    User_new,
    User_reg,
)

from bot.utils.retry import safe_call

router = Router(name="admin")
router.message.filter(AdminFilter())
router.callback_query.filter(AdminFilter())


def parse_schedule_time(text: str) -> datetime:
    """Парсит время в формате ГГГГ-ММ-ДД ЧЧ:ММ (московское время).
    
    Raises:
        ValueError: если формат неверный
    """
    moscow_tz = ZoneInfo("Europe/Moscow")
    try:
        dt_naive = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M")
    except ValueError:
        raise ValueError("Неверный формат. Используйте: ГГГГ-ММ-ДД ЧЧ:ММ")
    # Присваиваем московскую таймзону
    return dt_naive.replace(tzinfo=moscow_tz)


# Временное хранилище для медиа-групп
@dataclass
class MediaInfo:
    """Информация о медиа-файле в группе."""
    message_id: int
    media_type: str  # 'photo', 'video', 'document'
    file_id: str
    caption: str | None = None
    caption_entities: list | None = None


@dataclass
class MediaGroupBuffer:
    """Буфер для накопления сообщений из медиа-группы."""
    media_items: List[MediaInfo] = field(default_factory=list)
    from_chat_id: int = 0
    timer_task: asyncio.Task | None = None


# Словарь для хранения медиа-групп: {user_id: {media_group_id: MediaGroupBuffer}}
_media_groups: Dict[int, Dict[str, MediaGroupBuffer]] = {}


class BroadcastStates(StatesGroup):
    """Broadcast states."""
    waiting_for_message = State()
    confirm_broadcast = State()
    waiting_for_schedule_time = State()


@router.message(Command("admin"))
async def cmd_admin(message: Message):
    """Handle /admin command."""
    await message.answer(
        get_text("admin.panel_header"),
        reply_markup=get_admin_keyboard(),
    )


@router.message(Command("stats_admin"))
async def cmd_stats_admin(message: Message):
    """Handle /stats_admin command."""
    # TODO: Get actual stats from database
    stats_text = get_text("admin.stats_header")
    await message.answer(stats_text, parse_mode="HTML")


@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message, state: FSMContext):
    """Handle /broadcast command."""
    await message.answer(
        get_text("admin.broadcast_intro"),
    )
    await state.set_state(BroadcastStates.waiting_for_message)


@router.message(BroadcastStates.waiting_for_message)
async def process_broadcast_message(message: Message, state: FSMContext):
    """Process broadcast message."""
    user_id = message.from_user.id
    media_group_id = message.media_group_id
    
    # Если это медиа-группа (альбом)
    if media_group_id:
        logger.info(f"Received media group message: user={user_id}, group={media_group_id}, msg_id={message.message_id}")
        
        # Извлекаем информацию о медиа
        media_info = None
        if message.photo:
            media_info = MediaInfo(
                message_id=message.message_id,
                media_type='photo',
                file_id=message.photo[-1].file_id,  # Берем наибольшее фото
                caption=message.caption,
                caption_entities=message.caption_entities
            )
        elif message.video:
            media_info = MediaInfo(
                message_id=message.message_id,
                media_type='video',
                file_id=message.video.file_id,
                caption=message.caption,
                caption_entities=message.caption_entities
            )
        elif message.document:
            media_info = MediaInfo(
                message_id=message.message_id,
                media_type='document',
                file_id=message.document.file_id,
                caption=message.caption,
                caption_entities=message.caption_entities
            )
        
        if not media_info:
            logger.warning(f"Unknown media type in media group: {message}")
            return
        
        # Инициализируем структуру для пользователя
        if user_id not in _media_groups:
            _media_groups[user_id] = {}
        
        # Инициализируем буфер для этой медиа-группы
        if media_group_id not in _media_groups[user_id]:
            _media_groups[user_id][media_group_id] = MediaGroupBuffer(
                media_items=[],
                from_chat_id=message.chat.id,
            )
        
        buffer = _media_groups[user_id][media_group_id]
        buffer.media_items.append(media_info)
        
        logger.info(f"Media group buffer now has {len(buffer.media_items)} items: types={[m.media_type for m in buffer.media_items]}")
        
        # Отменяем предыдущий таймер, если был
        if buffer.timer_task and not buffer.timer_task.done():
            buffer.timer_task.cancel()
        
        # Создаем новый таймер для завершения сбора медиа-группы
        async def _finalize_media_group():
            await asyncio.sleep(0.8)  # Ждем 800мс для надежности
            
            # Получаем финальный список медиа из буфера
            final_media_items = list(buffer.media_items)
            final_from_chat_id = buffer.from_chat_id
            
            logger.info(f"Finalizing media group {media_group_id}: {len(final_media_items)} items")
            
            # Показываем предпросмотр
            preview_prefix = get_text("admin.broadcast_preview_prefix")
            await message.answer(preview_prefix)
            
            # Копируем все сообщения из медиа-группы как предпросмотр
            for media in final_media_items:
                await message.bot.copy_message(
                    chat_id=message.chat.id,
                    from_chat_id=final_from_chat_id,
                    message_id=media.message_id
                )
            
            # Сохраняем информацию о медиа-группе в state
            media_group_data = []
            for m in final_media_items:
                item_data = {
                    'type': m.media_type,
                    'file_id': m.file_id,
                    'caption': m.caption,
                    'caption_entities': None
                }
                
                # Сохраняем entities явно через dict(), а не model_dump()
                if m.caption_entities:
                    try:
                        item_data['caption_entities'] = [e.dict() for e in m.caption_entities]
                    except AttributeError:
                        # Fallback на model_dump() если dict() не существует
                        item_data['caption_entities'] = [e.model_dump() for e in m.caption_entities]
                
                media_group_data.append(item_data)
            
            await state.update_data(
                media_group=media_group_data,
                from_chat_id=final_from_chat_id
            )
            
            # Спрашиваем подтверждение
            confirm_question = get_text("admin.broadcast_confirm_question")
            await message.answer(confirm_question, reply_markup=get_broadcast_confirm_keyboard())
            await state.set_state(BroadcastStates.confirm_broadcast)
            
            # Очищаем буфер
            if user_id in _media_groups and media_group_id in _media_groups[user_id]:
                del _media_groups[user_id][media_group_id]
                logger.info(f"Cleaned up media group buffer for {media_group_id}")
        
        buffer.timer_task = asyncio.create_task(_finalize_media_group())
        return
    
    # Обычное сообщение (не альбом) - копируем как есть
    await state.update_data(
        message_id=message.message_id,
        from_chat_id=message.chat.id,
        media_group=None  # Не медиа-группа
    )

    # Показываем предпросмотр
    preview_prefix = get_text("admin.broadcast_preview_prefix")
    await message.answer(preview_prefix)
    
    # Копируем сообщение админу как предпросмотр
    await message.bot.copy_message(
        chat_id=message.chat.id,
        from_chat_id=message.chat.id,
        message_id=message.message_id
    )
    
    # Спрашиваем подтверждение
    confirm_question = get_text("admin.broadcast_confirm_question")
    await message.answer(confirm_question, reply_markup=get_broadcast_confirm_keyboard())
    await state.set_state(BroadcastStates.confirm_broadcast)


@router.callback_query(F.data == "broadcast_send_now", BroadcastStates.confirm_broadcast)
async def broadcast_send_now(callback: CallbackQuery, state: FSMContext):
    """Немедленная отправка бродкаста."""
    data = await state.get_data()
    media_group = data.get("media_group")  # Может быть None или список медиа
    message_id = data.get("message_id")  # Для одиночных сообщений
    from_chat_id = data.get("from_chat_id")

    if not from_chat_id or (not media_group and not message_id):
        await callback.answer("❌ Ошибка: сообщение не найдено", show_alert=True)
        await state.clear()
        return

    # Запускаем фоновую задачу рассылки
    await callback.message.edit_text(get_text("admin.broadcast_started"))

    bot = callback.message.bot
    admin_chat_id = callback.message.chat.id if callback.message else callback.from_user.id

    async def _runner() -> None:
        try:
            await run_broadcast_job(bot, admin_chat_id, from_chat_id, media_group, message_id)
        except Exception as e:
            logger.error(f"broadcast job failed: {e}")
            try:
                await bot.send_message(admin_chat_id, f"❌ Ошибка рассылки: {e}")
            except Exception:
                pass

    asyncio.create_task(_runner())

    logger.info(f"Admin {callback.from_user.id} started immediate broadcast")
    await state.clear()
    await callback.answer()


@router.callback_query(F.data == "broadcast_schedule", BroadcastStates.confirm_broadcast)
async def broadcast_schedule_prompt(callback: CallbackQuery, state: FSMContext):
    """Запрос времени для отложенной отправки."""
    await callback.message.edit_text(get_text("admin.broadcast_schedule_time_prompt"))
    await state.set_state(BroadcastStates.waiting_for_schedule_time)
    await callback.answer()


@router.message(BroadcastStates.waiting_for_schedule_time)
async def process_broadcast_schedule_time(message: Message, state: FSMContext):
    """Обработка введённого времени и сохранение в БД."""
    # Парсинг времени
    try:
        scheduled_at = parse_schedule_time(message.text)
    except ValueError as e:
        await message.answer(
            get_text("admin.broadcast_schedule_time_invalid").format(error=str(e))
        )
        return
    
    # Проверка, что время в будущем
    now = datetime.now().astimezone()
    if scheduled_at <= now:
        await message.answer(get_text("admin.broadcast_schedule_time_past"))
        return
    
    # Получаем данные из state
    data = await state.get_data()
    media_group = data.get("media_group")
    message_id = data.get("message_id")
    from_chat_id = data.get("from_chat_id")
    
    # Сохраняем в БД
    async with get_session() as session:
        broadcast = ScheduledBroadcast(
            broadcast_type="group",
            scheduled_at=scheduled_at,
            status="pending",
            created_by_user_id=message.from_user.id,
            from_chat_id=from_chat_id,
            message_id=message_id,
            media_group=media_group,
        )
        session.add(broadcast)
        await session.flush()
        broadcast_id = broadcast.id
    
    # Форматируем время для отображения
    formatted_time = scheduled_at.strftime("%d.%m.%Y в %H:%M")
    await message.answer(
        get_text("admin.broadcast_scheduled_success").format(
            time=formatted_time,
            broadcast_id=broadcast_id
        )
    )
    
    logger.info(f"Admin {message.from_user.id} scheduled broadcast #{broadcast_id} for {scheduled_at}")
    await state.clear()


# Оставляем старый обработчик для совместимости
@router.callback_query(F.data == "confirm_broadcast", BroadcastStates.confirm_broadcast)
async def confirm_broadcast(callback: CallbackQuery, state: FSMContext):
    """Confirm and send broadcast (старый обработчик для совместимости)."""
    # Перенаправляем на новый обработчик
    await broadcast_send_now(callback, state)


@router.callback_query(F.data == "cancel_broadcast", BroadcastStates.confirm_broadcast)
async def cancel_broadcast(callback: CallbackQuery, state: FSMContext):
    """Cancel broadcast."""
    await callback.message.edit_text("❌ Broadcast cancelled.")
    await state.clear()
    await callback.answer()


@router.callback_query(ActionCallback.filter(F.action.regexp(r"^admin_")))
async def handle_admin_metrics(callback: CallbackQuery, callback_data: ActionCallback):
    """Хендлер кнопок админ-панели метрик.

    Пытается выполнить SQL из database/sql/metrics/<action>.sql иначе отвечает заглушкой.
    """
    from database.engine import get_session
    from bot.services.analytics.metrics import run_metric_query, format_metric_result

    action = callback_data.action
    try:
        async with get_session() as session:
            result = await run_metric_query(session, action, params={
                "chat_id": callback.message.chat.id if callback.message else None,
                "admin_user_id": callback.from_user.id if callback.from_user else None,
            })
        if result is None:
            await callback.answer(get_text("admin.metric_in_development"), show_alert=True)
            return

        await callback.message.answer(format_metric_result(action, result))
        await callback.answer()
    except Exception as e:
        logger.error(f"admin metric handler error: {e}")
        await callback.answer(get_text("admin.metric_execution_error"), show_alert=True)

@router.message(Command("users"))
async def cmd_users(message: Message):
    """Handle /users command - show user list."""
    # TODO: Implement pagination and get from database
    users_text = get_text("admin.users_list_stub")
    await message.answer(users_text, parse_mode="HTML")


@router.message(Command("user_info"))
async def cmd_user_info(message: Message):
    """Handle /user_info command."""
    args = message.text.split()

    if len(args) < 2:
        await message.answer(get_text("admin.user_info_request_id"))
        return

    try:
        user_id = int(args[1])
        # TODO: Get user info from database
        details = get_text("admin.user_info_details").format(user_id=user_id)
        await message.answer(details, parse_mode="HTML")
    except ValueError:
        await message.answer(get_text("admin.user_id_invalid"))



async def run_broadcast_job(bot, admin_chat_id: int, from_chat_id: int, media_group: List[dict] | None, message_id: int | None) -> None:
    """Единоразовая рассылка по всем группам.

    - Если media_group - отправляет альбом через send_media_group (одно сообщение с несколькими медиа).
    - Если message_id - копирует одиночное сообщение через copy_message.
    - По завершении отправляет админу сводку.
    """
    # Список чатов для рассылки
    async with get_session() as session:
        res = await session.execute(select(Group.tg_chat_id))
        chat_ids: List[int] = [row[0] for row in res.all()]

    total_chats = len(chat_ids)
    counters = {
        "success_main": 0,
        "fail_main": 0,
    }

    sem = asyncio.Semaphore(20)

    async def _send_with_retry(chat_id: int) -> bool:
        """Отправляет сообщение (альбом или одиночное) в чат."""
        try:
            if media_group:
                # Отправляем медиа-группу (альбом)
                media_objects = []
                for idx, media_info in enumerate(media_group):
                    # Только первый элемент может иметь caption
                    caption = media_info.get('caption') if idx == 0 else None
                    
                    # Преобразуем entities обратно в MarkdownV2
                    if idx == 0 and caption and media_info.get('caption_entities'):
                        try:
                            # Восстанавливаем entities из словарей
                            entities = [
                                MessageEntity(**entity_dict)
                                for entity_dict in media_info['caption_entities']
                            ]
                            # Используем unparse для преобразования в MarkdownV2
                            caption = md.unparse(caption, entities)
                        except Exception as e:
                            logger.error(f"Failed to convert entities to markdown: {e}")
                    
                    if media_info['type'] == 'photo':
                        media_objects.append(InputMediaPhoto(
                            media=media_info['file_id'],
                            caption=caption,
                            parse_mode="MarkdownV2" if idx == 0 else None
                        ))
                    elif media_info['type'] == 'video':
                        media_objects.append(InputMediaVideo(
                            media=media_info['file_id'],
                            caption=caption,
                            parse_mode="MarkdownV2" if idx == 0 else None
                        ))
                    elif media_info['type'] == 'document':
                        media_objects.append(InputMediaDocument(
                            media=media_info['file_id'],
                            caption=caption,
                            parse_mode="MarkdownV2" if idx == 0 else None
                        ))
                
                await safe_call(
                    bot.send_media_group,
                    chat_id=chat_id,
                    media=media_objects,
                    retries=3,
                    base_delay=1.0,
                    max_delay=8.0,
                )
            else:
                # Копируем одиночное сообщение
                await safe_call(
                    bot.copy_message,
                    chat_id=chat_id,
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                    retries=3,
                    base_delay=1.0,
                    max_delay=8.0,
                )
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"send failed for chat {chat_id}: {e}")
            return False

    async def _process_chat(chat_id: int) -> None:
        async with sem:
            ok_main = await _send_with_retry(chat_id)
            if ok_main:
                counters["success_main"] += 1
            else:
                counters["fail_main"] += 1

    tasks = [asyncio.create_task(_process_chat(cid)) for cid in chat_ids]
    await asyncio.gather(*tasks, return_exceptions=True)

    # Итоговый отчёт администратору
    template = get_text("admin.broadcast_finished_report")
    report = template.format(
        total_chats=total_chats,
        success_main=counters["success_main"],
        fail_main=counters["fail_main"],
    )
    try:
        await safe_call(bot.send_message, admin_chat_id, report)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"failed to send admin report: {e}")


class DmBroadcastStates(StatesGroup):
    """DM Broadcast states."""
    waiting_for_message = State()
    confirm_broadcast = State()
    waiting_for_schedule_time = State()


@router.message(Command("dmbroadcast"))
async def cmd_dmbroadcast(message: Message, state: FSMContext):
    """Handle /dmbroadcast command."""
    await message.answer(get_text("admin.dmbroadcast_intro"), parse_mode="HTML")
    await state.set_state(DmBroadcastStates.waiting_for_message)


@router.message(DmBroadcastStates.waiting_for_message)
async def process_dm_broadcast_message(message: Message, state: FSMContext):
    """Process DM broadcast message."""
    user_id = message.from_user.id
    media_group_id = message.media_group_id
    
    # Если это медиа-группа (альбом)
    if media_group_id:
        logger.info(f"[DM] Received media group message: user={user_id}, group={media_group_id}, msg_id={message.message_id}")
        
        # Извлекаем информацию о медиа
        media_info = None
        if message.photo:
            media_info = MediaInfo(
                message_id=message.message_id,
                media_type='photo',
                file_id=message.photo[-1].file_id,
                caption=message.caption,
                caption_entities=message.caption_entities
            )
        elif message.video:
            media_info = MediaInfo(
                message_id=message.message_id,
                media_type='video',
                file_id=message.video.file_id,
                caption=message.caption,
                caption_entities=message.caption_entities
            )
        elif message.document:
            media_info = MediaInfo(
                message_id=message.message_id,
                media_type='document',
                file_id=message.document.file_id,
                caption=message.caption,
                caption_entities=message.caption_entities
            )
        
        if not media_info:
            logger.warning(f"[DM] Unknown media type in media group: {message}")
            return
        
        # Инициализируем структуру для пользователя
        if user_id not in _media_groups:
            _media_groups[user_id] = {}
        
        # Инициализируем буфер для этой медиа-группы
        if media_group_id not in _media_groups[user_id]:
            _media_groups[user_id][media_group_id] = MediaGroupBuffer(
                media_items=[],
                from_chat_id=message.chat.id,
            )
        
        buffer = _media_groups[user_id][media_group_id]
        buffer.media_items.append(media_info)
        
        logger.info(f"[DM] Media group buffer now has {len(buffer.media_items)} items: types={[m.media_type for m in buffer.media_items]}")
        
        # Отменяем предыдущий таймер, если был
        if buffer.timer_task and not buffer.timer_task.done():
            buffer.timer_task.cancel()
        
        # Создаем новый таймер для завершения сбора медиа-группы
        async def _finalize_media_group():
            await asyncio.sleep(0.8)  # Ждем 800мс для надежности
            
            # Получаем финальный список медиа из буфера
            final_media_items = list(buffer.media_items)
            final_from_chat_id = buffer.from_chat_id
            
            logger.info(f"[DM] Finalizing media group {media_group_id}: {len(final_media_items)} items")
            
            # Показываем предпросмотр
            preview_prefix = get_text("admin.broadcast_preview_prefix")
            await message.answer(preview_prefix)
            
            # Копируем все сообщения из медиа-группы как предпросмотр
            for media in final_media_items:
                await message.bot.copy_message(
                    chat_id=message.chat.id,
                    from_chat_id=final_from_chat_id,
                    message_id=media.message_id
                )
            
            # Сохраняем информацию о медиа-группе в state
            media_group_data = []
            for m in final_media_items:
                item_data = {
                    'type': m.media_type,
                    'file_id': m.file_id,
                    'caption': m.caption,
                    'caption_entities': None
                }
                
                # Сохраняем entities явно через dict(), а не model_dump()
                if m.caption_entities:
                    try:
                        item_data['caption_entities'] = [e.dict() for e in m.caption_entities]
                    except AttributeError:
                        # Fallback на model_dump() если dict() не существует
                        item_data['caption_entities'] = [e.model_dump() for e in m.caption_entities]
                
                media_group_data.append(item_data)
            
            await state.update_data(
                media_group=media_group_data,
                from_chat_id=final_from_chat_id
            )
            
            # Спрашиваем подтверждение
            confirm_question = get_text("admin.broadcast_confirm_question")
            await message.answer(confirm_question, reply_markup=get_broadcast_confirm_keyboard())
            await state.set_state(DmBroadcastStates.confirm_broadcast)
            
            # Очищаем буфер
            if user_id in _media_groups and media_group_id in _media_groups[user_id]:
                del _media_groups[user_id][media_group_id]
                logger.info(f"[DM] Cleaned up media group buffer for {media_group_id}")
        
        buffer.timer_task = asyncio.create_task(_finalize_media_group())
        return
    
    # Обычное сообщение (не альбом) - копируем как есть
    await state.update_data(
        message_id=message.message_id,
        from_chat_id=message.chat.id,
        media_group=None  # Не медиа-группа
    )

    # Показываем предпросмотр
    preview_prefix = get_text("admin.broadcast_preview_prefix")
    await message.answer(preview_prefix)
    
    # Копируем сообщение админу как предпросмотр
    await message.bot.copy_message(
        chat_id=message.chat.id,
        from_chat_id=message.chat.id,
        message_id=message.message_id
    )
    
    # Спрашиваем подтверждение
    confirm_question = get_text("admin.broadcast_confirm_question")
    await message.answer(confirm_question, reply_markup=get_broadcast_confirm_keyboard())
    await state.set_state(DmBroadcastStates.confirm_broadcast)


@router.callback_query(F.data == "broadcast_send_now", DmBroadcastStates.confirm_broadcast)
async def dm_broadcast_send_now(callback: CallbackQuery, state: FSMContext):
    """Немедленная отправка DM-бродкаста."""
    data = await state.get_data()
    media_group = data.get("media_group")  # Может быть None или список медиа
    message_id = data.get("message_id")  # Для одиночных сообщений
    from_chat_id = data.get("from_chat_id")

    if not from_chat_id or (not media_group and not message_id):
        await callback.answer("❌ Ошибка: сообщение не найдено", show_alert=True)
        await state.clear()
        return

    await callback.message.edit_text(get_text("admin.dmbroadcast_started"))

    bot = callback.message.bot
    admin_chat_id = callback.message.chat.id if callback.message else callback.from_user.id

    async def _runner() -> None:
        try:
            await run_dm_broadcast_job(bot, admin_chat_id, from_chat_id, media_group, message_id)
        except Exception as e:
            logger.error(f"dmbroadcast job failed: {e}")
            try:
                await bot.send_message(admin_chat_id, f"❌ Ошибка DM‑рассылки: {e}")
            except Exception:
                pass

    asyncio.create_task(_runner())

    logger.info(f"Admin {callback.from_user.id} started immediate dmbroadcast")
    await state.clear()
    await callback.answer()


@router.callback_query(F.data == "broadcast_schedule", DmBroadcastStates.confirm_broadcast)
async def dm_broadcast_schedule_prompt(callback: CallbackQuery, state: FSMContext):
    """Запрос времени для отложенной DM-рассылки."""
    await callback.message.edit_text(get_text("admin.broadcast_schedule_time_prompt"))
    await state.set_state(DmBroadcastStates.waiting_for_schedule_time)
    await callback.answer()


@router.message(DmBroadcastStates.waiting_for_schedule_time)
async def process_dm_broadcast_schedule_time(message: Message, state: FSMContext):
    """Обработка введённого времени для DM-рассылки и сохранение в БД."""
    # Парсинг времени
    try:
        scheduled_at = parse_schedule_time(message.text)
    except ValueError as e:
        await message.answer(
            get_text("admin.broadcast_schedule_time_invalid").format(error=str(e))
        )
        return
    
    # Проверка, что время в будущем
    now = datetime.now().astimezone()
    if scheduled_at <= now:
        await message.answer(get_text("admin.broadcast_schedule_time_past"))
        return
    
    # Получаем данные из state
    data = await state.get_data()
    media_group = data.get("media_group")
    message_id = data.get("message_id")
    from_chat_id = data.get("from_chat_id")
    
    # Сохраняем в БД
    async with get_session() as session:
        broadcast = ScheduledBroadcast(
            broadcast_type="dm",
            scheduled_at=scheduled_at,
            status="pending",
            created_by_user_id=message.from_user.id,
            from_chat_id=from_chat_id,
            message_id=message_id,
            media_group=media_group,
        )
        session.add(broadcast)
        await session.flush()
        broadcast_id = broadcast.id
    
    # Форматируем время для отображения
    formatted_time = scheduled_at.strftime("%d.%m.%Y в %H:%M")
    await message.answer(
        get_text("admin.broadcast_scheduled_success").format(
            time=formatted_time,
            broadcast_id=broadcast_id
        )
    )
    
    logger.info(f"Admin {message.from_user.id} scheduled DM broadcast #{broadcast_id} for {scheduled_at}")
    await state.clear()


# Оставляем старый обработчик для совместимости
@router.callback_query(F.data == "confirm_broadcast", DmBroadcastStates.confirm_broadcast)
async def confirm_dm_broadcast(callback: CallbackQuery, state: FSMContext):
    """Confirm and send DM broadcast (старый обработчик для совместимости)."""
    # Перенаправляем на новый обработчик
    await dm_broadcast_send_now(callback, state)


@router.callback_query(F.data == "cancel_broadcast", DmBroadcastStates.confirm_broadcast)
async def cancel_dm_broadcast(callback: CallbackQuery, state: FSMContext):
    """Cancel DM broadcast."""
    await callback.message.edit_text("❌ DM Broadcast cancelled.")
    await state.clear()
    await callback.answer()


async def run_dm_broadcast_job(bot, admin_chat_id: int, from_chat_id: int, media_group: List[dict] | None, message_id: int | None) -> None:
    """Единоразовая рассылка в ЛС всем пользователям.

    - Если media_group - отправляет альбом через send_media_group (одно сообщение с несколькими медиа).
    - Если message_id - копирует одиночное сообщение через copy_message.
    - Дедуплицирует получателей между таблицами User_reg и User_new.
    - По завершении отправляет админу сводку.
    """
    # Собираем получателей: только tg_user_id
    async with get_session() as session:
        reg_rows = await session.execute(select(User_reg.tg_user_id))
        new_rows = await session.execute(select(User_new.tg_user_id))
        reg_ids = [row[0] for row in reg_rows.all()]
        new_ids = [row[0] for row in new_rows.all()]

    recipient_ids = list({*reg_ids, *new_ids})  # дедупликация

    total_recipients = len(recipient_ids)
    counters = {"success": 0, "fail": 0}

    sem = asyncio.Semaphore(20)

    async def _send_with_retry(user_id: int) -> bool:
        """Отправляет сообщение (альбом или одиночное) в ЛС."""
        try:
            if media_group:
                # Отправляем медиа-группу (альбом)
                media_objects = []
                for idx, media_info in enumerate(media_group):
                    # Только первый элемент может иметь caption
                    caption = media_info.get('caption') if idx == 0 else None
                    
                    # Преобразуем entities обратно в MarkdownV2
                    if idx == 0 and caption and media_info.get('caption_entities'):
                        try:
                            # Восстанавливаем entities из словарей
                            entities = [
                                MessageEntity(**entity_dict)
                                for entity_dict in media_info['caption_entities']
                            ]
                            # Используем unparse для преобразования в MarkdownV2
                            caption = md.unparse(caption, entities)
                        except Exception as e:
                            logger.error(f"Failed to convert entities to markdown: {e}")
                    
                    if media_info['type'] == 'photo':
                        media_objects.append(InputMediaPhoto(
                            media=media_info['file_id'],
                            caption=caption,
                            parse_mode="MarkdownV2" if idx == 0 else None
                        ))
                    elif media_info['type'] == 'video':
                        media_objects.append(InputMediaVideo(
                            media=media_info['file_id'],
                            caption=caption,
                            parse_mode="MarkdownV2" if idx == 0 else None
                        ))
                    elif media_info['type'] == 'document':
                        media_objects.append(InputMediaDocument(
                            media=media_info['file_id'],
                            caption=caption,
                            parse_mode="MarkdownV2" if idx == 0 else None
                        ))
                
                await safe_call(
                    bot.send_media_group,
                    chat_id=user_id,
                    media=media_objects,
                    retries=3,
                    base_delay=1.0,
                    max_delay=8.0,
                )
            else:
                # Копируем одиночное сообщение
                await safe_call(
                    bot.copy_message,
                    chat_id=user_id,  # ЛС по tg_user_id
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                    retries=3,
                    base_delay=1.0,
                    max_delay=8.0,
                )
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"DM send failed for user {user_id}: {e}")
            return False

    async def _process_user(user_id: int) -> None:
        async with sem:
            ok = await _send_with_retry(user_id)
            if ok:
                counters["success"] += 1
            else:
                counters["fail"] += 1

    tasks = [asyncio.create_task(_process_user(uid)) for uid in recipient_ids]
    await asyncio.gather(*tasks, return_exceptions=True)

    # Итоговый отчёт администратору
    template = get_text("admin.dmbroadcast_finished_report")
    report = template.format(
        total_recipients=total_recipients,
        success=counters["success"],
        fail=counters["fail"],
    )
    try:
        await safe_call(bot.send_message, admin_chat_id, report)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"failed to send admin DM report: {e}")

@router.message(Command("ban"))
async def cmd_ban(message: Message):
    """Handle /ban command."""
    args = message.text.split()

    if len(args) < 2:
        await message.answer(get_text("admin.ban_request_id"))
        return

    try:
        user_id = int(args[1])
        reason = " ".join(args[2:]) if len(args) > 2 else "No reason provided"

        # TODO: Implement ban logic
        text = get_text("admin.ban_success").format(user_id=user_id, reason=reason)
        await message.answer(text)

        logger.info(f"Admin {message.from_user.id} banned user {user_id}: {reason}")

    except ValueError:
        await message.answer(get_text("admin.user_id_invalid"))


@router.message(Command("unban"))
async def cmd_unban(message: Message):
    """Handle /unban command."""
    args = message.text.split()

    if len(args) < 2:
        await message.answer(get_text("admin.unban_request_id"))
        return

    try:
        user_id = int(args[1])

        # TODO: Implement unban logic
        text = get_text("admin.unban_success").format(user_id=user_id)
        await message.answer(text)

        logger.info(f"Admin {message.from_user.id} unbanned user {user_id}")

    except ValueError:
        await message.answer(get_text("admin.user_id_invalid"))


@router.message(Command("listbroadcasts"))
async def cmd_list_broadcasts(message: Message):
    """Показать список запланированных рассылок."""
    async with get_session() as session:
        stmt = select(ScheduledBroadcast).where(
            ScheduledBroadcast.status == "pending"
        ).order_by(ScheduledBroadcast.scheduled_at)
        res = await session.execute(stmt)
        broadcasts = list(res.scalars().all())
    
    if not broadcasts:
        await message.answer("📭 Нет запланированных рассылок.")
        return
    
    lines = ["📋 <b>Запланированные рассылки:</b>\n"]
    for b in broadcasts:
        time_str = b.scheduled_at.strftime("%d.%m.%Y %H:%M")
        type_emoji = "👥" if b.broadcast_type == "group" else "💬"
        lines.append(f"{type_emoji} #{b.id} — {time_str}")
    
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("cancelbroadcast"))
async def cmd_cancel_broadcast(message: Message):
    """Отменить запланированную рассылку."""
    args = message.text.split()
    if len(args) < 2:
        await message.answer("❌ Укажите ID рассылки: /cancelbroadcast <id>")
        return
    
    try:
        broadcast_id = int(args[1])
    except ValueError:
        await message.answer("❌ ID должен быть числом.")
        return
    
    async with get_session() as session:
        stmt = select(ScheduledBroadcast).where(
            ScheduledBroadcast.id == broadcast_id,
            ScheduledBroadcast.status == "pending"
        )
        res = await session.execute(stmt)
        broadcast = res.scalars().first()
        
        if not broadcast:
            await message.answer(f"❌ Рассылка #{broadcast_id} не найдена или уже выполнена.")
            return
        
        await session.execute(
            update(ScheduledBroadcast)
            .where(ScheduledBroadcast.id == broadcast_id)
            .values(status="cancelled")
        )
    
    logger.info(f"Admin {message.from_user.id} cancelled scheduled broadcast #{broadcast_id}")
    await message.answer(f"✅ Рассылка #{broadcast_id} отменена.")
