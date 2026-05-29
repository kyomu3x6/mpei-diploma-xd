"""Extract text from photo / document attachments.

Used as the media analogue of voice transcription: returns plain text that
the LangGraph router can ingest the same way it does with Whisper output.

- Photo without caption → GPT-5-mini vision (the same OpenAI client we use
  for chat/transcription) extracts/describes any task formulation in the image.
- PDF / DOCX / TXT document → local text extraction via pypdf/python-docx;
  no LLM call needed.

All extractors return an empty string on failure (mirrors process_group_voice).
"""

from __future__ import annotations

import base64
import io
from typing import Optional

from aiogram.types import Message

from bot.services.llm.client import get_client, _XAI_MODEL
from bot.utils.logger import logger


_MAX_FILE_BYTES = 5 * 1024 * 1024          # 5 MB documents
_MAX_PHOTO_BYTES = 10 * 1024 * 1024        # 10 MB photos
_MAX_PDF_PAGES = 20                        # extract first 20 pages
_MAX_EXTRACTED_CHARS = 10_000              # truncate before feeding to LangGraph

_SUPPORTED_DOC_MIME = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text/plain",
}


_VISION_PROMPT = (
    "На изображении может быть формулировка задачи (скрин ТЗ, переписки, "
    "доски и т.п.). Извлеки текст задачи или опиши, что нужно сделать, "
    "одной фразой на русском. Если задачи нет — верни пустой ответ."
)


async def extract_from_photo(message: Message) -> str:
    """Run vision on the largest photo attached to the message."""
    photos = getattr(message, "photo", None) or []
    if not photos:
        return ""

    photo = photos[-1]  # highest resolution
    if (photo.file_size or 0) > _MAX_PHOTO_BYTES:
        logger.info(
            "media: photo too large, skipped | size=%s max=%s",
            photo.file_size, _MAX_PHOTO_BYTES,
        )
        return ""

    try:
        bio = await message.bot.download(photo.file_id)
    except Exception as e:
        logger.warning(f"media: photo download error: {e}")
        return ""
    if not bio:
        return ""
    try:
        data = bio.read()
    except Exception as e:
        logger.warning(f"media: photo read error: {e}")
        return ""

    b64 = base64.b64encode(data).decode("ascii")
    client = get_client()
    try:
        resp = await client.chat.completions.create(
            model=_XAI_MODEL,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _VISION_PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                        },
                    ],
                }
            ],
        )
    except Exception as e:
        logger.warning(f"media: vision call error: {e}")
        return ""

    try:
        content = resp.choices[0].message.content or ""
    except Exception:
        return ""

    return _truncate(content.strip())


async def extract_from_document(message: Message) -> str:
    """Extract plain text from PDF / DOCX / TXT documents."""
    doc = getattr(message, "document", None)
    if doc is None:
        return ""

    mime = (doc.mime_type or "").lower()
    if mime not in _SUPPORTED_DOC_MIME:
        logger.info("media: unsupported document mime, skipped | mime=%s", mime)
        return ""

    if (doc.file_size or 0) > _MAX_FILE_BYTES:
        logger.info(
            "media: document too large, skipped | size=%s max=%s",
            doc.file_size, _MAX_FILE_BYTES,
        )
        return ""

    try:
        bio = await message.bot.download(doc.file_id)
    except Exception as e:
        logger.warning(f"media: document download error: {e}")
        return ""
    if not bio:
        return ""

    try:
        data = bio.read()
    except Exception as e:
        logger.warning(f"media: document read error: {e}")
        return ""

    extracted: Optional[str] = None
    if mime == "application/pdf":
        extracted = _extract_pdf_text(data)
    elif mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        extracted = _extract_docx_text(data)
    elif mime == "text/plain":
        extracted = _extract_txt(data)

    if not extracted:
        return ""

    return _truncate(extracted)


def _extract_pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except Exception as e:
        logger.warning(f"media: pypdf import failed: {e}")
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as e:
        logger.warning(f"media: PdfReader open error: {e}")
        return ""

    parts = []
    for i, page in enumerate(reader.pages[:_MAX_PDF_PAGES]):
        try:
            parts.append(page.extract_text() or "")
        except Exception as e:
            logger.warning(f"media: pdf page {i} extract failed: {e}")
    return "\n".join(p for p in parts if p).strip()


def _extract_docx_text(data: bytes) -> str:
    try:
        from docx import Document
    except Exception as e:
        logger.warning(f"media: python-docx import failed: {e}")
        return ""
    try:
        document = Document(io.BytesIO(data))
    except Exception as e:
        logger.warning(f"media: docx open error: {e}")
        return ""
    return "\n".join(p.text for p in document.paragraphs if p.text).strip()


def _extract_txt(data: bytes) -> str:
    for encoding in ("utf-8", "cp1251", "latin-1"):
        try:
            return data.decode(encoding).strip()
        except UnicodeDecodeError:
            continue
    return ""


def _truncate(text: str) -> str:
    if len(text) <= _MAX_EXTRACTED_CHARS:
        return text
    return text[:_MAX_EXTRACTED_CHARS] + "…"
