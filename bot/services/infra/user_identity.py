from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import User_group, User_reg, User_new


def _normalize_username(username: Optional[str]) -> Optional[str]:
    raw = (username or "").strip()
    if not raw:
        return None
    return raw if raw.startswith("@") else f"@{raw}"


async def get_user_handle_or_nickname(
    session: AsyncSession,
    *,
    user_id: int,
    chat_id: Optional[int] = None,
) -> str:
    """Вернуть '@username' или fallback на nickname, ища по всем users_* таблицам.

    Приоритет:
    1) users_group (если задан chat_id — в рамках конкретной группы)
    2) users_reg
    3) users_new

    Если username отсутствует — возвращаем nickname.
    Если ничего нет — 'пользователь {user_id}'.
    """
    # 1) users_group (самый точный контекст — конкретная группа)
    try:
        ug_stmt = select(User_group.username, User_group.nickname).where(
            User_group.tg_user_id == int(user_id)
        )
        if chat_id is not None:
            ug_stmt = ug_stmt.where(User_group.chat_id == int(chat_id))
        ug_row = (await session.execute(ug_stmt.limit(1))).first()
        if ug_row:
            username, nickname = ug_row
            norm = _normalize_username(username)
            if norm:
                return norm
            nick = (nickname or "").strip()
            if nick:
                return nick
    except Exception:
        # Фолбэчим на другие таблицы
        pass

    # 2) users_reg
    try:
        reg_row = (
            await session.execute(
                select(User_reg.username, User_reg.nickname)
                .where(User_reg.tg_user_id == int(user_id))
                .limit(1)
            )
        ).first()
        if reg_row:
            username, nickname = reg_row
            norm = _normalize_username(username)
            if norm:
                return norm
            nick = (nickname or "").strip()
            if nick:
                return nick
    except Exception:
        pass

    # 3) users_new
    try:
        new_row = (
            await session.execute(
                select(User_new.username, User_new.nickname)
                .where(User_new.tg_user_id == int(user_id))
                .limit(1)
            )
        ).first()
        if new_row:
            username, nickname = new_row
            norm = _normalize_username(username)
            if norm:
                return norm
            nick = (nickname or "").strip()
            if nick:
                return nick
    except Exception:
        pass

    return f"пользователь {user_id}"

