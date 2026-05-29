"""Populate the `tasks` table with synthetic rows for load testing.

Usage:
    python scripts/loadtest_seed.py                    # 1_000_000 tasks
    python scripts/loadtest_seed.py --total 10000000   # 10M
    python scripts/loadtest_seed.py --total 100000 --chats 100 --users 200

Inserts tasks distributed across CHATS×USERS pairs, with a realistic mix of
statuses (active / done / expired / pending) and deadlines spread over the
past month / next month. Uses asyncpg COPY for speed (~200k rows/sec).

Run against a TEST database — never seed prod. Drops nothing; only inserts.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg

sys.path.append(str(Path(__file__).resolve().parents[1]))

from config import config


STATUS_MIX = [
    ("active", 0.55),
    ("done", 0.25),
    ("expired", 0.10),
    ("pending", 0.05),
    ("done_waiting", 0.03),
    ("cancelled", 0.02),
]
PRIORITIES = ["high", "medium", "low", None]


def _pick_status(rng: random.Random) -> str:
    r = rng.random()
    acc = 0.0
    for s, p in STATUS_MIX:
        acc += p
        if r <= acc:
            return s
    return "active"


def _gen_row(idx: int, chats: int, users: int, base_dt: datetime, rng: random.Random):
    chat_id = -1000000000 - rng.randrange(chats)
    user_id = 1_000_000 + rng.randrange(users)
    assignee_id = 1_000_000 + rng.randrange(users)
    status = _pick_status(rng)

    # deadline: ±30 days
    expiration = base_dt + timedelta(seconds=rng.randint(-30 * 86400, 30 * 86400))
    created_at = base_dt - timedelta(seconds=rng.randint(0, 60 * 86400))
    updated_at = created_at + timedelta(seconds=rng.randint(0, 86400))

    return (
        user_id,
        chat_id,
        f"synthetic task #{idx}",
        f"@user_{user_id}",                                  # from_
        f"@user_{assignee_id}",                              # to_
        assignee_id,
        f'[{{"user_id": {assignee_id}, "username": "user_{assignee_id}"}}]',  # assignees JSONB
        status,
        rng.choice(PRIORITIES),
        expiration,
        created_at,
        updated_at,
    )


async def _seed(pg_url: str, total: int, chats: int, users: int, batch: int, seed: int) -> None:
    rng = random.Random(seed)
    base_dt = datetime.now(timezone.utc).replace(microsecond=0)

    conn: asyncpg.Connection = await asyncpg.connect(dsn=pg_url)
    try:
        before = await conn.fetchval("SELECT COUNT(*) FROM tasks")
        print(f"tasks before seed: {before:,}")

        cols = [
            "user", "chat_id", "task", "from", "to", "to_user_id",
            "assignees", "status", "priority", "expiration", "created_at", "updated_at",
        ]
        t0 = time.perf_counter()
        inserted = 0
        for start in range(0, total, batch):
            rows = [_gen_row(start + i, chats, users, base_dt, rng) for i in range(min(batch, total - start))]
            await conn.copy_records_to_table("tasks", records=rows, columns=cols)
            inserted += len(rows)
            elapsed = time.perf_counter() - t0
            rate = inserted / max(elapsed, 0.001)
            print(f"  inserted {inserted:>10,} / {total:,} | {rate:>9.0f} rows/s | {elapsed:6.1f}s elapsed")

        after = await conn.fetchval("SELECT COUNT(*) FROM tasks")
        print(f"tasks after seed: {after:,} (added {after - before:,})")
    finally:
        await conn.close()


def _pg_url() -> str:
    # asyncpg expects postgresql:// — strip the SQLAlchemy '+asyncpg' suffix
    return config.db.postgres_url.replace("postgresql+asyncpg://", "postgresql://")


def main() -> None:
    ap = argparse.ArgumentParser(description="Seed tasks table with synthetic data")
    ap.add_argument("--total", type=int, default=1_000_000, help="rows to insert (default 1M)")
    ap.add_argument("--chats", type=int, default=1_000, help="distinct chat ids (default 1000)")
    ap.add_argument("--users", type=int, default=10_000, help="distinct user ids (default 10000)")
    ap.add_argument("--batch", type=int, default=20_000, help="COPY batch size (default 20000)")
    ap.add_argument("--seed", type=int, default=42, help="random seed (default 42)")
    args = ap.parse_args()

    pg_url = _pg_url()
    print(f"target db: {pg_url.split('@')[-1]}")
    print(f"plan: insert {args.total:,} rows across {args.chats} chats / {args.users} users")
    asyncio.run(_seed(pg_url, args.total, args.chats, args.users, args.batch, args.seed))


if __name__ == "__main__":
    main()
