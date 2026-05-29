from __future__ import annotations

import asyncio
import random
from typing import Awaitable, Callable, Iterable, Optional, TypeVar

from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiohttp import ClientConnectorError, ClientOSError, ServerDisconnectedError

from bot.utils.logger import logger

T = TypeVar("T")


DEFAULT_RETRIABLE_EXCEPTIONS = (
    TelegramNetworkError,
    ClientConnectorError,
    ClientOSError,
    ServerDisconnectedError,
    asyncio.TimeoutError,
    OSError,
)


async def safe_call(
    func: Callable[..., Awaitable[T]],
    *args,
    retries: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 8.0,
    jitter: float = 0.3,
    retriable_exceptions: Iterable[type[BaseException]] = DEFAULT_RETRIABLE_EXCEPTIONS,
    **kwargs,
) -> T:
    """
    Execute async function with retry/backoff on network errors and TelegramRetryAfter.
    - Retries on: TelegramNetworkError, aiohttp connector errors, asyncio.TimeoutError, OSError.
    - Special case: TelegramRetryAfter -> sleep for `e.retry_after` seconds (no extra backoff for that attempt).
    - Backoff: exponential base_delay * 2^attempt with random jitter (±jitter*delay), capped by max_delay.
    - Does NOT retry on logical API errors (e.g., TelegramBadRequest, TelegramForbiddenError).
    """
    attempt = 0
    op = getattr(func, "__qualname__", getattr(func, "__name__", str(func)))
    # Best-effort extract chat_id for logs
    chat_id = kwargs.get("chat_id")
    if chat_id is None and args:
        # Sometimes first arg can be message with chat or explicit chat id follows; skip heavy inspection
        for a in args:
            if isinstance(a, int):
                chat_id = a
                break
    had_retries = False
    while True:
        try:
            result = await func(*args, **kwargs)
            if had_retries:
                logger.info(f"safe_call: success after retries op={op} chat_id={chat_id} attempt={attempt}")
            return result
        except TelegramRetryAfter as e:
            wait_s = max(0, int(getattr(e, "retry_after", 1)))
            logger.warning(f"safe_call: retryafter_wait op={op} chat_id={chat_id} retry_after_s={wait_s}")
            had_retries = True
            await asyncio.sleep(wait_s)
        except tuple(retriable_exceptions) as e:
            if attempt >= retries:
                logger.error(f"safe_call: retry_exhausted op={op} chat_id={chat_id} retries={retries} err={e}")
                raise
            delay = min(max_delay, base_delay * (2 ** attempt))
            # Apply jitter: random in [1-jitter, 1+jitter]
            if jitter > 0:
                factor = 1.0 + random.uniform(-jitter, jitter)
                delay *= factor
            delay = max(0.0, delay)
            attempt += 1
            had_retries = True
            logger.warning(
                f"safe_call: retry_attempt op={op} chat_id={chat_id} attempt={attempt}/{retries} delay_s={delay:.2f} err={e}"
            )
            await asyncio.sleep(delay)
        except Exception:
            # Non-retriable/unexpected exceptions are propagated
            raise


__all__ = ["safe_call", "DEFAULT_RETRIABLE_EXCEPTIONS"]


