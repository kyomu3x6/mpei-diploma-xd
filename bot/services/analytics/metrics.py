from __future__ import annotations

from typing import Optional, Dict, Any
from datetime import datetime, timedelta

from pathlib import Path
from sqlalchemy import text, select, func, case, cast, Float, Numeric, Boolean, or_
from sqlalchemy.ext.asyncio import AsyncSession

from bot.utils.logger import logger
from bot.utils.utm_labels import UTM_LABEL_ALL
from database.models import (
    Task,
    TaskMetricEvent,
    Group,
    User_reg,
    User_group,
    User_new,
    Campaign,
    Message,
)

# Линтер/читаемость: используем псевдоним User для User_reg в ORM-запросах
# User = User_reg


def _apply_utm_filter_on_group(stmt, utm_label: Optional[str], chat_id: Optional[int] = None):
    """Добавить фильтрацию по UTM через Group.first_user → users_new.source_label.
    
    Args:
        stmt: SQLAlchemy statement
        utm_label: UTM-метка для фильтрации (None, 'all' или конкретная метка)
        chat_id: ID чата для фильтрации (если None - все чаты)
    """
    if chat_id is not None:
        stmt = stmt.where(Group.tg_chat_id == chat_id)
    
    if utm_label == UTM_LABEL_ALL:
        return stmt
    stmt = stmt.join(User_new, User_new.tg_user_id == Group.first_user)
    if utm_label is None:
        stmt = stmt.where(User_new.source_label.is_(None))
    else:
        stmt = stmt.where(User_new.source_label == utm_label)
    return stmt


def _apply_utm_filter_on_task_events(stmt, utm_label: Optional[str], chat_id: Optional[int] = None):
    """Добавить фильтрацию по UTM для TaskMetricEvent через чат → группу → users_new.
    
    Args:
        stmt: SQLAlchemy statement
        utm_label: UTM-метка для фильтрации (None, 'all' или конкретная метка)
        chat_id: ID чата для фильтрации (если None - все чаты)
    """
    if chat_id is not None:
        stmt = stmt.where(TaskMetricEvent.chat_id == chat_id)
    
    if utm_label == UTM_LABEL_ALL:
        return stmt
    # Явно задаём левую сторону join'ов, чтобы избежать неоднозначности
    stmt = stmt.select_from(TaskMetricEvent)
    stmt = stmt.join(Group, Group.tg_chat_id == TaskMetricEvent.chat_id)
    stmt = stmt.join(User_new, User_new.tg_user_id == Group.first_user)
    if utm_label is None:
        stmt = stmt.where(User_new.source_label.is_(None))
    else:
        stmt = stmt.where(User_new.source_label == utm_label)
    return stmt


def _apply_utm_filter_on_user_group(stmt, utm_label: Optional[str], chat_id: Optional[int] = None):
    """Добавить фильтрацию по UTM для User_group через чат → группу → users_new.
    
    Args:
        stmt: SQLAlchemy statement
        utm_label: UTM-метка для фильтрации (None, 'all' или конкретная метка)
        chat_id: ID чата для фильтрации (если None - все чаты)
    """
    if chat_id is not None:
        stmt = stmt.where(User_group.chat_id == chat_id)
    
    if utm_label == UTM_LABEL_ALL:
        return stmt
    stmt = stmt.join(Group, Group.tg_chat_id == User_group.chat_id)
    stmt = stmt.join(User_new, User_new.tg_user_id == Group.first_user)
    if utm_label is None:
        stmt = stmt.where(User_new.source_label.is_(None))
    else:
        stmt = stmt.where(User_new.source_label == utm_label)
    return stmt


def _apply_utm_filter_on_tasks(stmt, utm_label: Optional[str], chat_id: Optional[int] = None):
    """Добавить фильтрацию по UTM для Task через чат → группу → users_new.
    
    Args:
        stmt: SQLAlchemy statement
        utm_label: UTM-метка для фильтрации (None, 'all' или конкретная метка)
        chat_id: ID чата для фильтрации (если None - все чаты)
    """
    if chat_id is not None:
        stmt = stmt.where(Task.chat_id == chat_id)
    
    if utm_label == UTM_LABEL_ALL:
        return stmt
    # Явно задаём левую сторону join'ов, чтобы избежать неоднозначности
    stmt = stmt.select_from(Task)
    stmt = stmt.join(Group, Group.tg_chat_id == Task.chat_id)
    stmt = stmt.join(User_new, User_new.tg_user_id == Group.first_user)
    if utm_label is None:
        stmt = stmt.where(User_new.source_label.is_(None))
    else:
        stmt = stmt.where(User_new.source_label == utm_label)
    return stmt


def _apply_utm_filter_on_task_events_joined_group(
    stmt, utm_label: Optional[str], chat_id: Optional[int] = None
):
    """UTM filter for TaskMetricEvent queries that already JOIN groups.

    Used by product_overview_v1 segment queries to avoid duplicate JOIN groups
    when applying UTM filter.
    """
    if chat_id is not None:
        stmt = stmt.where(TaskMetricEvent.chat_id == chat_id)

    if utm_label == UTM_LABEL_ALL:
        return stmt

    stmt = stmt.join(User_new, User_new.tg_user_id == Group.first_user)
    if utm_label is None:
        stmt = stmt.where(User_new.source_label.is_(None))
    else:
        stmt = stmt.where(User_new.source_label == utm_label)
    return stmt


async def record_task_event(
    session: AsyncSession,
    *,
    event_type: str,
    task_id: Optional[int] = None,
    user_id: Optional[int] = None,
    chat_id: Optional[int] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    expiration: Optional[datetime] = None,
    button_done: Optional[bool] = None,
    from_: Optional[str] = None,
    to_: Optional[str] = None,
    task_text: Optional[str] = None,
    source: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    created_at: Optional[datetime] = None,
) -> None:
    """Записать событие метрики в БД в рамках текущей сессии.

    Не коммитит транзакцию; предполагается, что управление внешнее (get_session).
    """
    try:
        event = TaskMetricEvent(
            task_id=task_id,
            user_id=user_id,
            chat_id=chat_id,
            event_type=event_type,
            status=status,
            priority=priority,
            expiration=expiration,
            button_done=button_done,
            from_=from_,
            to_=to_,
            task_text=task_text,
            source=source,
            payload=payload or None,
            created_at=created_at,
        )
        session.add(event)
    except Exception as e:
        # Логируем и не пробрасываем, чтобы не ломать основной поток
        logger.warning(f"record_task_event failed: {e}")


async def record_from_task(
    session: AsyncSession,
    *,
    task: Task,
    event_type: str,
    source: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
) -> None:
    """Синтаксический сахар: собрать поля из Task и записать событие."""
    await record_task_event(
        session,
        event_type=event_type,
        task_id=task.task_id,
        user_id=getattr(task, "user", None),
        chat_id=getattr(task, "chat_id", None),
        status=getattr(task, "status", None),
        priority=getattr(task, "priority", None),
        expiration=getattr(task, "expiration", None),
        from_=getattr(task, "from_", None),
        to_=getattr(task, "to_", None),
        task_text=getattr(task, "task", None),
        source=source,
        payload=payload,
        created_at=getattr(task, "created_at", None),
    )


def _metric_sql_path(name: str) -> Path:
    # Имя без расширения, только латинские буквы/цифры/подчёркивания/точки/дефисы
    safe = "".join(ch for ch in name if ch.isalnum() or ch in {"_", "-", "."})
    return Path("database/sql/metrics") / f"{safe}.sql"


async def run_metric_query(session: AsyncSession, name: str, params: Optional[Dict[str, Any]] = None):
    """Выполнить SQL из database/sql/metrics/<name>.sql с параметрами.

    Возвращает список dict-строк (result.mappings()) или scalar, если одна колонка и одна строка.
    Если файла нет — возвращает None.
    """
    # Попытка ORM-диспетчера для известных метрик
    orm_dispatch = {
        "admin_stub_1": _metric_admin_stub_1,
        "admin_stub_2": _metric_admin_stub_2,
        "admin_stub_3": _metric_admin_stub_3,
        "admin_stub_4": _metric_admin_stub_4,
        "admin_stub_5": _metric_admin_stub_5,
    }
    if name in orm_dispatch:
        try:
            utm_label = None
            chat_id = None
            if params:
                utm_label = params.get("utm_label")
                chat_id = params.get("chat_id")
            return await orm_dispatch[name](session, utm_label=utm_label, chat_id=chat_id)
        except Exception:
            # Важно видеть, почему упала ORM-метрика: логируем стек и имя стаба
            logger.error(
                "ORM metric '%s' execution failed, fallback to SQL",
                name,
                exc_info=True,
            )
            # Не пытаемся выполнять устаревший SQL-стаб для admin_stub_*,
            # чтобы не получать ошибки по старой схеме и не «ронять» транзакцию.
            try:
                await session.rollback()
            except Exception:
                logger.warning("Rollback after ORM metric '%s' failure also failed", name)
            return None

    path = _metric_sql_path(name)
    if not path.exists():
        return None
    try:
        sql = path.read_text(encoding="utf-8")
    except Exception:
        logger.error("Failed to read SQL file for metric", exc_info=False)
        return None

    # Безопасно пробрасываем только используемые параметры, чтобы избежать ошибок драйвера
    filtered_params: Dict[str, Any] = {}
    if params:
        try:
            import re
            # собираем все :param имена, игнорируем типовые касты ::
            names = set(m.group(1) for m in re.finditer(r"(?<!:):([a-zA-Z_][a-zA-Z0-9_]*)", sql))
            filtered_params = {k: v for k, v in params.items() if k in names}
        except Exception:
            filtered_params = {}

    try:
        logger.info(f"filtered_params   {filtered_params}")
        res = await session.execute(text(sql), filtered_params)
        logger.info(f"res  {res}")
        rows = res.mappings().all()
        logger.info(f"rows   {rows}")
        # Упростим, если один row и одна колонка
        if len(rows) == 1 and len(rows[0].keys()) == 1:
            return list(rows[0].values())[0]
        return rows
    except Exception:
        logger.error("Metric SQL execution failed", exc_info=False)
        return None


def format_metric_result(action: str, result: Any, max_rows: int = 10) -> str:
    """Сформатировать ответ для Telegram.

    - Если одно число/строка — выводим компактно
    - Если список мэппингов — показываем до max_rows строк ключ=значение
    """
    try:
        if result is None:
            return f"<b>{action}</b>: (no data)"
        if isinstance(result, (int, float, str)):
            return f"<b>{action}</b>: {result}"
        # Список строк как Mapping/Row
        lines: list[str] = []
        try:
            iterable = list(result)[:max_rows]
        except Exception:
            iterable = []
        for i, row in enumerate(iterable, start=1):
            try:
                items = row.items() if hasattr(row, "items") else list(getattr(row, "_mapping", {} ).items())
                parts = [f"{k}={v}" for k, v in items]
                lines.append(f"{i}. " + ", ".join(parts))
            except Exception:
                lines.append(str(row))
        if not lines:
            return f"<b>{action}</b>: (empty)"
        return "<b>" + action + "</b>\n" + "\n".join(lines)
    except Exception as e:
        logger.warning(f"format_metric_result error: {e}")
        return f"<b>{action}</b>: (format error)"




# ---------------------------
# ORM implementation: admin_stub_1
# ---------------------------
async def _metric_admin_stub_1(
    session: AsyncSession,
    utm_label: Optional[str] = None,
    chat_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Эквивалент admin_stub_1.sql на SQLAlchemy ORM.

    Ключи результата:
    - pct_chats_3_plus: доля чатов, где было ≥3 активных пользователей
      (уникальные пользователи из `users_group` на чат).
    - avg_hours_to_first_usage: среднее время (в часах) от добавления бота в чат
      до первого запроса от другого участника (`time_first_usage - time_start`).
    - active_3d_pct / active_7d_pct / active_14d_pct: доля участников,
      взаимодействовавших с ботом за первые 3/7/14 дней с момента старта групп,
      от суммарного `members_count` по таким группам.
    - groups_retention_1d_pct / 3d / 7d / 14d: доля групп, в которых
      длительность активности (`time_last_activity - time_start`) не меньше
      1/3/7/14 дней.
    - none_activity_after_start_pct: доля групп без активности после старта
      (`time_last_activity IS NULL`) среди групп с `time_start`.
    - registered_over_all_users_pct: доля зарегистрированных пользователей
      (`users_reg`) среди всех активных пользователей (`users_group`).
    - avg_unregistered_users_per_chat: среднее число незарегистрированных
      активных пользователей (нет записи в `users_reg`) на один чат.
    """
    # members(cte): per chat, count(distinct users)
    members_stmt = (
        select(
            Group.tg_chat_id.label("tg_chat_id"),
            func.count(func.distinct(User_group.tg_user_id)).label("members_cnt"),
        )
        .select_from(Group)
        .join(User_group, User_group.chat_id == Group.tg_chat_id, isouter=True)
    )
    members_stmt = _apply_utm_filter_on_group(members_stmt, utm_label, chat_id)
    members_subq = members_stmt.group_by(Group.tg_chat_id).subquery()

    # pct_3_plus
    members_rows = (await session.execute(select(members_subq.c.members_cnt))).scalars().all()
    total_chats = len(members_rows)
    chats_3_plus = sum(1 for v in members_rows if (v or 0) >= 3)
    if total_chats == 0:
        pct_chats_3_plus = 0.0
    else:
        pct_chats_3_plus = round(100.0 * chats_3_plus / total_chats, 2)

    # avg_seconds_to_first_usage: теперь храним в Group.time_first_usage
    # Если time_first_usage отсутствует (NULL) — считаем вклад 0.
    avg_first_usage_q = (
        select(
        func.round(
            cast(
                func.avg(
                    func.extract("epoch", Group.time_first_usage - Group.time_start)
                ),
                Numeric,
            ),
            2,
        )
        )
        .select_from(Group)
        .where(
        Group.time_start.is_not(None),
        Group.time_first_usage.is_not(None),
    )
    )
    avg_first_usage_q = _apply_utm_filter_on_group(avg_first_usage_q, utm_label, chat_id)
    avg_seconds_to_first_usage = (await session.execute(avg_first_usage_q)).scalar() or 0
    avg_hours_to_first_usage = round(float(avg_seconds_to_first_usage) / 3600.0, 2)

    # active users pct via users_group vs members_count within 3/7/14 days since group start
    per_group_stmt = (
        select(
            Group.tg_chat_id.label("tg_chat_id"),
            Group.members_count.label("members_cnt"),
            Group.time_start.label("time_start"),
            func.sum(
                case(
                    (
                        (User_group.time_last_activity >= Group.time_start)
                        & (
                            User_group.time_last_activity
                            < (Group.time_start + func.make_interval(0, 0, 0, 3))
                        ),
                        1,
                    ),
                    else_=0,
                )
            ).label("active_3d"),
            func.sum(
                case(
                    (
                        (User_group.time_last_activity >= Group.time_start)
                        & (
                            User_group.time_last_activity
                            < (Group.time_start + func.make_interval(0, 0, 0, 7))
                        ),
                        1,
                    ),
                    else_=0,
                )
            ).label("active_7d"),
            func.sum(
                case(
                    (
                        (User_group.time_last_activity >= Group.time_start)
                        & (
                            User_group.time_last_activity
                            < (Group.time_start + func.make_interval(0, 0, 0, 14))
                        ),
                        1,
                    ),
                    else_=0,
                )
            ).label("active_14d"),
        )
        .select_from(Group)
        .join(User_group, User_group.chat_id == Group.tg_chat_id, isouter=True)
        .where(Group.time_start.is_not(None))
    )
    per_group_stmt = _apply_utm_filter_on_group(per_group_stmt, utm_label, chat_id)
    per_group_sq = per_group_stmt.group_by(
        Group.tg_chat_id, Group.members_count, Group.time_start
    ).subquery()

    totals_row = (
        await session.execute(
            select(
                func.coalesce(func.sum(per_group_sq.c.members_cnt), 0),
                func.coalesce(func.sum(per_group_sq.c.active_3d), 0),
                func.coalesce(func.sum(per_group_sq.c.active_7d), 0),
                func.coalesce(func.sum(per_group_sq.c.active_14d), 0),
            ).select_from(per_group_sq)
        )
    ).one_or_none()

    if totals_row is None:
        members_sum = active_3d_sum = active_7d_sum = active_14d_sum = 0
    else:
        members_sum, active_3d_sum, active_7d_sum, active_14d_sum = [int(v or 0) for v in totals_row]

    def _pct(num: int, den: int) -> float:
        if (den or 0) <= 0:
            return 0.0
        return round(100.0 * float(num) / float(den), 2)

    active_3d_pct = _pct(active_3d_sum, members_sum)
    active_7d_pct = _pct(active_7d_sum, members_sum)
    active_14d_pct = _pct(active_14d_sum, members_sum)

    # Group retention: процент групп с длительностью активности 1/3/7/14 дней
    retention_stmt = (
            select(
                func.count().label("base_total"),
                func.sum(
                    case(
                        (
                            Group.time_last_activity.is_not(None)
                            & (
                                Group.time_last_activity
                                >= (Group.time_start + func.make_interval(0, 0, 0, 1))
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("retained_1h"),
                func.sum(
                    case(
                        (
                            Group.time_last_activity.is_not(None)
                            & (
                                Group.time_last_activity
                                >= (Group.time_start + func.make_interval(0, 0, 0, 3))
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("retained_3d"),
                func.sum(
                    case(
                        (
                            Group.time_last_activity.is_not(None)
                            & (
                                Group.time_last_activity
                                >= (Group.time_start + func.make_interval(0, 0, 0, 7))
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("retained_7d"),
                func.sum(
                    case(
                        (
                            Group.time_last_activity.is_not(None)
                            & (
                                Group.time_last_activity
                                >= (Group.time_start + func.make_interval(0, 0, 0, 14))
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("retained_14d"),
                func.sum(
                    case(
                        (
                            (Group.time_last_activity.is_(None)),
                            1,
                        ),
                        else_=0,
                    )
                ).label("none_activity"),
        )
        .select_from(Group)
        .where(
                Group.time_start.is_not(None)
                # При желании можно исключить пустые группы:
                # , Group.members_count > 0
            )
        )
    retention_stmt = _apply_utm_filter_on_group(retention_stmt, utm_label, chat_id)
    retention_row = (await session.execute(retention_stmt)).one_or_none()

    base_total = int((retention_row or (0, 0, 0, 0, 0, 0))[0] or 0)
    retained_1d = int((retention_row or (0, 0, 0, 0, 0, 0))[1] or 0)
    retained_3d = int((retention_row or (0, 0, 0, 0, 0, 0))[2] or 0)
    retained_7d = int((retention_row or (0, 0, 0, 0, 0, 0))[3] or 0)
    retained_14d = int((retention_row or (0, 0, 0, 0, 0, 0))[4] or 0)
    none_activity = int((retention_row or (0, 0, 0, 0, 0, 0))[5] or 0)

    groups_retention_1d_pct = _pct(retained_1d, base_total)
    groups_retention_3d_pct = _pct(retained_3d, base_total)
    groups_retention_7d_pct = _pct(retained_7d, base_total)
    groups_retention_14d_pct = _pct(retained_14d, base_total)
    none_activity_pct = _pct(none_activity, base_total)

    # Доля зарегистрированных пользователей среди всех пользователей
    try:
        registered_q = select(func.count(func.distinct(User_reg.tg_user_id))).select_from(
            User_reg
        )
        # Привязываем зарегистрированных пользователей к utm-источнику, если он задан
        if utm_label != UTM_LABEL_ALL:
            registered_q = registered_q.join(
                User_new, User_new.tg_user_id == User_reg.tg_user_id
            )
            if utm_label is None:
                registered_q = registered_q.where(User_new.source_label.is_(None))
            else:
                registered_q = registered_q.where(User_new.source_label == utm_label)
        registered_total = (await session.execute(registered_q)).scalar() or 0

        all_users_q = select(
            func.count(func.distinct(User_group.tg_user_id))
        ).select_from(User_group)
        # Привязываем всех активных пользователей к utm-группам через Group.first_user
        all_users_q = _apply_utm_filter_on_user_group(all_users_q, utm_label, chat_id)
        all_users_total = (await session.execute(all_users_q)).scalar() or 0
        registered_over_all_users_pct = _pct(int(registered_total), int(all_users_total))
    except Exception:
        registered_over_all_users_pct = 0.0

    # Среднее число незарегистрированных активных пользователей на чат.
    #
    # База — все группы (Group), чтобы чаты без незарегистрированных активных
    # пользователей давали вклад 0.
    # "Активным" считаем пользователя, имеющего запись в users_group.
    # "Незарегистрированным" считаем пользователя, отсутствующего в users_reg.
    #
    # Логика:
    #   per_chat_unreg_stmt: для каждого чата считаем количество уникальных
    #   пользователей из users_group, для которых нет записи в users_reg.
    #   Затем усредняем этот счётчик по чатам.
    per_chat_unreg_stmt = (
        select(
            Group.tg_chat_id.label("chat_id"),
            func.count(
                func.distinct(
                    case(
                        (User_reg.tg_user_id.is_(None), User_group.tg_user_id),
                        else_=None,
                    )
                )
            ).label("unreg_active_cnt"),
        )
        .select_from(Group)
        .join(User_group, User_group.chat_id == Group.tg_chat_id, isouter=True)
        .join(User_reg, User_reg.tg_user_id == User_group.tg_user_id, isouter=True)
    )
    per_chat_unreg_stmt = _apply_utm_filter_on_group(per_chat_unreg_stmt, utm_label, chat_id)
    per_chat_unreg_sq = per_chat_unreg_stmt.group_by(Group.tg_chat_id).subquery()

    avg_unregistered_users_per_chat = (
        await session.execute(
            select(
                func.round(
                    cast(func.avg(per_chat_unreg_sq.c.unreg_active_cnt), Numeric),
                    2,
                )
            ).select_from(per_chat_unreg_sq)
        )
    ).scalar() or 0.0

    return [
        {
            # Проценты
            "pct_chats_3_plus": pct_chats_3_plus,
            "avg_hours_to_first_usage": avg_hours_to_first_usage,
            "active_3d_pct": active_3d_pct,
            "active_7d_pct": active_7d_pct,
            "active_14d_pct": active_14d_pct,
            "groups_retention_1d_pct": groups_retention_1d_pct,
            "groups_retention_3d_pct": groups_retention_3d_pct,
            "groups_retention_7d_pct": groups_retention_7d_pct,
            "groups_retention_14d_pct": groups_retention_14d_pct,
            "none_activity_after_start_pct": none_activity_pct,
            "registered_over_all_users_pct": registered_over_all_users_pct,
            "avg_unregistered_users_per_chat": avg_unregistered_users_per_chat,
            # Абсолютные значения (чаты)
            "chats_3_plus_cnt": chats_3_plus,
            "total_chats_cnt": total_chats,
            "none_activity_cnt": none_activity,
            "base_total_cnt": base_total,
            "retained_1d_cnt": retained_1d,
            "retained_3d_cnt": retained_3d,
            "retained_7d_cnt": retained_7d,
            "retained_14d_cnt": retained_14d,
            # Абсолютные значения (пользователи)
            "registered_users_cnt": int(registered_total),
            "all_users_cnt": int(all_users_total),
            "active_3d_cnt": active_3d_sum,
            "active_7d_cnt": active_7d_sum,
            "active_14d_cnt": active_14d_sum,
            "members_sum": members_sum,
        }
    ]


# ---------------------------
# ORM implementation: admin_stub_2
# ---------------------------
async def _metric_admin_stub_2(
    session: AsyncSession,
    utm_label: Optional[str] = None,
    chat_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Эквивалент admin_stub_2.sql: доли и средние по голосовым/созданным.

    Ключи результата:
    - voice_tasks_share_pct: доля задач, созданных «из голоса».
      Отношение: (число событий `created` с payload.from_voice=true)
      / (общее число событий `created`).
    - avg_voice_duration_hours: средняя длительность голосовых (часы) по
      событиям `voice_received` из payload.duration (секунды → часы).
    - voice_to_task_without_clarify_pct: доля голосовых, превратившихся в
      задачи без уточнения. Отношение:
      (число `created` с from_voice=true и clarify_needed=false)
      / (общее число `voice_received`).
    """
    # voice_total, avg_voice_duration_sec (секунды)
    duration_text = TaskMetricEvent.payload.op("->>")("duration")
    duration_numeric = cast(duration_text, Numeric)
    voice_q = select(
        func.count().label("voice_total"),
        func.round(func.avg(func.coalesce(duration_numeric, 0)), 2).label(
            "avg_voice_duration_sec"
        ),
    ).where(TaskMetricEvent.event_type == "voice_received")
    voice_q = _apply_utm_filter_on_task_events(voice_q, utm_label, chat_id)
    voice_total, avg_voice_duration_sec = (
        await session.execute(voice_q)
    ).one_or_none() or (0, None)
    voice_total = int(voice_total or 0)

    # Теперь возвращаем среднюю длительность голосовых в секундах (без перевода в часы).
    if avg_voice_duration_sec is not None:
        avg_voice_duration_value = round(float(avg_voice_duration_sec or 0), 2)
    else:
        avg_voice_duration_value = 0.0

    # created totals
    created_all_q = select(func.count()).where(TaskMetricEvent.event_type == "created")
    created_all_q = _apply_utm_filter_on_task_events(created_all_q, utm_label, chat_id)
    created_total = (await session.execute(created_all_q)).scalar() or 0

    from_voice_text = TaskMetricEvent.payload.op("->>")("from_voice")
    clarify_needed_text = TaskMetricEvent.payload.op("->>")("clarify_needed")
    from_voice_bool = cast(from_voice_text, Boolean)
    clarify_needed_bool = cast(clarify_needed_text, Boolean)

    created_voice_q = select(func.count()).where(
        TaskMetricEvent.event_type == "created",
        func.coalesce(from_voice_bool, False) == True,
    )
    created_voice_q = _apply_utm_filter_on_task_events(created_voice_q, utm_label, chat_id)
    created_voice_total = (await session.execute(created_voice_q)).scalar() or 0

    created_voice_no_clarify_q = select(func.count()).where(
        TaskMetricEvent.event_type == "created",
        func.coalesce(from_voice_bool, False) == True,
        func.coalesce(clarify_needed_bool, False) == False,
    )
    created_voice_no_clarify_q = _apply_utm_filter_on_task_events(
        created_voice_no_clarify_q, utm_label, chat_id
    )
    created_voice_no_clarify_total = (await session.execute(created_voice_no_clarify_q)).scalar() or 0

    # percentages
    def pct(num: int, den: int) -> float:
        if (den or 0) <= 0:
            return 0.0
        return round(100.0 * float(num) / float(den), 2)

    voice_tasks_share_pct = pct(created_voice_total, created_total)
    voice_to_task_without_clarify_pct = pct(created_voice_no_clarify_total, voice_total)

    return [
        {
            # Проценты
            "voice_tasks_share_pct": voice_tasks_share_pct,
            "avg_voice_duration_hours": avg_voice_duration_value,
            "voice_to_task_without_clarify_pct": voice_to_task_without_clarify_pct,
            # Абсолютные значения
            "voice_total_cnt": voice_total,
            "created_total_cnt": int(created_total),
            "created_voice_cnt": int(created_voice_total),
            "created_voice_no_clarify_cnt": int(created_voice_no_clarify_total),
        }
    ]


# ---------------------------
# ORM implementation: admin_stub_3
# ---------------------------
async def _metric_admin_stub_3(
    session: AsyncSession,
    utm_label: Optional[str] = None,
    chat_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Эквивалент admin_stub_3.sql: усреднения, ретеншн, длительности.

    Ключи результата:
    - avg_users_per_chat: среднее число активных пользователей на чат
      (уникальные из `users_group`, ограниченные `members_count`).
    - avg_tasks_per_day: среднее число активных задач на чат в день
      (по событиям `TaskMetricEvent` со статусом `active`).
    - avg_tasks_per_week: среднее число активных задач на чат в неделю.
    - r1d_pct / r7d_pct / r14d_pct: доля записей `users_group`, где
      длительность активности пользователя (coalesce(time_last_activity, created_at)
      - created_at) не меньше 1/7/14 дней.
    - avg_requests_to_create_task: среднее число событий по `task_id`
      среди задач, у которых есть хотя бы одно событие со статусом `active`.
    - avg_hours_to_create_including_immediate: среднее время (в часах) от первого
      `created & pending` до первого `clarify & active`, с учётом задач,
      созданных мгновенно (`created & active`, длительность 0).
    - avg_hours_to_create_excluding_immediate: то же, но без мгновенных задач.
    - avg_overdue_hours_per_chat: среднее время просрочки задач (в часах),
      усреднённое по чатам (по фактическому превышению дедлайна минус 2 дня).
    """
    # logger.info("metric3: start")
    # avg_users_per_chat: среднее число активных пользователей на чат.
    # Базой берём все чаты из Group, чтобы чаты без активности давали 0.
    # Актив на чат — число уникальных пользователей из users_group, ограниченное members_count на случай рассинхронизации.
    per_chat_active_stmt = (
        select(
            Group.tg_chat_id.label("chat_id"),
            func.least(
                func.count(func.distinct(User_group.tg_user_id)),
                func.coalesce(Group.members_count, 0),
            ).label("active_cnt"),
        )
        .select_from(Group)
        .join(User_group, User_group.chat_id == Group.tg_chat_id, isouter=True)
    )
    per_chat_active_stmt = _apply_utm_filter_on_group(per_chat_active_stmt, utm_label, chat_id)
    per_chat_active_sq = (
        per_chat_active_stmt.group_by(Group.tg_chat_id, Group.members_count).subquery()
    )
    try:
        avg_users_per_chat = (
            await session.execute(
                select(func.round(cast(func.avg(per_chat_active_sq.c.active_cnt), Numeric), 2)).select_from(per_chat_active_sq)
            )
        ).scalar()
    except Exception:
        raise
    # logger.info(f"metric3: avg_users_per_chat={avg_users_per_chat}")

    # avg tasks per day: среднее число активных задач на чат в день.
    # Считаем количество событий со статусом "active" по каждому (chat_id, day),
    # затем усредняем cnt по всем таким парам.
    day_trunc = func.date_trunc("day", TaskMetricEvent.created_at)
    per_day_stmt = (
        select(
            day_trunc.label("d"),
            TaskMetricEvent.chat_id.label("chat_id"),
            func.count().label("cnt"),
        ).where(TaskMetricEvent.status == "active")
    )
    per_day_stmt = _apply_utm_filter_on_task_events(per_day_stmt, utm_label, chat_id)
    per_day_sq = per_day_stmt.group_by(day_trunc, TaskMetricEvent.chat_id).subquery()
    # logger.info("metric3: per_day_sq prepared")
    try:
        avg_tasks_per_day = (
            await session.execute(
                select(
                    func.round(
                        cast(func.avg(per_day_sq.c.cnt), Numeric),
                        2,
                    )
                ).select_from(per_day_sq)
            )
        ).scalar()
    except Exception:
        # logger.error("metric3: avg_tasks_per_day failed", exc_info=True)
        raise
    # logger.info(f"metric3: avg_tasks_per_day={avg_tasks_per_day}")

    # avg tasks per week: среднее число активных задач на чат в неделю.
    # Аналогично дневной метрике, но с агрегацией по неделям.
    week_trunc = func.date_trunc("week", TaskMetricEvent.created_at)
    per_week_stmt = (
        select(
            week_trunc.label("w"),
            TaskMetricEvent.chat_id.label("chat_id"),
            func.count().label("cnt"),
        ).where(TaskMetricEvent.status == "active")
    )
    per_week_stmt = _apply_utm_filter_on_task_events(per_week_stmt, utm_label, chat_id)
    per_week_sq = per_week_stmt.group_by(week_trunc, TaskMetricEvent.chat_id).subquery()
    # logger.info("metric3: per_week_sq prepared")
    try:
        avg_tasks_per_week = (
            await session.execute(
                select(
                    func.round(
                        cast(func.avg(per_week_sq.c.cnt), Numeric),
                        2,
                    )
                ).select_from(per_week_sq)
            )
        ).scalar()
    except Exception:
        # logger.error("metric3: avg_tasks_per_week failed", exc_info=True)
        raise
    # logger.info(f"metric3: avg_tasks_per_week={avg_tasks_per_week}")

    # retention пользователей за 1/7/14 дней по User_group
    # База: все записи users_group (считаем все записи, пользователи не дедуплицируются)
    retention_stmt = select(
                func.count().label("base_total"),
                func.sum(
                    case(
                        (
                    (
                        func.coalesce(
                            User_group.time_last_activity, User_group.created_at
                        )
                        - User_group.created_at
                    )
                            >= func.make_interval(0, 0, 0, 1),
                            1,
                        ),
                        else_=0,
                    )
                ).label("r1d_cnt"),
                func.sum(
                    case(
                        (
                    (
                        func.coalesce(
                            User_group.time_last_activity, User_group.created_at
                        )
                        - User_group.created_at
                    )
                            >= func.make_interval(0, 0, 0, 7),
                            1,
                        ),
                        else_=0,
                    )
                ).label("r7d_cnt"),
                func.sum(
                    case(
                        (
                    (
                        func.coalesce(
                            User_group.time_last_activity, User_group.created_at
                        )
                        - User_group.created_at
                    )
                            >= func.make_interval(0, 0, 0, 14),
                            1,
                        ),
                        else_=0,
                    )
                ).label("r14d_cnt"),
            ).select_from(User_group)
    retention_stmt = _apply_utm_filter_on_user_group(retention_stmt, utm_label, chat_id)
    retention_row = (await session.execute(retention_stmt)).one_or_none()

    base_total = int((retention_row or (0, 0, 0, 0))[0] or 0)
    r1d_cnt = int((retention_row or (0, 0, 0, 0))[1] or 0)
    r7d_cnt = int((retention_row or (0, 0, 0, 0))[2] or 0)
    r14d_cnt = int((retention_row or (0, 0, 0, 0))[3] or 0)

    def _pct(num: int, den: int) -> float:
        if (den or 0) <= 0:
            return 0.0
        return round(100.0 * float(num) / float(den), 2)

    r1d_pct = _pct(r1d_cnt, base_total)
    r7d_pct = _pct(r7d_cnt, base_total)
    r14d_pct = _pct(r14d_cnt, base_total)

    # avg_requests_to_create_task: среднее число запросов до успешного создания
    # Логика: берём все task_id, у которых есть хотя бы одна запись со status='active'
    # Затем для каждого такого task_id считаем общее число записей и усредняем
    created_tasks_stmt = (
        select(TaskMetricEvent.task_id)
        .where(
            TaskMetricEvent.task_id.is_not(None),
            TaskMetricEvent.status == "active",
        )
    )
    created_tasks_stmt = _apply_utm_filter_on_task_events(created_tasks_stmt, utm_label, chat_id)
    created_tasks_sq = created_tasks_stmt.group_by(TaskMetricEvent.task_id).subquery()

    per_task_counts_stmt = select(
            TaskMetricEvent.task_id.label("task_id"),
            func.count().label("req_cnt"),
    ).where(TaskMetricEvent.task_id.is_not(None))
    per_task_counts_stmt = _apply_utm_filter_on_task_events(
        per_task_counts_stmt, utm_label, chat_id
        )
    per_task_counts_sq = (
        per_task_counts_stmt.group_by(TaskMetricEvent.task_id).subquery()
    )
    try:
        avg_requests_to_create_task = (
            await session.execute(
                select(
                    func.round(
                        cast(func.avg(per_task_counts_sq.c.req_cnt), Numeric),
                        2,
                    )
                ).select_from(
                    per_task_counts_sq.join(
                        created_tasks_sq,
                        created_tasks_sq.c.task_id == per_task_counts_sq.c.task_id,
                    )
                )
            )
        ).scalar()
    except Exception:
        raise

    # avg_seconds_to_create: среднее время создания задач
    # Старт: event_type='created' AND status='pending' (берём created_at)
    # Финиш: event_type='clarify' AND status='active' (берём created_at)
    # Мгновенно созданные: event_type='created' AND status='active' → длительность 0
    created_pending_stmt = (
        select(
            TaskMetricEvent.task_id.label("task_id"),
            func.min(TaskMetricEvent.created_at).label("start_time"),
        )
        .where(
            TaskMetricEvent.task_id.is_not(None),
            TaskMetricEvent.event_type == "created",
            TaskMetricEvent.status == "pending",
        )
    )
    created_pending_stmt = _apply_utm_filter_on_task_events(
        created_pending_stmt, utm_label, chat_id
    )
    created_pending_sq = created_pending_stmt.group_by(
        TaskMetricEvent.task_id
    ).subquery()

    clarify_active_stmt = (
        select(
            TaskMetricEvent.task_id.label("task_id"),
            func.min(TaskMetricEvent.created_at).label("end_time"),
        )
        .where(
            TaskMetricEvent.task_id.is_not(None),
            TaskMetricEvent.event_type == "clarify",
            TaskMetricEvent.status == "active",
        )
    )
    clarify_active_stmt = _apply_utm_filter_on_task_events(
        clarify_active_stmt, utm_label, chat_id
    )
    clarify_active_sq = clarify_active_stmt.group_by(
        TaskMetricEvent.task_id
    ).subquery()
    durations_sq = (
        select(
            created_pending_sq.c.task_id.label("task_id"),
            func.extract("epoch", clarify_active_sq.c.end_time - created_pending_sq.c.start_time).label(
                "dur_sec"
            ),
        )
        .select_from(created_pending_sq.join(clarify_active_sq, created_pending_sq.c.task_id == clarify_active_sq.c.task_id))
        .subquery()
    )

    # Агрегаты по длительностям (только задачи, которые прошли pending → active через clarify)
    try:
        sum_and_count_row = (
            await session.execute(
                select(
                    func.coalesce(func.sum(durations_sq.c.dur_sec), 0).label("sum_sec"),
                    func.count().label("cnt"),
                ).select_from(durations_sq)
            )
        ).one_or_none()
    except Exception:
        raise
    sum_sec = float((sum_and_count_row or (0, 0))[0] or 0)
    cnt_durations = int((sum_and_count_row or (0, 0))[1] or 0)

    # Кол-во задач, созданных мгновенно (нет pending/clarify пути), длительность 0
    instant_stmt = select(func.distinct(TaskMetricEvent.task_id).label("task_id")).where(
            TaskMetricEvent.task_id.is_not(None),
            TaskMetricEvent.event_type == "created",
            TaskMetricEvent.status == "active",
        )
    instant_stmt = _apply_utm_filter_on_task_events(instant_stmt, utm_label, chat_id)
    instant_sq = instant_stmt.subquery()
    try:
        instant_only_cnt = (
            await session.execute(
                select(func.count())
                .select_from(instant_sq.outerjoin(durations_sq, durations_sq.c.task_id == instant_sq.c.task_id))
                .where(durations_sq.c.task_id.is_(None))
            )
        ).scalar() or 0
    except Exception:
        raise

    total_with_instant = cnt_durations + int(instant_only_cnt)
    if total_with_instant > 0:
        avg_seconds_to_create_including_immediate = round(sum_sec / float(total_with_instant), 2)
    else:
        avg_seconds_to_create_including_immediate = 0.0

    if cnt_durations > 0:
        avg_seconds_to_create_excluding_immediate = round(sum_sec / float(cnt_durations), 2)
    else:
        avg_seconds_to_create_excluding_immediate = 0.0

    # Среднее время просрочки задачи, усреднённое по чатам.
    # Для каждой просроченной задачи считаем:
    #   lateness = max(0, now() - expiration - 2 дня)
    # (2 дня вычитаем, чтобы частично компенсировать выходные).
    # Затем:
    #   1) по каждому чату усредняем lateness по его просроченным задачам;
    #   2) усредняем получившиеся значения по чатам.
    from datetime import timedelta

    now_expr = func.now()
    # Интервал в 2 дня как make_interval(0,0,0,2) для согласованности с остальными местами.
    two_days_interval = func.make_interval(0, 0, 0, 2)

    lateness_interval = now_expr - Task.expiration - two_days_interval
    # lateness_sec = max(0, extract(epoch from lateness_interval))
    zero_interval = func.make_interval(0, 0, 0, 0)
    lateness_sec_expr = func.extract(
        "epoch",
        func.greatest(lateness_interval, zero_interval),
    )

    per_chat_overdue_stmt = (
        select(
            Task.chat_id.label("chat_id"),
            func.avg(lateness_sec_expr).label("avg_overdue_sec"),
        )
        .select_from(Task)
        .where(
            Task.expiration.is_not(None),
            now_expr > Task.expiration,
        )
    )
    per_chat_overdue_stmt = _apply_utm_filter_on_tasks(per_chat_overdue_stmt, utm_label, chat_id)
    per_chat_overdue_sq = per_chat_overdue_stmt.group_by(Task.chat_id).subquery()

    avg_overdue_seconds_per_chat = (
        await session.execute(
            select(
                func.round(
                    cast(func.avg(per_chat_overdue_sq.c.avg_overdue_sec), Numeric),
                    2,
                )
            ).select_from(per_chat_overdue_sq)
        )
    ).scalar() or 0.0

    # Переводим секундные метрики: avg_hours_to_create_* в минуты, просрочку — в часы
    avg_hours_to_create_including_immediate = round(
        float(avg_seconds_to_create_including_immediate or 0) / 60.0, 2
    )
    avg_hours_to_create_excluding_immediate = round(
        float(avg_seconds_to_create_excluding_immediate or 0) / 60.0, 2
    )
    avg_overdue_hours_per_chat = round(
        float(avg_overdue_seconds_per_chat or 0) / 3600.0, 2
    )


    result = [
        {
            "avg_users_per_chat": avg_users_per_chat,
            "avg_tasks_per_day": avg_tasks_per_day,
            "avg_tasks_per_week": avg_tasks_per_week,
            "r1d_pct": r1d_pct,
            "r7d_pct": r7d_pct,
            "r14d_pct": r14d_pct,
            "avg_requests_to_create_task": avg_requests_to_create_task,
            "avg_hours_to_create_including_immediate": avg_hours_to_create_including_immediate,
            "avg_hours_to_create_excluding_immediate": avg_hours_to_create_excluding_immediate,
            "avg_overdue_hours_per_chat": avg_overdue_hours_per_chat,
        }
    ]
    # logger.info(f"metric3: result={result}")
    return result


# ---------------------------
# ORM implementation: admin_stub_4
# ---------------------------
async def _metric_admin_stub_4(
    session: AsyncSession,
    utm_label: Optional[str] = None,
    chat_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Эквивалент admin_stub_4.sql: поведение уточнений и качество первичного заполнения.

    Ключи результата:
    - clarify_active_over_active_pct: доля задач, поставленных после уточнения
      (события `clarify & active`) среди всех активных задач (`status='active'`).
    - ignored_over_created_pending: доля задач со статусом `ignored` среди задач,
      созданных в статусе `pending` (`event_type='created'` & `status='pending'`).
    - created_without_deadline_pct: доля задач, у которых при создании не был
      задан дедлайн (`expiration IS NULL`).
    - created_without_assignee_pct: доля задач, у которых при создании не был
      корректно определён исполнитель (`to_ IS NULL` или `to_='undefined_user'`).
    - created_active_over_active_pct: доля задач, которые были поставлены сразу
      при создании (`created & active`), среди всех активных задач.
    """
    # Кол-во задач, поставленных после уточнения (clarify + active)
    clarify_active_q = select(func.count()).where(
                TaskMetricEvent.event_type == "clarify",
                TaskMetricEvent.status == "active",
            )
    clarify_active_q = _apply_utm_filter_on_task_events(clarify_active_q, utm_label, chat_id)
    clarify_active_cnt = (await session.execute(clarify_active_q)).scalar() or 0

    created_pending_q = select(func.count()).where(
                TaskMetricEvent.event_type == "created",
                TaskMetricEvent.status == "pending",
            )
    created_pending_q = _apply_utm_filter_on_task_events(created_pending_q, utm_label, chat_id)
    created_pending_cnt = (await session.execute(created_pending_q)).scalar() or 0

    # Базы сравнения: все поставленные задачи (status=active) и все проигнорированные (status=ignored)
    active_total_q = select(func.count()).where(TaskMetricEvent.status == "active")
    active_total_q = _apply_utm_filter_on_task_events(active_total_q, utm_label, chat_id)
    active_total_cnt = (await session.execute(active_total_q)).scalar() or 0

    ignored_total_q = select(func.count()).where(TaskMetricEvent.status == "ignored")
    ignored_total_q = _apply_utm_filter_on_task_events(ignored_total_q, utm_label, chat_id)
    ignored_total_cnt = (await session.execute(ignored_total_q)).scalar() or 0

    def pct(num: int, den: int) -> float:
        if (den or 0) <= 0:
            return 0.0
        return round(100 * float(num) / float(den), 2)

    clarify_active_over_active_pct = pct(int(clarify_active_cnt), int(active_total_cnt))
    clarify_active_over_ignored_and_clarify_active_pct = pct(int(ignored_total_cnt), int(created_pending_cnt))

    # Доля задач, где при создании сразу определены ответственный и дедлайн
    created_total_q = select(func.count()).where(
        TaskMetricEvent.event_type == "created"
    )
    created_total_q = _apply_utm_filter_on_task_events(created_total_q, utm_label, chat_id)
    created_total_cnt = (await session.execute(created_total_q)).scalar() or 0

    # Задачи без дедлайна при создании
    created_without_deadline_q = select(func.count()).where(
        TaskMetricEvent.event_type == "created",
        TaskMetricEvent.expiration.is_(None),
    )
    created_without_deadline_q = _apply_utm_filter_on_task_events(
        created_without_deadline_q, utm_label, chat_id
    )
    created_without_deadline_cnt = (
        await session.execute(created_without_deadline_q)
    ).scalar() or 0
    created_without_deadline_pct = pct(
        int(created_without_deadline_cnt), int(created_total_cnt)
    )

    # Задачи без корректно определённого ответственного при создании.
    # Когда адресат не определяется, в поле to_ пишется "undefined_user" или NULL.
    created_without_assignee_q = select(func.count()).where(
        TaskMetricEvent.event_type == "created",
        or_(
            TaskMetricEvent.to_.is_(None),
            TaskMetricEvent.to_ == "undefined_user",
        ),
    )
    created_without_assignee_q = _apply_utm_filter_on_task_events(
        created_without_assignee_q, utm_label, chat_id
    )
    created_without_assignee_cnt = (
        await session.execute(created_without_assignee_q)
    ).scalar() or 0
    created_without_assignee_pct = pct(
        int(created_without_assignee_cnt), int(created_total_cnt)
    )

    # Доля задач, поставленных сразу        
    created_active_q = select(func.count()).where(
                TaskMetricEvent.event_type == "created",
                TaskMetricEvent.status == "active",
            )
    created_active_q = _apply_utm_filter_on_task_events(created_active_q, utm_label, chat_id)
    created_active_cnt = (await session.execute(created_active_q)).scalar() or 0
    created_active_over_active_pct = pct(int(created_active_cnt), int(active_total_cnt))

    # Доля задач, по которым команда отреагировала на формулировку бота
    # (choice_confirm или choice_ignore) среди всех задач с выбором (любые choice_*).
    choice_total_q = select(func.count()).where(
        TaskMetricEvent.event_type.in_(
            [
                "choice_confirm",
                "choice_change",
                "choice_delete",
                "choice_ignore",
            ]
        )
    )
    choice_total_q = _apply_utm_filter_on_task_events(choice_total_q, utm_label, chat_id)
    choice_total_cnt = (await session.execute(choice_total_q)).scalar() or 0

    choice_confirm_or_ignore_q = select(func.count()).where(
        TaskMetricEvent.event_type.in_(["choice_confirm", "choice_ignore"])
    )
    choice_confirm_or_ignore_q = _apply_utm_filter_on_task_events(
        choice_confirm_or_ignore_q, utm_label, chat_id
    )
    choice_confirm_or_ignore_cnt = (
        await session.execute(choice_confirm_or_ignore_q)
    ).scalar() or 0
    choice_confirm_or_ignore_over_all_pct = pct(
        int(choice_confirm_or_ignore_cnt), int(choice_total_cnt)
    )

    return [
        {
            # Проценты
            "clarify_active_over_active_pct": clarify_active_over_active_pct,
            "ignored_over_created_pending": clarify_active_over_ignored_and_clarify_active_pct,
            "created_without_deadline_pct": created_without_deadline_pct,
            "created_without_assignee_pct": created_without_assignee_pct,
            "created_active_over_active_pct": created_active_over_active_pct,
            "choice_confirm_or_ignore_over_all_pct": choice_confirm_or_ignore_over_all_pct,
            # Абсолютные значения
            "clarify_active_cnt": int(clarify_active_cnt),
            "active_total_cnt": int(active_total_cnt),
            "ignored_cnt": int(ignored_total_cnt),
            "created_pending_cnt": int(created_pending_cnt),
            "created_total_cnt": int(created_total_cnt),
            "without_deadline_cnt": int(created_without_deadline_cnt),
            "without_assignee_cnt": int(created_without_assignee_cnt),
            "created_active_cnt": int(created_active_cnt),
            "choice_confirm_ignore_cnt": int(choice_confirm_or_ignore_cnt),
            "choice_total_cnt": int(choice_total_cnt),
        }
    ]


# ---------------------------
# ORM implementation: admin_stub_5
# ---------------------------
async def _metric_admin_stub_5(
    session: AsyncSession,
    utm_label: Optional[str] = None,
    chat_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Эквивалент admin_stub_5.sql: активность команд, эффективность трекинга и value-perception.

    Ключи результата:
    - chats_5_calls_3d_pct: доля чатов с возрастом ≥3 дней, в которых за последние
      3 дня было ≥5 активных задач (события `TaskMetricEvent` со статусом `active`).
    - active_cnt: общее количество активных задач (`Task.status = 'active'`).
    - done_cnt: общее количество закрытых задач (`Task.status = 'done'`).
    - done_over_active_added_bot_pct: отношение числа закрытых к активным задачам
      среди пользователей, которые добавили бота в чат (`Task.user = Group.first_user`).
    - done_over_active_executors_pct: отношение числа закрытых к активным задачам
      среди остальных исполнителей (пользователей, отличных от `Group.first_user`).
    - repeated_inviters_pct: доля пользователей, которые пригласили бота как минимум
      в две разные группы, среди всех пользователей-инициаторов (`Group.first_user`).
    """
    # Base chats with time_start не моложе 3 дней
    three_days_interval = func.make_interval(0, 0, 0, 3)
    now_expr = func.now()
    min_start_time = now_expr - three_days_interval

    chats_stmt = select(Group.tg_chat_id, Group.time_start).where(
        Group.time_start.is_not(None),
        Group.time_start <= min_start_time,
    )
    chats_stmt = _apply_utm_filter_on_group(chats_stmt, utm_label, chat_id)
    chats_rows = (await session.execute(chats_stmt)).all()
    base_total = len(chats_rows)

    # Counts of active events within last 3 days per chat
    # Строим запрос по событиям TaskMetricEvent со статусом "active"
    # за последние 3 дня (now - 3d .. now), по чатам с "возрастом" ≥ 3 дней.
    calls_stmt = (
        select(Group.tg_chat_id, func.count().label("cnt"))
        .select_from(Group)
        .join(TaskMetricEvent, TaskMetricEvent.chat_id == Group.tg_chat_id)
        .where(
            Group.time_start.is_not(None),
            Group.time_start <= min_start_time,
            TaskMetricEvent.created_at >= (now_expr - three_days_interval),
            TaskMetricEvent.created_at < now_expr,
            TaskMetricEvent.status == "active",
        )
    )
    calls_stmt = _apply_utm_filter_on_group(calls_stmt, utm_label, chat_id)
    calls_stmt = calls_stmt.group_by(Group.tg_chat_id)
    calls_counts = (await session.execute(calls_stmt)).all()
    counts_map: Dict[int, int] = {cid: int(cnt or 0) for cid, cnt in calls_counts}

    hits = 0
    for cid, _ts in chats_rows:
        if counts_map.get(cid, 0) >= 5:
            hits += 1
    
    if base_total == 0:
        chats_5_calls_3d_pct = 0.0
    else:
        chats_5_calls_3d_pct = round(100.0 * hits / base_total, 2)

    # active and done counts from tasks via SUM(CASE ...) to preserve NULL on empty
    active_stmt = select(func.sum(case((Task.status == "active", 1), else_=0)))
    active_stmt = _apply_utm_filter_on_tasks(active_stmt, utm_label, chat_id)
    active_cnt = (await session.execute(active_stmt)).scalar()

    done_stmt = select(func.sum(case((Task.status == "done", 1), else_=0)))
    done_stmt = _apply_utm_filter_on_tasks(done_stmt, utm_label, chat_id)
    done_cnt = (await session.execute(done_stmt)).scalar()

    # Конверсия "закрытых" в "активные" задачи, раздельно:
    # 1) среди тех, кто добавил бота (Group.first_user);
    # 2) среди исполнителей (всех остальных пользователей).
    #
    # Определения:
    # - "добавил бота" — пользователь с tg_user_id == Group.first_user,
    #   создающий задачи (Task.user == Group.first_user).
    # - "исполнители" — все остальные пользователи (Task.user != Group.first_user
    #   или first_user IS NULL).
    seg_stmt = select(
        func.sum(
            case(
                (
                    (Task.status == "active") & (Task.user == Group.first_user),
                    1,
                ),
                else_=0,
            )
        ).label("active_added_bot"),
        func.sum(
            case(
                (
                    (Task.status == "done") & (Task.user == Group.first_user),
                    1,
                ),
                else_=0,
            )
        ).label("done_added_bot"),
        func.sum(
            case(
                (
                    (Task.status == "active")
                    & (
                        (Group.first_user.is_(None))
                        | (Task.user != Group.first_user)
                    ),
                    1,
                ),
                else_=0,
            )
        ).label("active_executors"),
        func.sum(
            case(
                (
                    (Task.status == "done")
                    & (
                        (Group.first_user.is_(None))
                        | (Task.user != Group.first_user)
                    ),
                    1,
                ),
                else_=0,
            )
        ).label("done_executors"),
    ).select_from(Task)
    seg_stmt = _apply_utm_filter_on_tasks(seg_stmt, utm_label, chat_id)
    seg_row = (await session.execute(seg_stmt)).one_or_none()

    if seg_row is None:
        active_added_bot = done_added_bot = active_executors = done_executors = 0
    else:
        active_added_bot = int(seg_row.active_added_bot or 0)
        done_added_bot = int(seg_row.done_added_bot or 0)
        active_executors = int(seg_row.active_executors or 0)
        done_executors = int(seg_row.done_executors or 0)

    def _ratio(done: int, active: int) -> float:
        if (active or 0) <= 0:
            return 0.0
        return round(100.0 * float(done) / float(active), 2)

    done_over_active_added_bot_pct = _ratio(done_added_bot, active_added_bot)
    done_over_active_executors_pct = _ratio(done_executors, active_executors)

    # Повторные приглашения бота в новые группы пользователями — признак value-perception.
    # Считаем долю пользователей, которые добавили бота как минимум в две разные группы,
    # среди всех пользователей, которые когда-либо добавляли бота (distinct Group.first_user).
    base_first_users_stmt = (
        select(func.count(func.distinct(Group.first_user)))
        .select_from(Group)
        .where(Group.first_user.is_not(None))
    )
    base_first_users_stmt = _apply_utm_filter_on_group(base_first_users_stmt, utm_label, chat_id)
    base_first_users_cnt = (await session.execute(base_first_users_stmt)).scalar() or 0

    per_user_groups_stmt = (
        select(
            Group.first_user.label("first_user"),
            func.count(Group.tg_chat_id).label("groups_cnt"),
        )
        .select_from(Group)
        .where(Group.first_user.is_not(None))
    )
    per_user_groups_stmt = _apply_utm_filter_on_group(per_user_groups_stmt, utm_label, chat_id)
    per_user_groups_sq = (
        per_user_groups_stmt.group_by(Group.first_user).subquery()
    )

    repeated_inviters_cnt = (
        await session.execute(
            select(func.count()).select_from(per_user_groups_sq).where(
                per_user_groups_sq.c.groups_cnt >= 2
            )
        )
    ).scalar() or 0

    if base_first_users_cnt > 0:
        repeated_inviters_pct = round(
            100.0 * float(repeated_inviters_cnt) / float(base_first_users_cnt), 2
        )
    else:
        repeated_inviters_pct = 0.0

    return [
        {
            # Проценты
            "chats_5_calls_3d_pct": chats_5_calls_3d_pct,
            "done_over_active_added_bot_pct": done_over_active_added_bot_pct,
            "done_over_active_executors_pct": done_over_active_executors_pct,
            "repeated_inviters_pct": repeated_inviters_pct,
            # Абсолютные значения (чаты)
            "chats_5_calls_3d_cnt": hits,
            "base_chats_3d_cnt": base_total,
            # Абсолютные значения (задачи)
            "active_cnt": int(active_cnt) if active_cnt else 0,
            "done_cnt": int(done_cnt) if done_cnt else 0,
            "active_added_bot_cnt": active_added_bot,
            "done_added_bot_cnt": done_added_bot,
            "active_executors_cnt": active_executors,
            "done_executors_cnt": done_executors,
            # Абсолютные значения (пользователи)
            "repeated_inviters_cnt": int(repeated_inviters_cnt),
            "total_inviters_cnt": int(base_first_users_cnt),
        }
    ]


# ---------------------------
# ORM implementation: funnel
# ---------------------------
async def upsert_user_group(
    session: AsyncSession,
    *,
    tg_user_id: int,
    username: Optional[str],
    nickname: Optional[str],
    chat_id: int,
    update_last_activity: bool = True,
) -> None:
    """Обновить/создать запись в users_group для (tg_user_id, chat_id).

    - Если записи нет — вставляем новую.
    - Если есть — при необходимости обновляем username.
    - created_at заполняется автоматически default'ом ORM.
    - update_last_activity: если False, не обновляет время последней активности.
    """
    try:
        now_ts = datetime.now().astimezone()
        # Проверяем наличие по (tg_user_id, chat_id)
        row = await session.execute(
            select(User_group).where(
                User_group.tg_user_id == tg_user_id,
                User_group.chat_id == chat_id,
            )
        )
        existing: Optional[User_group] = row.scalars().first()
        raw = (username or "").strip()
        norm_username = (f"@{raw}" if raw and not raw.startswith("@") else raw) or None
        # Обновим time_last_activity у группы (если группа существует)
        if update_last_activity:
            g_row = await session.execute(select(Group).where(Group.tg_chat_id == chat_id))
            group_obj: Optional[Group] = g_row.scalars().first()
            if group_obj is not None:
                group_obj.time_last_activity = now_ts
        if existing is None:
            session.add(
                User_group(
                    tg_user_id=tg_user_id,
                    username=norm_username,
                    nickname=nickname,
                    chat_id=chat_id,
                    time_last_activity=now_ts if update_last_activity else None,
                )
            )
        else:
            # Обновим username, если он изменился и новый не пустой
            if norm_username and norm_username != existing.username:
                existing.username = norm_username
            if nickname != existing.nickname:
                existing.nickname = nickname
            # Фиксируем активность пользователя в группе
            if update_last_activity:
                existing.time_last_activity = now_ts
    except Exception as e:
        logger.warning(f"upsert_user_group failed: {e}")
