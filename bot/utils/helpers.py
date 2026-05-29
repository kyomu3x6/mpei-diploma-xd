"""Helper functions module."""

import re
from typing import Optional, Union
from datetime import datetime, timedelta

from aiogram.types import Message, User

_TG_USERNAME_RE = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_]{4,31})(?![A-Za-z0-9_])")


def get_user_link(user: User) -> str:
    """
    Get user mention link.
    
    Args:
        user: User object
        
    Returns:
        HTML mention link
    """
    return f'<a href="tg://user?id={user.id}">{user.full_name}</a>'


def get_username_link(username: str) -> str:
    """
    Get username link.
    
    Args:
        username: Username without @
        
    Returns:
        Username link
    """
    return f"@{username}" if not username.startswith("@") else username


def format_duration(seconds: int) -> str:
    """
    Format duration in seconds to human-readable format.
    
    Args:
        seconds: Duration in seconds
        
    Returns:
        Formatted duration string
    """
    if seconds < 60:
        return f"{seconds}с"
    elif seconds < 3600:
        minutes = seconds // 60
        return f"{minutes}м"
    elif seconds < 86400:
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        return f"{hours}ч {minutes}м" if minutes else f"{hours}ч"
    else:
        days = seconds // 86400
        hours = (seconds % 86400) // 3600
        return f"{days}д {hours}ч" if hours else f"{days}д"


def parse_time_duration(duration_str: str) -> Optional[int]:
    """
    Parse time duration string to seconds.
    
    Examples:
        "30s" -> 30
        "5m" -> 300
        "2h" -> 7200
        "1d" -> 86400
        
    Args:
        duration_str: Duration string
        
    Returns:
        Duration in seconds or None if invalid
    """
    pattern = r"^(\d+)([smhd])$"
    match = re.match(pattern, duration_str.lower().strip())
    
    if not match:
        return None
    
    value = int(match.group(1))
    unit = match.group(2)
    
    multipliers = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
    }
    
    return value * multipliers.get(unit, 1)


def escape_html(text: str) -> str:
    """
    Escape HTML special characters.
    
    Args:
        text: Text to escape
        
    Returns:
        Escaped text
    """
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def neutralize_telegram_usernames(text: str) -> str:
    """Нейтрализует Telegram-упоминания в формате @username.

    Заменяет ведущий символ '@' на полноширинный '＠', чтобы Telegram
    не превращал это в пинг/упоминание.
    """
    if not text:
        return text
    return _TG_USERNAME_RE.sub(r"＠\1", text)


def truncate_text(text: str, max_length: int = 100, suffix: str = "...") -> str:
    """
    Truncate text to specified length.
    
    Args:
        text: Text to truncate
        max_length: Maximum length
        suffix: Suffix to add if truncated
        
    Returns:
        Truncated text
    """
    if len(text) <= max_length:
        return text
    
    return text[: max_length - len(suffix)] + suffix


def truncate_task_text(text: str, max_length: int = 80, suffix: str = "...") -> str:
    """
    Truncate task text to fit in ~2 lines of Telegram message.
    
    Args:
        text: Task text to truncate
        max_length: Maximum length (default 80 chars for ~2 lines)
        suffix: Suffix to add if truncated
        
    Returns:
        Truncated task text
    """
    if len(text) <= max_length:
        return text
    
    # Try to truncate at word boundary
    truncated = text[: max_length - len(suffix)]
    last_space = truncated.rfind(" ")
    
    if last_space > max_length * 0.7:  # Only break at word if it's not too early
        truncated = truncated[:last_space]
    
    return truncated + suffix


def format_number(number: Union[int, float]) -> str:
    """
    Format number with thousand separators.
    
    Args:
        number: Number to format
        
    Returns:
        Formatted number string
    """
    if isinstance(number, float):
        return f"{number:,.2f}"
    return f"{number:,}"


def get_file_size_string(size_bytes: int) -> str:
    """
    Convert file size in bytes to human-readable format.
    
    Args:
        size_bytes: Size in bytes
        
    Returns:
        Formatted size string
    """
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size_bytes < 1024.0:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024.0
    return f"{size_bytes:.2f} PB"


def is_valid_user_id(user_id: Union[str, int]) -> bool:
    """
    Check if user ID is valid.
    
    Args:
        user_id: User ID to check
        
    Returns:
        True if valid, False otherwise
    """
    try:
        user_id = int(user_id)
        return user_id > 0
    except (ValueError, TypeError):
        return False


def extract_args(message: Message) -> Optional[str]:
    """
    Extract command arguments from message.
    
    Args:
        message: Message object
        
    Returns:
        Arguments string or None
    """
    if not message.text:
        return None
    
    parts = message.text.split(maxsplit=1)
    return parts[1] if len(parts) > 1 else None


def parse_callback_data(callback_data: str) -> tuple[str, Optional[str]]:
    """
    Parse callback data string.
    
    Args:
        callback_data: Callback data string (format: "action:value")
        
    Returns:
        Tuple of (action, value)
    """
    parts = callback_data.split(":", 1)
    action = parts[0]
    value = parts[1] if len(parts) > 1 else None
    return action, value


def calculate_age(birth_date: datetime) -> int:
    """
    Calculate age from birth date.
    
    Args:
        birth_date: Birth date
        
    Returns:
        Age in years
    """
    today = datetime.now()
    age = today.year - birth_date.year
    
    # Check if birthday hasn't occurred this year
    if (today.month, today.day) < (birth_date.month, birth_date.day):
        age -= 1
    
    return age


def get_tomorrow() -> datetime:
    """Get tomorrow's date at 00:00."""
    return datetime.now().replace(
        hour=0, minute=0, second=0, microsecond=0
    ) + timedelta(days=1)


def chunks(lst: list, n: int) -> list[list]:
    """
    Split list into chunks of size n.
    
    Args:
        lst: List to split
        n: Chunk size
        
    Returns:
        List of chunks
    """
    return [lst[i:i + n] for i in range(0, len(lst), n)]


def format_group_link(group_name: str, invite_link: Optional[str] = None, is_private: bool = False) -> str:
    """
    Форматирует название группы как кликабельную ссылку (только для личных чатов).
    
    Args:
        group_name: Название группы
        invite_link: Invite-ссылка на группу
        is_private: Является ли текущий чат личным (True для личных сообщений)
        
    Returns:
        HTML-ссылка на группу или просто название
    """
    if is_private and invite_link:
        escaped_name = escape_html(group_name)
        return f'<a href="{invite_link}">{escaped_name}</a>'
    return escape_html(group_name)


def format_deadline_offset(old_deadline: datetime, new_deadline: datetime, lang: str = "ru") -> str:
    """
    Форматирует смещение дедлайна в человекочитаемый формат.
    
    Args:
        old_deadline: старый дедлайн
        new_deadline: новый дедлайн
        lang: язык ("ru" или "en")
        
    Returns:
        Строка вида "+2 дня", "+5 часов", "-1 день" и т.д.
    """
    # Вычисляем разницу
    delta = new_deadline - old_deadline
    total_seconds = int(delta.total_seconds())
    
    # Определяем знак
    is_positive = total_seconds >= 0
    abs_seconds = abs(total_seconds)
    
    # Разбиваем на дни и часы
    days = abs_seconds // 86400
    hours = (abs_seconds % 86400) // 3600
    
    # Функция склонения для русского языка
    def pluralize_ru(n: int, one: str, two: str, five: str) -> str:
        """Склоняет слово в зависимости от числа (русский)."""
        n = abs(n)
        if n % 10 == 1 and n % 100 != 11:
            return one
        elif 2 <= n % 10 <= 4 and (n % 100 < 10 or n % 100 >= 20):
            return two
        else:
            return five
    
    # Функция склонения для английского языка
    def pluralize_en(n: int, singular: str, plural: str) -> str:
        """Склоняет слово в зависимости от числа (английский)."""
        return singular if abs(n) == 1 else plural
    
    # Формируем результат
    parts = []
    
    if days > 0:
        if lang == "en":
            day_word = pluralize_en(days, "day", "days")
            parts.append(f"{days} {day_word}")
        else:
            day_word = pluralize_ru(days, "день", "дня", "дней")
            parts.append(f"{days} {day_word}")
    
    if hours > 0:
        if lang == "en":
            hour_word = pluralize_en(hours, "hour", "hours")
            parts.append(f"{hours} {hour_word}")
        else:
            hour_word = pluralize_ru(hours, "час", "часа", "часов")
            parts.append(f"{hours} {hour_word}")
    
    # Если ничего не добавили (менее часа)
    if not parts:
        if lang == "en":
            return "+0 hours" if is_positive else "-0 hours"
        else:
            return "+0 часов" if is_positive else "-0 часов"
    
    # Собираем строку
    result = " ".join(parts)
    sign = "+" if is_positive else "-"
    
    return f"{sign}{result}"