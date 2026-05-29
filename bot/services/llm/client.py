"""LLM client.

Chat + vision → xAI `/v1/chat/completions` (OpenAI-compatible, via the
OpenAI SDK pointed at api.x.ai).

Audio transcription → xAI `/v1/stt` (NOT OpenAI-compatible: different path,
multipart with no `model` field). Done via direct aiohttp POST.

Single key (XAI_API_KEY) covers everything.
"""

import os
from typing import Any, Dict, List, Optional

import aiohttp
from openai import AsyncOpenAI

from bot.utils.logger import logger


_XAI_API_KEY = os.getenv("XAI_API_KEY")
_XAI_BASE_URL = os.getenv("XAI_BASE_URL", "https://api.x.ai/v1")
_XAI_MODEL = os.getenv("XAI_MODEL", "grok-4-fast")
_XAI_STT_URL = os.getenv("XAI_STT_URL", "https://api.x.ai/v1/stt")
_XAI_STT_LANGUAGE = os.getenv("XAI_STT_LANGUAGE", "ru")

_chat_client: Optional[AsyncOpenAI] = None


def get_client() -> AsyncOpenAI:
    """Return the xAI-pointed OpenAI SDK client used for chat + vision."""
    global _chat_client
    if _chat_client is None:
        _chat_client = AsyncOpenAI(
            api_key=_XAI_API_KEY,
            base_url=_XAI_BASE_URL,
        )
    return _chat_client


async def chat_with_metrics(messages: List[Dict[str, str]], temperature: float = 0.2, timeout_s: int = 60, source: Optional[str] = None) -> Optional[Dict[str, Any]]:
    logger.info(f"🚀 DEBUG: Starting xAI call with model={_XAI_MODEL}")
    if not _XAI_API_KEY:
        logger.warning("No XAI_API_KEY found")
        return None

    client = get_client()
    user_messages = [m for m in messages if m.get("role") == "user"]
    logger.info(f"SEXDEBUG: {source}\nВХОДНЫЕ ДАННЫЕ: {user_messages}")

    try:
        logger.info("📡 DEBUG: Sending request to xAI...")
        raw_response = await client.chat.completions.with_raw_response.create(
            model=_XAI_MODEL,
            messages=messages,
            timeout=timeout_s,
        )
        logger.info("✅ DEBUG: xAI API call successful")
    except Exception as e:
        logger.error(f"❌ DEBUG: xAI API call failed: {e}")
        raise

    resp = raw_response.parse()
    headers = raw_response.headers

    # xAI doesn't send openai-processing-ms; keep the field for log shape compat.
    openai_processing_ms = None
    x_request_id = None
    try:
        x_request_id = headers.get("x-request-id")
    except Exception as e:
        logger.warning(f"Failed to get x-request-id header: {e}")

    if not resp.choices:
        logger.warning("LLM returned no choices")
        return {
            "content": None,
            "openai_processing_ms": openai_processing_ms,
            "x_request_id": x_request_id,
            "prompt_tokens": None,
            "completion_tokens": None,
            "model": _XAI_MODEL,
            "finish_reason": None,
        }

    content: Optional[str] = resp.choices[0].message.content

    try:
        finish_reason = getattr(resp.choices[0], "finish_reason", None)
    except Exception:
        finish_reason = None

    prompt_tokens = completion_tokens = total_tokens = None
    try:
        usage = getattr(resp, "usage", None)
        if usage is not None:
            prompt_tokens = getattr(usage, "prompt_tokens", None)
            completion_tokens = getattr(usage, "completion_tokens", None)
            total_tokens = getattr(usage, "total_tokens", None)
    except Exception:
        pass

    logged_content = content
    logger.info(
        "LLM response received | model=%s | finish_reason=%s | tokens(p=%s,c=%s,t=%s) | "
        "x_request_id=%s | content=%r",
        _XAI_MODEL,
        finish_reason,
        prompt_tokens,
        completion_tokens,
        total_tokens,
        x_request_id,
        logged_content,
    )

    return {
        "content": content,
        "openai_processing_ms": openai_processing_ms,
        "x_request_id": x_request_id,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "model": _XAI_MODEL,
        "finish_reason": finish_reason,
    }


async def chat(messages: List[Dict[str, str]], temperature: float = 0.2, timeout_s: int = 60, source: Optional[str] = None) -> Optional[str]:
    result = await chat_with_metrics(messages, temperature, timeout_s, source)
    if result is None:
        return None
    return result.get("content")


async def transcribe_audio(
    data: bytes,
    filename: str = "audio.ogg",
    model: Optional[str] = None,  # accepted for back-compat; xAI STT has no model arg
    timeout_s: int = 60,
) -> Optional[str]:
    """Transcribe voice audio via xAI STT (`POST /v1/stt`, multipart).

    xAI STT is NOT OpenAI-compatible — it uses a different path and form
    fields (no `model`, has `language`/`format`/`keyterm`). So this calls
    the endpoint directly via aiohttp.

    Returns None on error or when XAI_API_KEY is unset.
    """
    del model  # signature compat with the old Whisper version

    if not _XAI_API_KEY:
        logger.warning("No XAI_API_KEY found (needed for STT)")
        return None

    # Telegram voice messages are OGG/Opus by default; map common extensions
    # to MIME types so xAI sniffs them correctly.
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "ogg"
    mime = {
        "ogg": "audio/ogg",
        "oga": "audio/ogg",
        "mp3": "audio/mpeg",
        "wav": "audio/wav",
        "m4a": "audio/mp4",
        "webm": "audio/webm",
    }.get(ext, "application/octet-stream")

    form = aiohttp.FormData()
    form.add_field("language", _XAI_STT_LANGUAGE)
    form.add_field("format", "true")
    # `file` must be the LAST field per xAI docs.
    form.add_field("file", data, filename=filename, content_type=mime)

    headers = {"Authorization": f"Bearer {_XAI_API_KEY}"}
    timeout = aiohttp.ClientTimeout(total=timeout_s)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(_XAI_STT_URL, data=form, headers=headers) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    logger.warning(
                        "xAI STT error | status=%s body=%s", resp.status, body[:400]
                    )
                    return None
                payload = await resp.json()
    except Exception as e:
        logger.warning(f"xAI STT request error: {e}")
        return None

    text = (payload.get("text") or "").strip()
    logger.info(
        "xAI STT result | duration=%.1fs lang=%s len=%d",
        payload.get("duration", 0) or 0,
        payload.get("language", "?"),
        len(text),
    )
    return text or None
