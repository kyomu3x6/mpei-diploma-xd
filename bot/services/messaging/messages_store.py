"""Service for persisting Telegram message metadata into database.messages."""

from __future__ import annotations

from typing import Optional, Dict, Any
from datetime import datetime

from bot.utils.logger import logger
from bot.utils.retry import safe_call
from database.engine import get_session
from database.models import Message as DbMessage
from config import config


def _safe_int(value: Any) -> Optional[int]:
    try:
        if value is None:
            return None
        return int(value)
    except Exception:
        return None


def _convert_to_naive_datetime(dt: Optional[datetime]) -> datetime:
    """Конвертирует datetime в naive datetime (без timezone).
    
    Args:
        dt: datetime объект (может быть с timezone или без)
        
    Returns:
        naive datetime объект (без timezone)
    """
    if isinstance(dt, datetime):
        try:
            # Если datetime имеет timezone, удаляем его
            if dt.tzinfo is not None:
                return dt.replace(tzinfo=None)
            # Если уже naive, возвращаем как есть
            return dt
        except Exception:
            pass
    # Если не datetime или произошла ошибка, возвращаем текущее время как naive
    return datetime.now()


def _build_original_payload(reply_to_message: Any) -> Optional[Dict[str, Any]]:
    if not reply_to_message:
        return None
    try:
        orig_message_id = _safe_int(getattr(reply_to_message, "message_id", None))
        from_user = getattr(reply_to_message, "from_user", None)
        orig_user_id = _safe_int(getattr(from_user, "id", None))
        # Берём текст оригинала как reply_to_message.text или caption (если это, например, медиа)
        orig_text = getattr(reply_to_message, "text", None)
        if not orig_text:
            orig_text = getattr(reply_to_message, "caption", None)
        return {
            "message_id": orig_message_id,
            "message": (orig_text or "").strip(),
            "user_id": orig_user_id,
        }
    except Exception:
        return None


async def record_message_metadata(
    message: Any, 
    text: Optional[str] = None,
    onboarding_stage: Optional[str] = None
) -> None:
    """
    Persist minimal message metadata into DB.
    - message: aiogram.types.Message (или совместимый объект с теми же атрибутами)
    - text: итоговый текст сообщения, который сохраняем как message (если None — возьмём message.text)
    - onboarding_stage: точка онбординг-пайплайна (из groups.onboarding_stage)
    """
    try:
        chat = getattr(message, "chat", None)
        from_user = getattr(message, "from_user", None)
        reply_to_message = getattr(message, "reply_to_message", None)

        chat_id = _safe_int(getattr(chat, "id", None))
        message_id = _safe_int(getattr(message, "message_id", None))
        user_id = _safe_int(getattr(from_user, "id", None))

        if chat_id is None or message_id is None or user_id is None:
            logger.warning("record_message_metadata: missing required ids (chat_id=%s, message_id=%s, user_id=%s)", chat_id, message_id, user_id)
            return

        # Пропускаем сохранение для ботчекера
        if chat_id == config.bot.health_checker_id:
            logger.debug(f"record_message_metadata: skipping health checker message (chat_id={chat_id})")
            return

        final_text = (text or getattr(message, "text", "") or getattr(message, "caption", "") or "").strip()
        date_dt = _convert_to_naive_datetime(getattr(message, "date", None))
        original_payload = _build_original_payload(reply_to_message)
        # username: берём из from_user.username
        try:
            username_raw = getattr(getattr(message, "from_user", None), "username", None)
            username = (username_raw or "").strip() or None
        except Exception:
            username = None

        async with get_session() as session:
            session.add(
                DbMessage(
                    chat_id=int(chat_id),
                    message_id=int(message_id),
                    user_id=int(user_id),
                    message=final_text,
                    date=date_dt,
                    original=original_payload,
                    username=username,
                    onboarding_stage=onboarding_stage,
                )
            )
    except Exception as e:
        logger.warning("record_message_metadata failed: %s", e)


async def answer_and_record(msg: Any, text: str, **kwargs) -> Any:
    """
    Обёртка: отправить ответ и записать его метаданные в таблицу messages.
    - msg: исходное сообщение пользователя (aiogram.types.Message)
    - text: текст ответа бота
    - kwargs: дополнительные параметры для msg.answer (например, parse_mode)
    Возвращает отправленное сообщение (aiogram.types.Message).
    """
    sent = await safe_call(msg.answer, text, **kwargs)
    
    # Пропускаем сохранение ответа для ботчекера
    try:
        chat = getattr(msg, "chat", None)
        chat_id = _safe_int(getattr(chat, "id", None))
        if chat_id == config.bot.health_checker_id:
            logger.debug(f"answer_and_record: skipping health checker response (chat_id={chat_id})")
            return sent
    except Exception:
        pass
    
    try:
        # Для медиасообщений у ответа может быть caption вместо text
        sent_text = getattr(sent, "text", None) or getattr(sent, "caption", "") or ""
        await record_message_metadata(sent, text=sent_text)
    except Exception as e:
        logger.warning("answer_and_record: failed to record sent message: %s", e)
    return sent

