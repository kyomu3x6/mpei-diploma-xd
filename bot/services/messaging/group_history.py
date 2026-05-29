"""Group messages buffering service.

Буферизует сообщения по chat_id с помощью deque и сбрасывает в БД
чанками по 50 сообщений.
"""

from __future__ import annotations

from collections import deque
from typing import Dict, Deque, Optional, List, Tuple, Any
from datetime import datetime
import asyncio

from bot.utils.logger import logger
from database.engine import get_session
from database.models import GroupMessageChunk


MAX_BUFFER_SIZE = 50


_buffers: Dict[int, Deque[str]] = {}
_user_buffers: Dict[int, Deque[int]] = {}
_usernames: Dict[int, Deque[Optional[str]]] = {}
_dates: Dict[int, Deque[int]] = {}
_first_message_at: Dict[int, datetime] = {}
_locks: Dict[int, asyncio.Lock] = {}


def _get_lock(chat_id: int) -> asyncio.Lock:
    lock = _locks.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[chat_id] = lock
    return lock


def _normalize_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    # Свести повторяющиеся пробелы/переводы строк к одному пробелу
    return " ".join(text.split())


async def append_group_message(
    chat_id: int,
    text: str,
    message_date: Optional[datetime] = None,
    user_id: Optional[int] = None,
    username: Optional[str] = None,
) -> bool:
    """Добавить сообщение в буфер группы.

    Возвращает True, если произошёл сброс чанка в БД (набрались 50 сообщений).
    """
    lock = _get_lock(chat_id)
    async with lock:
        norm = _normalize_text(text)
        if not norm:
            return False

        buf = _buffers.get(chat_id)
        users = _user_buffers.get(chat_id)
        if buf is None:
            buf = deque()
            _buffers[chat_id] = buf
        if users is None:
            users = deque()
            _user_buffers[chat_id] = users
        names = _usernames.get(chat_id)
        if names is None:
            names = deque()
            _usernames[chat_id] = names
        dates = _dates.get(chat_id)
        if dates is None:
            dates = deque()
            _dates[chat_id] = dates

        if chat_id not in _first_message_at:
            _first_message_at[chat_id] = message_date or datetime.now().astimezone()

        buf.append(norm)
        users.append(int(user_id) if user_id is not None else -1)
        uname = (username or "").strip() or None
        names.append(uname)
        try:
            ts = int((message_date or datetime.now().astimezone()).timestamp())
        except Exception:
            ts = int(datetime.now().astimezone().timestamp())
        dates.append(ts)

        # FIFO-поведение: если после добавления буфер превысил лимит — удалить самое старое сообщение
        if len(buf) > MAX_BUFFER_SIZE:
            try:
                buf.popleft()
            except Exception:
                pass
            try:
                users.popleft()
            except Exception:
                pass
            try:
                if _usernames.get(chat_id):
                    _usernames[chat_id].popleft()
            except Exception:
                pass
            try:
                if _dates.get(chat_id):
                    _dates[chat_id].popleft()
            except Exception:
                pass

        return False


async def flush_group_messages(chat_id: int) -> bool:
    """Принудительно записать буфер (если есть) в БД, даже если < MAX_BUFFER_SIZE.

    Возвращает True, если была выполнена запись в БД.
    """
    lock = _get_lock(chat_id)
    async with lock:
        buf = _buffers.get(chat_id)
        users = _user_buffers.get(chat_id)
        if not buf:
            return False

        if len(buf) == 0:
            return False

        chunk_text = " ".join(buf)
        first_at = _first_message_at.get(chat_id)
        last_at = datetime.now().astimezone()
        try:
            async with get_session() as session:
                session.add(
                    GroupMessageChunk(
                        tg_chat_id=int(chat_id),
                        chunk_text=chunk_text,
                        messages_count=len(buf),
                        first_message_at=first_at,
                        last_message_at=last_at,
                    )
                )
            logger.info("group_history: forced flush %s messages for chat %s", len(buf), chat_id)
        except Exception as e:
            logger.warning("group_history: forced flush failed for chat %s: %s", chat_id, e)
            return False

        # buf.clear()
        # if users:
        #     users.clear()
        # names = _usernames.get(chat_id)
        # if names:
        #     names.clear()
        # dts = _dates.get(chat_id)
        # if dts:
        #     dts.clear()
        # _first_message_at.pop(chat_id, None)
        return True


async def get_last_user_messages(chat_id: int, target_user_id: int, limit: int = 5) -> List[str]:
    """Вернуть последние N сообщений пользователя из буфера чата (не из БД)."""
    lock = _get_lock(chat_id)
    async with lock:
        buf = _buffers.get(chat_id)
        users = _user_buffers.get(chat_id)
        if not buf or not users or len(buf) != len(users):
            return []

        result: List[str] = []
        # Идём справа налево по параллельным декам
        # Преобразуем во временные списки для обратной итерации, объём малый
        texts = list(buf)
        uids = list(users)
        for i in range(len(texts) - 1, 0, -1):
            if uids[i] == int(target_user_id):
                result.append(texts[i])
                if len(result) >= max(1, int(limit)):
                    break
        return result



async def get_last_chat_messages(chat_id: int, limit: int = 5) -> List[Tuple[str, Optional[str], int]]:
    """Вернуть последние N сообщений чата (не из БД).

    Возвращает список кортежей (text, username, date), где:
    - username: Optional[str], если он был известен при буферизации;
    - date: Unix timestamp (int).
    Порядок элементов: от самых новых к более старым (как и раньше).
    """
    lock = _get_lock(chat_id)
    async with lock:
        buf = _buffers.get(chat_id)
        users = _user_buffers.get(chat_id)
        names = _usernames.get(chat_id)
        dts = _dates.get(chat_id)
        if not buf or not users or len(buf) != len(users):
            return []

        texts: List[str] = list(buf)
        usernames: List[Optional[str]] = list(names) if names is not None else [None] * len(texts)
        dates: List[int] = list(dts) if dts is not None else [int(datetime.now().astimezone().timestamp())] * len(texts)

        result: List[Tuple[str, Optional[str], int]] = []
        for i in range(len(texts) - 1, -1, -1):
            uname = usernames[i] if i < len(usernames) else None
            ts = int(dates[i]) if i < len(dates) else int(datetime.now().astimezone().timestamp())
            result.append((texts[i], uname, ts))
            if len(result) >= max(1, int(limit)):
                break
        return result


async def get_last_messages_excluding_user(chat_id: int, exclude_user_id: int, limit: int = 5) -> List[str]:
    """Вернуть последние N сообщений чата, исключая сообщения указанного пользователя.

    Сообщения берутся из буфера (deque) и возвращаются от самых новых к старым.
    """
    lock = _get_lock(chat_id)
    async with lock:
        buf = _buffers.get(chat_id)
        users = _user_buffers.get(chat_id)
        if not buf or not users or len(buf) != len(users):
            return []

        result: List[str] = []
        texts = list(buf)
        uids = list(users)
        for i in range(len(texts) - 1, -1, -1):
            if int(uids[i]) != int(exclude_user_id):
                result.append(texts[i])
                if len(result) >= max(1, int(limit)):
                    break
        return result


async def get_buffer_cursor(chat_id: int) -> int:
    """Возвращает текущий размер буфера сообщений чата (курсор конца)."""
    lock = _get_lock(chat_id)
    async with lock:
        buf = _buffers.get(chat_id)
        return len(buf) if buf is not None else 0


async def get_messages_after_cursor_dict(chat_id: int, cursor: int) -> List[Dict[str, Any]]:
    """Возвращает сообщения после курсора в виде словарей {text, username, date}.

    - date: Unix timestamp (int)
    - username: Optional[str]
    - text: str
    """
    lock = _get_lock(chat_id)
    async with lock:
        buf = _buffers.get(chat_id)
        users = _user_buffers.get(chat_id)
        names = _usernames.get(chat_id)
        dts = _dates.get(chat_id)
        if not buf or not users:
            return []
        # Безопасные снимки
        texts: List[str] = list(buf)
        usernames: List[Optional[str]] = list(names) if names is not None else [None] * len(texts)
        dates: List[int] = list(dts) if dts is not None else [int(datetime.now().astimezone().timestamp())] * len(texts)

        if cursor < 0:
            cursor = 0
        if cursor > len(texts):
            return []

        result: List[Dict[str, Any]] = []
        for i in range(cursor, len(texts)):
            result.append({
                "text": texts[i],
                "username": usernames[i] if i < len(usernames) else None,
                "date": int(dates[i]) if i < len(dates) else int(datetime.now().astimezone().timestamp()),
            })
        return result
