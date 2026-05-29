"""Measure read-query latency on the seeded `tasks` table.

Usage:
    python scripts/loadtest_queries.py               # 200 iters per query
    python scripts/loadtest_queries.py --iters 1000

Runs each representative query N times against random sampled chat / user
ids and reports p50 / p95 / p99 / max latency.

Queries modelled on what /tasks and /mytasks actually execute in production
(see bot/services/tasks/task_queries.py — fetch_user_tasks_strict etc).
"""

from __future__ import annotations

import argparse
import asyncio
import random
import statistics
import sys
import time
from pathlib import Path
from typing import Awaitable, Callable

import asyncpg

sys.path.append(str(Path(__file__).resolve().parents[1]))

from config import config


async def _list_chats_users(conn: asyncpg.Connection, k: int):
    rows = await conn.fetch(
        "SELECT chat_id, \"user\" FROM ("
        "  SELECT DISTINCT chat_id, \"user\" FROM tasks WHERE chat_id IS NOT NULL"
        ") AS d ORDER BY random() LIMIT $1",
        k,
    )
    return [(r["chat_id"], r["user"]) for r in rows]


# ---------- query definitions -----------------------------------------------


async def q_my_active_by_chat(conn: asyncpg.Connection, chat_id: int, user_id: int) -> int:
    """User's active tasks in a chat — analogue of /tasks current filter."""
    row = await conn.fetch(
        """
        SELECT task_id, task, status, expiration, priority
        FROM tasks
        WHERE chat_id = $1
          AND status IN ('active','done_waiting','deadline_waiting','cancel_waiting')
          AND (
              to_user_id = $2
              OR assignees @> $3::jsonb
          )
        ORDER BY expiration ASC NULLS LAST
        LIMIT 50
        """,
        chat_id, user_id, f'[{{"user_id": {user_id}}}]',
    )
    return len(row)


async def q_my_overdue(conn: asyncpg.Connection, chat_id: int, user_id: int) -> int:
    """User's overdue tasks across a chat."""
    row = await conn.fetch(
        """
        SELECT task_id, task, expiration
        FROM tasks
        WHERE chat_id = $1
          AND status IN ('active','done_waiting','deadline_waiting','cancel_waiting')
          AND expiration < NOW()
          AND (to_user_id = $2 OR assignees @> $3::jsonb)
        ORDER BY expiration ASC
        LIMIT 50
        """,
        chat_id, user_id, f'[{{"user_id": {user_id}}}]',
    )
    return len(row)


async def q_my_tasks_all_chats(conn: asyncpg.Connection, _chat_id: int, user_id: int) -> int:
    """User's active tasks across ALL chats — /tasks all-chats view."""
    row = await conn.fetch(
        """
        SELECT task_id, chat_id, task, status, expiration
        FROM tasks
        WHERE status IN ('active','done_waiting','deadline_waiting','cancel_waiting')
          AND (to_user_id = $1 OR assignees @> $2::jsonb)
        ORDER BY expiration ASC NULLS LAST
        LIMIT 100
        """,
        user_id, f'[{{"user_id": {user_id}}}]',
    )
    return len(row)


async def q_manager_active(conn: asyncpg.Connection, chat_id: int, user_id: int) -> int:
    """Tasks I authored that are still active — /mytasks current."""
    row = await conn.fetch(
        """
        SELECT task_id, task, status, expiration, to_user_id
        FROM tasks
        WHERE chat_id = $1
          AND "user" = $2
          AND status IN ('active','done_waiting','deadline_waiting','cancel_waiting')
        ORDER BY expiration ASC NULLS LAST
        LIMIT 50
        """,
        chat_id, user_id,
    )
    return len(row)


async def q_chat_counts(conn: asyncpg.Connection, chat_id: int, _user_id: int) -> int:
    """Group-level status counts for dashboard / digest."""
    row = await conn.fetchrow(
        """
        SELECT
            COUNT(*) FILTER (WHERE status = 'active')      AS active,
            COUNT(*) FILTER (WHERE status = 'done')        AS done,
            COUNT(*) FILTER (WHERE status = 'expired')     AS expired,
            COUNT(*) FILTER (WHERE expiration < NOW()
                             AND status IN ('active','done_waiting')) AS overdue
        FROM tasks
        WHERE chat_id = $1
        """,
        chat_id,
    )
    return int(row["active"]) if row else 0


QUERIES: list[tuple[str, Callable[[asyncpg.Connection, int, int], Awaitable[int]]]] = [
    ("my_active_by_chat",  q_my_active_by_chat),
    ("my_overdue",         q_my_overdue),
    ("my_tasks_all_chats", q_my_tasks_all_chats),
    ("manager_active",     q_manager_active),
    ("chat_counts",        q_chat_counts),
]


# ---------- driver -----------------------------------------------------------


def _percentiles(samples_ms: list[float]) -> dict[str, float]:
    if not samples_ms:
        return {}
    s = sorted(samples_ms)
    n = len(s)

    def pct(p: float) -> float:
        i = min(n - 1, int(round(p / 100 * (n - 1))))
        return s[i]
    return {
        "p50": pct(50), "p95": pct(95), "p99": pct(99),
        "max": s[-1], "mean": statistics.mean(s), "n": n,
    }


async def _bench(pg_url: str, iters: int, seed: int) -> None:
    rng = random.Random(seed)
    conn = await asyncpg.connect(dsn=pg_url)
    try:
        total = await conn.fetchval("SELECT COUNT(*) FROM tasks")
        print(f"tasks total: {total:,}")
        sampled = await _list_chats_users(conn, max(iters, 200))
        if not sampled:
            print("no chat/user pairs found — seed first")
            return

        print(f"{'query':>22}  {'p50':>7}  {'p95':>7}  {'p99':>7}  {'max':>7}  {'mean':>7}  iters")
        print("-" * 78)
        for name, fn in QUERIES:
            samples: list[float] = []
            for _ in range(iters):
                chat_id, user_id = rng.choice(sampled)
                t0 = time.perf_counter()
                await fn(conn, chat_id, user_id)
                samples.append((time.perf_counter() - t0) * 1000.0)
            p = _percentiles(samples)
            print(f"{name:>22}  {p['p50']:>6.1f}  {p['p95']:>6.1f}  {p['p99']:>6.1f}  "
                  f"{p['max']:>6.1f}  {p['mean']:>6.1f}  {p['n']}")
    finally:
        await conn.close()


def _pg_url() -> str:
    return config.db.postgres_url.replace("postgresql+asyncpg://", "postgresql://")


def main() -> None:
    ap = argparse.ArgumentParser(description="Measure task query latency")
    ap.add_argument("--iters", type=int, default=200, help="iterations per query (default 200)")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    asyncio.run(_bench(_pg_url(), args.iters, args.seed))


if __name__ == "__main__":
    main()
