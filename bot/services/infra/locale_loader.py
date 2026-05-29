from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

import yaml

from bot.utils.logger import logger
from config import config


PROJECT_ROOT = Path(__file__).resolve().parents[3]  # infra → services → bot → dev


def _get_default_lang() -> str:
    """Язык по умолчанию берём из конфига, при отсутствии — 'ru'."""
    try:
        return (config.locale.default_lang or "ru").strip().lower() or "ru"
    except Exception:
        return "ru"


DEFAULT_LANG = _get_default_lang()


def _detect_lang() -> str:
    """
    Определяет язык:
    1) По переменной окружения, имя которой задано в конфиге (locale.env_lang_var),
    2) Иначе — из стандартной LANG,
    3) Фолбэк — DEFAULT_LANG.
    """
    env_var = getattr(getattr(config, "locale", None), "env_lang_var", "LANG") or "LANG"
    raw = os.getenv(env_var) or os.getenv("LANG", DEFAULT_LANG) or DEFAULT_LANG
    # поддержка форматов вида "ru", "ru_RU", "ru.UTF-8"
    primary = raw.split(".")[0].split("_")[0].strip().lower()
    return primary or DEFAULT_LANG


@lru_cache(maxsize=8)
def _load_yaml(lang: str, filename: str) -> Dict[str, Any]:
    """
    Базовый загрузчик YAML из папки locale/{lang}/{filename} с фолбэком на DEFAULT_LANG.
    """
    locale_dir = PROJECT_ROOT / "locale" / lang
    path = locale_dir / filename

    if not path.exists():
        if lang != DEFAULT_LANG:
            logger.warning(
                "Locale file %s for lang %s not found at %s, falling back to %s",
                filename,
                lang,
                path,
                DEFAULT_LANG,
            )
            return _load_yaml(DEFAULT_LANG, filename)
        logger.warning("Locale file not found: %s", path)
        return {}

    try:
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            logger.warning("Locale root is not a dict in %s", path)
            return {}
        return data
    except Exception as e:
        logger.exception("Failed to load locale from %s: %s", path, e)
        if lang != DEFAULT_LANG:
            return _load_yaml(DEFAULT_LANG, filename)
        return {}


@lru_cache(maxsize=8)
def _load_prompts(lang: str) -> Dict[str, Any]:
    """Загружает prompts.yaml для указанного языка с кэшем."""
    return _load_yaml(lang, "prompts.yaml")


@lru_cache(maxsize=8)
def _load_inline_buttons(lang: str) -> Dict[str, Any]:
    """Загружает inline_buttons.yaml для указанного языка с кэшем."""
    return _load_yaml(lang, "inline_buttons.yaml")


@lru_cache(maxsize=8)
def _load_texts(lang: str) -> Dict[str, Any]:
    """Загружает texts.yaml для указанного языка с кэшем."""
    return _load_yaml(lang, "texts.yaml")


def _traverse_key(data: Dict[str, Any], key: str) -> Any:
    """Общий обход дерева по ключу вида 'section.subsection.key'."""
    node: Any = data
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def get_prompt(key: str, lang: str | None = None) -> str:
    """Возвращает строковый промпт по ключу вида 'section.subsection.key'."""
    effective_lang = (lang or _detect_lang()) or DEFAULT_LANG
    data = _load_prompts(effective_lang)

    node = _traverse_key(data, key)
    if node is None:
        logger.warning("Prompt key %s not found for lang %s", key, effective_lang)
        return ""

    if not isinstance(node, str):
        logger.warning(
            "Prompt key %s for lang %s is not a string (got %r)",
            key,
            effective_lang,
            type(node),
        )
        return ""

    return node


def get_button_text(
    key: str,
    *,
    default: str = "",
    lang: str | None = None,
) -> str:
    """
    Возвращает текст кнопки по ключу из inline_buttons.yaml.

    - Ключ вида 'section.subsection.key', например 'tasks.list_empty'.
    - Если значение в YAML отсутствует или пустое, вернёт default.
    """
    effective_lang = (lang or _detect_lang()) or DEFAULT_LANG
    data = _load_inline_buttons(effective_lang)

    node = _traverse_key(data, key)
    if node is None:
        if default:
            return default
        logger.warning(
            "Inline button key %s not found for lang %s",
            key,
            effective_lang,
        )
        return default

    if not isinstance(node, str):
        logger.warning(
            "Inline button key %s for lang %s is not a string (got %r)",
            key,
            effective_lang,
            type(node),
        )
        return default

    value = node.strip()
    return value or default


def get_text(
    key: str,
    *,
    lang: str | None = None,
) -> str:
    """
    Возвращает текст пользовательского сообщения по ключу из texts.yaml.

    - Ключ вида 'section.subsection.key', например 'commands.start.private_greeting_caption'.
    - Если ключ не найден или значение не строка — логируем и возвращаем пустую строку.
    """
    effective_lang = (lang or _detect_lang()) or DEFAULT_LANG
    data = _load_texts(effective_lang)

    node = _traverse_key(data, key)
    if node is None:
        logger.warning("Text key %s not found for lang %s", key, effective_lang)
        return ""

    if not isinstance(node, str):
        logger.warning(
            "Text key %s for lang %s is not a string (got %r)",
            key,
            effective_lang,
            type(node),
        )
        return ""

    return node


