from aiogram.types import Message

from bot.utils.logger import logger
from bot.services.llm.client import transcribe_audio


async def process_group_voice(message: Message) -> str:
    """Обработка голосового сообщения: транскрипция Whisper и возврат текста.

    Возвращает пустую строку при любых ошибках, не пишет в чат.
    Лимит длительности — 180 секунд (длинные тихо игнорируются).
    """
    try:
        try:
            duration = int(message.voice.duration or 0)
        except Exception:
            duration = 0

        if duration and duration > 180:
            return ""

        try:
            bio = await message.bot.download(message.voice.file_id)
        except Exception as e:
            logger.warning(f"voice download error: {e}")
            return ""
        if not bio:
            return ""
        try:
            audio_bytes = bio.read()
        except Exception as e:
            logger.warning(f"voice read error: {e}")
            return ""

        transcribed = await transcribe_audio(audio_bytes, filename="audio.ogg")
        if not transcribed:
            return ""

        return transcribed

    except Exception as e:
        logger.warning(f"process_group_voice error: {e}")
        return ""
