"""Request queue middleware module."""

from typing import Any, Awaitable, Callable, Dict, Optional, Union
import asyncio

from aiogram import BaseMiddleware
from aiogram.types import Message, CallbackQuery


class InMemoryRequestQueue:
    """Simple in-memory async queue for storing incoming bot requests."""

    def __init__(self, maxsize: int = 0) -> None:
        # maxsize=0 means infinite size
        self._queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=maxsize)

    async def put(self, item: Dict[str, Any]) -> None:
        await self._queue.put(item)

    async def get(self) -> Dict[str, Any]:
        return await self._queue.get()

    def empty(self) -> bool:
        return self._queue.empty()

    def qsize(self) -> int:
        return self._queue.qsize()


class RequestQueueMiddleware(BaseMiddleware):
    """Middleware that enqueues every incoming update into an in-memory queue."""

    def __init__(self, queue: Optional[InMemoryRequestQueue] = None) -> None:
        self.queue = queue or InMemoryRequestQueue()

    async def __call__(
        self,
        handler: Callable[[Union[Message, CallbackQuery], Dict[str, Any]], Awaitable[Any]],
        event: Union[Message, CallbackQuery],
        data: Dict[str, Any]
    ) -> Any:
        # Prepare a compact, serializable-ish snapshot of the event
        if isinstance(event, Message):
            payload: Dict[str, Any] = {
                "type": "message",
                "user_id": event.from_user.id if event.from_user else None,
                "chat_id": event.chat.id if event.chat else None,
                "message_id": event.message_id,
                "text": event.text,
                "date": int(event.date.timestamp()) if event.date else None,
            }
        elif isinstance(event, CallbackQuery):
            payload = {
                "type": "callback_query",
                "user_id": event.from_user.id if event.from_user else None,
                "chat_id": event.message.chat.id if event.message and event.message.chat else None,
                "message_id": event.message.message_id if event.message else None,
                "data": event.data,
            }
        else:
            payload = {"type": "unknown"}

        # Enqueue and expose the queue via middleware data for downstream consumers if needed
        # await self.queue.put(payload)
        # data["request_queue"] = self.queue

        return await handler(event, data)


