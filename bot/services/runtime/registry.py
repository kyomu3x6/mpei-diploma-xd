from bot.middlewares.request_queue import InMemoryRequestQueue
from dataclasses import dataclass
from typing import Any, Dict, Tuple, List, Optional, Set
import asyncio
from aiogram.types import Message

from bot.utils.logger import logger

REQUEST_QUEUE: Optional[InMemoryRequestQueue] = None


@dataclass
class PendingItem:
    task_id: int
    missing_fields: List[str]
    question: str
    accumulated_text: str
    llm_answer: Dict[str, Any]


PENDING: Dict[Tuple[int, int], PendingItem] = {}


@dataclass
class ClarifyCandidate:
    text: str
    message_id: int


CLARIFY_CANDIDATES: Dict[Tuple[int, int], ClarifyCandidate] = {}

_clarification_tokens: Set[Tuple[int, int]] = set()
_clarification_tokens_lock: asyncio.Lock = asyncio.Lock()


async def try_acquire_clarification_token(chat_id: int, user_id: int) -> bool:
    key = (chat_id, user_id)
    async with _clarification_tokens_lock:
        if key in _clarification_tokens:
            return False
        _clarification_tokens.add(key)
        return True


async def release_clarification_token(chat_id: int, user_id: int) -> None:
    key = (chat_id, user_id)
    async with _clarification_tokens_lock:
        _clarification_tokens.discard(key)


async def has_clarification_token(chat_id: int, user_id: int) -> bool:
    key = (chat_id, user_id)
    async with _clarification_tokens_lock:
        return key in _clarification_tokens


_changing_tokens: Set[Tuple[int, int]] = set()
_changing_tokens_lock: asyncio.Lock = asyncio.Lock()


async def try_acquire_changing_token(chat_id: int, user_id: int) -> bool:
    key = (chat_id, user_id)
    async with _changing_tokens_lock:
        if key in _changing_tokens:
            return False
        _changing_tokens.add(key)
        return True


async def release_changing_token(chat_id: int, user_id: int) -> None:
    key = (chat_id, user_id)
    async with _changing_tokens_lock:
        _changing_tokens.discard(key)


async def has_changing_token(chat_id: int, user_id: int) -> bool:
    key = (chat_id, user_id)
    async with _changing_tokens_lock:
        return key in _changing_tokens


@dataclass
class ActiveValidation:
    cancel_event: asyncio.Event
    thinking_message: Optional[Message]
    validation_type: str


_active_validations: Dict[Tuple[int, int], ActiveValidation] = {}
_active_validations_lock: asyncio.Lock = asyncio.Lock()


async def register_validation(chat_id: int, user_id: int, validation_type: str) -> ActiveValidation:
    key = (chat_id, user_id)
    async with _active_validations_lock:
        validation = ActiveValidation(
            cancel_event=asyncio.Event(),
            thinking_message=None,
            validation_type=validation_type,
        )
        _active_validations[key] = validation
        logger.info("validation_registry: registered %s for key=%s", validation_type, key)
        return validation


async def cancel_active_validation(chat_id: int, user_id: int) -> Optional[ActiveValidation]:
    key = (chat_id, user_id)
    async with _active_validations_lock:
        validation = _active_validations.pop(key, None)
        if validation:
            validation.cancel_event.set()
            logger.info("validation_registry: cancelled %s for key=%s", validation.validation_type, key)
        return validation


async def has_active_validation(chat_id: int, user_id: int) -> bool:
    key = (chat_id, user_id)
    async with _active_validations_lock:
        return key in _active_validations


async def unregister_validation(chat_id: int, user_id: int) -> None:
    key = (chat_id, user_id)
    async with _active_validations_lock:
        validation = _active_validations.pop(key, None)
        if validation:
            logger.info("validation_registry: unregistered %s for key=%s", validation.validation_type, key)
