"""Command handlers module."""

from typing import Optional

from aiogram import Router, F
from aiogram.filters import Command, CommandStart
from aiogram.filters.command import CommandObject
from aiogram.types import Message, FSInputFile, User
from aiogram.fsm.context import FSMContext
from aiogram.enums import ChatType
import asyncio

# from bot.keyboards.reply import get_main_keyboard
from bot.keyboards.inline import get_start_cta_keyboard, get_help_keyboard, get_add_to_chat_keyboard
from bot.utils.logger import logger
from datetime import datetime, timedelta
from sqlalchemy import select
from database.engine import get_session
from bot.services.analytics.metrics import upsert_user_group
from database.models import Group, User_reg, User_new
from bot.services.llm.validator import llm_style_creator
from bot.utils.retry import safe_call
from bot.services.messaging.messages_store import answer_and_record
from bot.utils.utm_labels import ADS_UTM_LABELS
from bot.services.infra.locale_loader import get_text, _detect_lang

router = Router(name="commands")

# Исключенные пользователи для событий воронки (ботчекеры и служебные аккаунты)
FUNNEL_EXCLUDED_USER_IDS = {
    6867543337,  # ботчекер 1
    7641519930,  # ботчекер 2
}


def get_greeting_video_path() -> str:
    """Возвращает путь к приветственному видео в зависимости от языка."""
    lang = _detect_lang()
    if lang == "en":
        return "assets/greeting_video_en.mp4"
    return "assets/greeting_video.mp4"


@router.message(CommandStart(deep_link=True), F.chat.type == ChatType.PRIVATE)
async def cmd_start(message: Message, state: FSMContext, command: CommandObject):
    """Handle /start command."""
    await state.clear()

    user = message.from_user
    logger.info(f"User {user.id} started the bot")
    args_raw = (command.args or "").strip() if command else ""

    try:
        me = await safe_call(message.bot.get_me)
        bot_username = me.username or ""
    except Exception:
        bot_username = ""

    # Отправляем изображение с приветствием
    try:
        # photo = FSInputFile("assets/greeting_image.jpg")
        video = FSInputFile(get_greeting_video_path())
        await safe_call(
            message.answer_video,
            # photo=photo,
            video=video,
            caption=get_text("commands.start.private_greeting_caption"),
            parse_mode="HTML",
            reply_markup=get_start_cta_keyboard(bot_username),
        )
    except FileNotFoundError:
        # Fallback если изображения нет
        await safe_call(
            message.answer,
            get_text("commands.start.private_greeting_fallback"),
            parse_mode="HTML",
            reply_markup=get_start_cta_keyboard(bot_username),
        )

    # Deep-link регистрация из группы: ожидаем числовой chat_id в payload
    try:
        registered_chat_id = None
        if args_raw:
            try:
                # допускаем знаковый формат, но chat_id всегда int
                registered_chat_id = int(args_raw)
            except ValueError:
                registered_chat_id = None

        if registered_chat_id is not None and message.from_user:
            tg_user_id = int(message.from_user.id)
            username = (message.from_user.username or "").strip() or None
            nickname = (message.from_user.full_name or "").strip() or None
            async with get_session() as session:
                # upsert по tg_user_id
                existing = await session.execute(
                    User_reg.__table__.select().where((User_reg.tg_user_id == tg_user_id) & (User_reg.chat_id == registered_chat_id))
                )
                row = existing.first()
                if row is None:
                    session.add(
                        User_reg(
                            # user_id=tg_user_id,
                            tg_user_id=tg_user_id,
                            username=f"@{username}" if username else None,
                            nickname=nickname,
                            chat_id=registered_chat_id,
                            role=None,
                        )
                    )
                else:
                    await session.execute(
                        User_reg.__table__.update()
                        .where(User_reg.tg_user_id == tg_user_id)
                        .values(username=(f"@{username}" if username else None), nickname=nickname)
                    )
                # Дополнительно: фиксируем пользователя как активного в группе-источнике
                try:
                    await upsert_user_group(
                        session,
                        tg_user_id=tg_user_id,
                        username=username,
                        nickname=nickname,
                        chat_id=registered_chat_id,
                    )
                except Exception:
                    pass

            text = get_text("commands.start.registration_deeplink_welcome")
            styled_text = await llm_style_creator(text, tg_user_id)
            await safe_call(
                message.answer,
                # "Привет! Рад, что ты присоединился, тут я буду сообщать тебе задачи "
                styled_text or text
            )
    except Exception as e:
        logger.warning(f"/start registration error: {e}")

    # UTM-метка: ожидаем 'ref' или одну из рекламных меток из ADS_UTM_LABELS
    try:
        if message.chat and message.from_user:
            user_id = message.from_user.id
            chat_id = message.chat.id
            label = (command.args or "").strip().lower() if command else ""
            logger.info(f"label:{label}.")
            if label in {"ref"} or label in ADS_UTM_LABELS:
                async with get_session() as session:
                    row = await session.execute(
                        User_new.__table__.select().where(User_new.tg_user_id == user_id)
                    )
                    data = row.first()
                    now_ts = datetime.now().astimezone()
                    if data is None:
                        obj = User_new(
                            tg_user_id=user_id,
                            username=message.from_user.username,
                            nickname=message.from_user.full_name,
                            source_label=label,  
                        )
                        session.add(obj)
                    else:
                        # Записываем метку только если её ещё не было
                        if getattr(data, "source_label", None) is None:
                            await session.execute(
                                User_new.__table__.update()
                                .where(User_new.tg_user_id == user_id)
                                .values(source_label=label)
                            )
                    logger.info(f"/start with label '{label}' in chat {chat_id} by user {user_id}")
    except Exception:
        # Игнорируем ошибки UTM, чтобы не ломать старт
        pass

    # Send inline keyboard as well
    # await message.answer(
    #     "Or use these quick actions:", reply_markup=get_start_keyboard()
    # )


@router.message(CommandStart(deep_link=False), F.chat.type == ChatType.PRIVATE)
async def cmd_start_plain(message: Message, state: FSMContext):
    """Handle plain /start command without deep-link payload."""
    await state.clear()

    user = message.from_user
    logger.info(f"User {user.id} started the bot (plain)")

    try:
        me = await safe_call(message.bot.get_me)
        bot_username = me.username or ""
    except Exception:
        bot_username = ""

    try:
        if message.chat and message.from_user:
            user_id = message.from_user.id
            async with get_session() as session:
                row = await session.execute(
                    User_new.__table__.select().where(User_new.tg_user_id == user_id)
                )
                data = row.first()
                # label = ""
                if data is None:
                    obj = User_new(
                        tg_user_id=user_id,
                        username=message.from_user.username,
                        nickname=message.from_user.full_name,
                        # source_label=label,  
                    )
                    session.add(obj)
                # else:
                #     # Записываем метку только если её ещё не было
                #     if getattr(data, "source_label", None) is None:
                #         await session.execute(
                #             User_new.__table__.update()
                #             .where(User_new.tg_user_id == user_id)
                #             .values(source_label=label)
                #         )
                logger.info(f"/start w/o label by user {user_id}")
    except Exception:
        # Игнорируем ошибки UTM, чтобы не ломать старт
        pass

    # Отправляем изображение с приветствием
    greeting_caption = get_text("commands.start.private_greeting_caption")
    greeting_fallback = get_text("commands.start.private_greeting_fallback")

    try:
        # photo = FSInputFile("assets/greeting_image.jpg")
        video = FSInputFile(get_greeting_video_path())
        await safe_call(
            message.answer_video,
            # photo=photo,
            video=video,
            caption=greeting_caption,
            parse_mode="HTML",
            reply_markup=get_start_cta_keyboard(bot_username),
        )
    except FileNotFoundError:
        # Fallback если изображения нет
        await safe_call(
            message.answer,
            greeting_fallback,
            parse_mode="HTML",
            reply_markup=get_start_cta_keyboard(bot_username),
        )

    # Send inline keyboard as well
    # await message.answer(
    #     "Or use these quick actions:", reply_markup=get_start_keyboard()
    # )


@router.message(CommandStart(deep_link=True), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def cmd_start_group(message: Message, command: CommandObject):
    # Ничего не отвечаем при старте через ссылку с параметром ?startgroup=true
    try:
        args = (command.args or "").strip().lower() if command else ""
    except Exception:
        args = ""
    
    logger.info(f"utm:{args}")

    if args == "true":
        return

    # Иные варианты payload в группе игнорируем без ответа
    return


@router.message(Command("help"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def cmd_help(message: Message):
    """Handle /help command."""
    await send_help_group(message)


async def send_help_group(message: Message, *, reply_to_message_id: Optional[int] = None) -> None:
    """Отправить help в группу/супергруппу.

    Важно: по умолчанию НЕ является reply (чтобы поведение /help не менялось).
    Для сценариев, где нужно отвечать реплаем (например, helper fallback),
    можно передать reply_to_message_id.
    """
    chat = message.chat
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
    try:
        me = await safe_call(message.bot.get_me)
        bot_username = me.username if me and me.username else "TaskanaMVPBot"
    except Exception:
        bot_username = "TaskanaMVPBot"
    deep_link = f"https://t.me/{bot_username}?start={chat.id}"
    help_text = get_text("commands.help.group_help_text").format(deep_link=deep_link)

    kwargs = {"parse_mode": "Markdown"}
    if reply_to_message_id:
        kwargs["reply_to_message_id"] = reply_to_message_id
    await answer_and_record(message, help_text, **kwargs)


@router.message(Command("help"), F.chat.type == ChatType.PRIVATE)
async def cmd_help_author(message: Message):
    """Message2: помощь — ссылка на автора (только приват)."""
    await send_help_private(message)


async def send_help_private(message: Message, *, reply_to_message_id: Optional[int] = None) -> None:
    """Отправить help в приват.

    Важно: по умолчанию НЕ является reply (чтобы поведение /help не менялось).
    Для сценариев, где нужно отвечать реплаем (например, helper fallback),
    можно передать reply_to_message_id.
    """
    try:
        me = await safe_call(message.bot.get_me)
        bot_username = me.username or ""
    except Exception:
        bot_username = ""
    
    text = get_text("commands.help.private_help_text")
    kwargs = {
        "reply_markup": get_help_keyboard(bot_username),
        "parse_mode": "HTML",
    }
    if reply_to_message_id:
        kwargs["reply_to_message_id"] = reply_to_message_id
    await answer_and_record(message, text, **kwargs)
    # await callback.answer()


# @router.message(Command("settings"))
# async def cmd_settings(message: Message):
#     """Handle /settings command."""
#     if message.chat and message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
#         await message.answer(
#             "⚙️ <b>Settings</b>\n\nHere you can configure your preferences:",
#             reply_markup=get_main_keyboard(),
#         )
#     else:
#         await message.answer(
#             "⚙️ <b>Settings</b>\n\nHere you can configure your preferences:"
#         )


# @router.message(Command("stats"))
# async def cmd_stats(message: Message):
#     """Handle /stats command."""
#     user_id = message.from_user.id

#     # TODO: Get actual stats from database
#     stats_text = f"""
# 📊 <b>Your Statistics</b>

# 👤 User ID: <code>{user_id}</code>
# 📅 Registration: Today
# 💬 Messages sent: 0
# ⏱ Active time: 0 minutes

# More features coming soon!
#     """

#     await message.answer(stats_text)


# @router.message(Command("cancel"))
# async def cmd_cancel(message: Message, state: FSMContext):
#     """Handle /cancel command."""
#     current_state = await state.get_state()

#     if current_state is None:
#         if message.chat and message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
#             await message.answer("Nothing to cancel.", reply_markup=get_main_keyboard())
#         else:
#             await message.answer("Nothing to cancel.")
#         return

#     await state.clear()
#     if message.chat and message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
#         await message.answer("❌ Operation cancelled.", reply_markup=get_main_keyboard())
#     else:
#         await message.answer("❌ Operation cancelled.")

#     logger.info(f"User {message.from_user.id} cancelled state: {current_state}")


# @router.message(Command("cancelvoice"))
# async def cmd_cancel_voice(message: Message):
#     """Cancel voice awaiting mode."""
#     if not message.chat or not message.from_user:
#         return
#     key = (message.chat.id, message.from_user.id)
#     if key in VOICE_AWAIT:
#         VOICE_AWAIT.pop(key, None)
#         await message.answer("🎙️ Голосовой режим отменён.")
#     else:
#         await message.answer("Сейчас голосовой режим не активен.")

@router.message(Command("examples"), F.chat.type == ChatType.PRIVATE)
async def cmd_examples(message: Message):
    """Отправляет 5 сообщений-примеров с интервалом 15с. На последнем — доп.кнопка вопроса."""
    try:
        me = await safe_call(message.bot.get_me)
        bot_username = me.username or ""
    except Exception:
        bot_username = ""
    
    # Важно: ответить на callback сразу, иначе по таймауту Telegram вернёт ошибку
    try:
        await safe_call(message.answer)
    except Exception:
        # Игнорируем, если уже отвечали или query устарел
        pass
    examples = []
    for idx in range(1, 7):
        title_key = f"commands.examples.scenario_{idx}_title"
        body_key = f"commands.examples.scenario_{idx}_body"
        title = get_text(title_key)
        body = get_text(body_key)
        examples.append(f"{title}\n{body}")

    # Отправляем 5 сообщений; на каждом кнопка "добавить в чат"; на последнем — и "у меня есть вопрос"
    for idx, text in enumerate(examples, start=1):
        is_last = idx == len(examples)
        await safe_call(message.answer, text, reply_markup=get_add_to_chat_keyboard(bot_username, with_question=is_last))
        if not is_last:
            await asyncio.sleep(7)
    # Не отвечаем повторно на callback, чтобы избежать ошибок "query is too old"
