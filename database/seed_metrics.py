# from __future__ import annotations

# from datetime import datetime, timedelta, timezone
# from typing import Optional

# from sqlalchemy import text
# from sqlalchemy.ext.asyncio import AsyncSession

# from database.models import Chat, User, TaskMetricEvent


# async def seed_metrics_test(session: AsyncSession) -> None:
#     """Идемпотентный сид для метрик (эквивалент database/sql/seed_metrics_test.sql).

#     Очищает связанные таблицы и вставляет фиксированный набор данных с детерминированными
#     временными сдвигами относительно текущего времени (UTC).
#     """
#     # Очищаем таблицы (как TRUNCATE ... RESTART IDENTITY CASCADE в SQL-скрипте)
#     # Используем raw SQL для идентичности поведения (быстрая очистка, сброс идентификаторов)
#     await session.execute(text("TRUNCATE TABLE task_metric_events RESTART IDENTITY CASCADE"))
#     await session.execute(text("TRUNCATE TABLE users RESTART IDENTITY CASCADE"))
#     await session.execute(text("TRUNCATE TABLE chats RESTART IDENTITY CASCADE"))
#     await session.execute(text("TRUNCATE TABLE tasks RESTART IDENTITY CASCADE"))
#     await session.execute(text("TRUNCATE TABLE user_daily_metrics RESTART IDENTITY CASCADE"))
#     await session.execute(text("TRUNCATE TABLE chat_daily_metrics RESTART IDENTITY CASCADE"))

#     now = datetime.now(timezone.utc)

#     # Чаты
#     c1_time_start = now - timedelta(days=20)
#     c2_time_start = now - timedelta(days=6)

#     chat1 = Chat(
#         chat_id=1001,
#         tg_chat_id=1001,
#         first_user=2001,
#         time_start=c1_time_start,
#         time_first_usage=c1_time_start + timedelta(hours=2),
#         is_active=True,
#         source_label="direct",
#     )
#     chat2 = Chat(
#         chat_id=1002,
#         tg_chat_id=1002,
#         first_user=3001,
#         time_start=c2_time_start,
#         time_first_usage=c2_time_start + timedelta(hours=6),
#         is_active=True,
#         source_label="direct",
#     )
#     session.add_all([chat1, chat2])

#     # Пользователи
#     users = [
#         User(user_id=2001, tg_user_id=2001, username="user_2001", chat_id=1001, role="member"),
#         User(user_id=2002, tg_user_id=2002, username="user_2002", chat_id=1001, role="member"),
#         User(user_id=2003, tg_user_id=2003, username="user_2003", chat_id=1001, role="moderator"),
#         User(user_id=3001, tg_user_id=3001, username="user_3001", chat_id=1002, role="member"),
#         User(user_id=3002, tg_user_id=3002, username="user_3002", chat_id=1002, role="member"),
#     ]
#     session.add_all(users)

#     # События voice_received
#     events = [
#         # Chat 1001: first usage by non-first user at +2h from start, duration 10
#         TaskMetricEvent(
#             task_id=None,
#             user_id=2002,
#             chat_id=1001,
#             event_type="voice_received",
#             payload={"duration": 10},
#             created_at=c1_time_start + timedelta(hours=2),
#         ),
#         # Chat 1001: late activity at +15 days, duration 20 (ensures active_14d)
#         TaskMetricEvent(
#             task_id=None,
#             user_id=2003,
#             chat_id=1001,
#             event_type="voice_received",
#             payload={"duration": 20},
#             created_at=c1_time_start + timedelta(days=15),
#         ),
#         # Chat 1002: early activity by non-first user at +3h from start, duration 15
#         TaskMetricEvent(
#             task_id=None,
#             user_id=3002,
#             chat_id=1002,
#             event_type="voice_received",
#             payload={"duration": 15},
#             created_at=c2_time_start + timedelta(hours=3),
#         ),
#         # Chat 1002: activity 1 day ago, duration 30
#         TaskMetricEvent(
#             task_id=None,
#             user_id=3002,
#             chat_id=1002,
#             event_type="voice_received",
#             payload={"duration": 30},
#             created_at=now - timedelta(days=1),
#         ),
#         # Chat 1002: today, duration 40
#         TaskMetricEvent(
#             task_id=None,
#             user_id=3002,
#             chat_id=1002,
#             event_type="voice_received",
#             payload={"duration": 40},
#             created_at=now,
#         ),
#     ]

#     # Created tasks (3 total)
#     events += [
#         TaskMetricEvent(
#             task_id=1,
#             user_id=2002,
#             chat_id=1001,
#             event_type="created",
#             priority="low",
#             from_="alice",
#             to_="Task 1",
#             source="user",
#             payload={"from_voice": True, "clarify_needed": False},
#             created_at=now - timedelta(days=2),
#         ),
#         TaskMetricEvent(
#             task_id=2,
#             user_id=3002,
#             chat_id=1002,
#             event_type="created",
#             priority="medium",
#             from_="bob",
#             to_="Task 2",
#             source="user",
#             payload={"from_voice": True, "clarify_needed": True},
#             created_at=now - timedelta(days=1),
#         ),
#         TaskMetricEvent(
#             task_id=3,
#             user_id=2003,
#             chat_id=1001,
#             event_type="created",
#             priority="high",
#             from_="carol",
#             to_="Task 3",
#             source="user",
#             payload={"from_voice": False, "clarify_needed": False},
#             created_at=now,
#         ),
#     ]

#     # Clarify for Task 1
#     events.append(
#         TaskMetricEvent(
#             task_id=1,
#             user_id=2002,
#             chat_id=1001,
#             event_type="clarify",
#             source="bot",
#             created_at=(now - timedelta(days=2)) + timedelta(hours=1),
#         )
#     )

#     # Close Task 1 and Task 2
#     events += [
#         TaskMetricEvent(
#             task_id=1,
#             user_id=2002,
#             chat_id=1001,
#             event_type="status_changed",
#             status="done",
#             from_=None,
#             to_="alice",
#             source="system",
#             created_at=(now - timedelta(days=2)) + timedelta(hours=4),
#         ),
#         TaskMetricEvent(
#             task_id=2,
#             user_id=3002,
#             chat_id=1002,
#             event_type="status_changed",
#             status="done",
#             from_=None,
#             to_="bob",
#             source="system",
#             created_at=(now - timedelta(days=1)) + timedelta(hours=2),
#         ),
#     ]

#     # Extra pings for retention 1d/7d
#     events += [
#         TaskMetricEvent(
#             task_id=None,
#             user_id=3002,
#             chat_id=1002,
#             event_type="ping",
#             source="system",
#             created_at=now + timedelta(days=1),
#         ),
#         TaskMetricEvent(
#             task_id=None,
#             user_id=3002,
#             chat_id=1002,
#             event_type="ping",
#             source="system",
#             created_at=now + timedelta(days=7),
#         ),
#     ]

#     session.add_all(events)
#     await session.commit()


