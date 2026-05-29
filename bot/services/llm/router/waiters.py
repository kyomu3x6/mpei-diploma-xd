"""Реестры ожиданий для inline-кнопок и выбора группы."""

from typing import Any, Dict, Optional, Tuple
import asyncio

from .state import (
    INLINE_CHOICE_PREFIX,
    INLINE_CHOICE_CONFIRM,
    INLINE_CHOICE_CHANGE,
    INLINE_CHOICE_DELETE,
    INLINE_CHOICE_IGNORE,
    INLINE_CHOICE_MANUAL,
    GROUP_CHOICE_PREFIX,
)


# ===== Реестр ожиданий для inline-кнопок =====
_inline_choice_waiters: Dict[Tuple[int, int], "asyncio.Future[str]"] = {}
_inline_choice_meta: Dict[Tuple[int, int], Dict[str, Any]] = {}
_inline_choice_lock = asyncio.Lock()


async def await_inline_choice(
    chat_id: int,
    message_id: int,
    allowed_user_id: Optional[int] = None,
    timeout_s: int = 30,
) -> str:
    """Зарегистрировать ожидание нажатия inline-кнопки и дождаться результата.

    Возвращает одно из значений: "confirm"|"change"|"delete"|"ignore" (таймаут).
    """
    key = (chat_id, message_id)
    future: "asyncio.Future[str]" = asyncio.get_event_loop().create_future()

    async with _inline_choice_lock:
        _inline_choice_waiters[key] = future
        _inline_choice_meta[key] = {"allowed_user_id": allowed_user_id}

    try:
        value: str = await asyncio.wait_for(future, timeout=timeout_s)
        return value
    except asyncio.TimeoutError:
        return INLINE_CHOICE_IGNORE
    finally:
        async with _inline_choice_lock:
            _inline_choice_waiters.pop(key, None)
            _inline_choice_meta.pop(key, None)


async def resolve_inline_choice(
    chat_id: int,
    message_id: int,
    value: str,
    from_user_id: Optional[int] = None,
) -> bool:
    """Попытаться завершить ожидание выбором пользователя.

    Возвращает True, если соответствующий waiter найден и успешно завершён.
    Проверяет allowed_user_id, если он задан.
    """
    key = (chat_id, message_id)
    async with _inline_choice_lock:
        future = _inline_choice_waiters.get(key)
        meta = _inline_choice_meta.get(key) or {}

    if not future or future.done():
        return False

    allowed_id = meta.get("allowed_user_id")
    if (allowed_id is not None) and (from_user_id is not None) and (allowed_id != from_user_id):
        return False

    try:
        future.set_result(value)
        return True
    except Exception:
        return False


# ===== Реестр ожиданий для выбора группы (без таймаута) =====
_group_choice_waiters: Dict[Tuple[int, int], "asyncio.Future[str]"] = {}
_group_choice_meta: Dict[Tuple[int, int], Dict[str, Any]] = {}
_group_choice_lock = asyncio.Lock()


async def await_group_choice(
    chat_id: int,
    message_id: int,
    allowed_user_id: Optional[int] = None,
) -> str:
    """Зарегистрировать ожидание выбора группы и дождаться результата без таймаута.

    Возвращает выбранный chat_id (строкой) из callback_data вида "group:<chat_id>".
    """
    key = (chat_id, message_id)
    future: "asyncio.Future[str]" = asyncio.get_event_loop().create_future()

    async with _group_choice_lock:
        _group_choice_waiters[key] = future
        _group_choice_meta[key] = {"allowed_user_id": allowed_user_id}

    try:
        value: str = await future
        return value
    finally:
        async with _group_choice_lock:
            _group_choice_waiters.pop(key, None)
            _group_choice_meta.pop(key, None)


async def resolve_group_choice(
    chat_id: int,
    message_id: int,
    value: str,
    from_user_id: Optional[int] = None,
) -> bool:
    """Попытаться завершить ожидание выбором пользователя (значение — выбранный chat_id).

    Возвращает True при успешном завершении соответствующего waiter'а.
    Проверяет allowed_user_id, если он задан.
    """
    key = (chat_id, message_id)
    async with _group_choice_lock:
        future = _group_choice_waiters.get(key)
        meta = _group_choice_meta.get(key) or {}

    if not future or future.done():
        return False

    allowed_id = meta.get("allowed_user_id")
    if (allowed_id is not None) and (from_user_id is not None) and (allowed_id != from_user_id):
        return False

    try:
        future.set_result(value)
        return True
    except Exception:
        return False


# ===== Реестр ожиданий для текстового ввода (manual input) =====
_text_input_waiters: Dict[Tuple[int, int], "asyncio.Future[str]"] = {}
_text_input_meta: Dict[Tuple[int, int], Dict[str, Any]] = {}
_text_input_lock = asyncio.Lock()


async def await_text_input(
    chat_id: int,
    user_id: int,
    timeout_s: int = 300,
) -> Optional[str]:
    """Зарегистрировать ожидание текстового ввода от пользователя.
    
    Возвращает текст сообщения или None при таймауте.
    """
    key = (chat_id, user_id)
    future: "asyncio.Future[str]" = asyncio.get_event_loop().create_future()

    async with _text_input_lock:
        _text_input_waiters[key] = future
        _text_input_meta[key] = {}

    try:
        value: str = await asyncio.wait_for(future, timeout=timeout_s)
        return value
    except asyncio.TimeoutError:
        return None
    finally:
        async with _text_input_lock:
            _text_input_waiters.pop(key, None)
            _text_input_meta.pop(key, None)


async def resolve_text_input(
    chat_id: int,
    user_id: int,
    text: str,
) -> bool:
    """Попытаться завершить ожидание текстового ввода.
    
    Возвращает True, если соответствующий waiter найден и успешно завершён.
    """
    key = (chat_id, user_id)
    async with _text_input_lock:
        future = _text_input_waiters.get(key)

    if not future or future.done():
        return False

    try:
        future.set_result(text)
        return True
    except Exception:
        return False


def has_pending_text_input(chat_id: int, user_id: int) -> bool:
    """Проверить, есть ли активное ожидание текстового ввода для пользователя."""
    key = (chat_id, user_id)
    return key in _text_input_waiters


# Экспортируем константы для использования в других модулях
__all__ = [
    "await_inline_choice",
    "resolve_inline_choice",
    "await_group_choice",
    "resolve_group_choice",
    "await_text_input",
    "resolve_text_input",
    "has_pending_text_input",
    "INLINE_CHOICE_PREFIX",
    "INLINE_CHOICE_CONFIRM",
    "INLINE_CHOICE_CHANGE",
    "INLINE_CHOICE_DELETE",
    "INLINE_CHOICE_IGNORE",
    "INLINE_CHOICE_MANUAL",
    "GROUP_CHOICE_PREFIX",
]

