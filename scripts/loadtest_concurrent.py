"""Simulate concurrent users hitting the DB to test the 1000-user NFR.

Usage:
    python scripts/loadtest_concurrent.py                       # 1000 users × 10 queries
    python scripts/loadtest_concurrent.py --users 2000 --iters 5

Each "user" opens its own asyncpg connection and runs `iters` random queries
back to back. Reports total wall time, throughput (queries/sec), and per-query
latency percentiles aggregated across all workers.

This tests the read path, not Telegram-message processing. It's the diploma
NFR proof for "1000 concurrent users" assuming Telegram → bot delivery is
the cheap part and the DB / LLM round-trip is the bottleneck.
"""

from __future__ import annotations

import argparse
import asyncio
import random
import statistics
import sys
import time
from pathlib import Path

import asyncpg

# Patch asyncio's TCP_NODELAY helper to swallow the race that fires on macOS
# when hundreds of sockets are created concurrently — the option is purely
# advisory and skipping it does not affect correctness.
import asyncio.base_events as _bevs
_orig_set_nodelay = _bevs._set_nodelay
def _safe_set_nodelay(sock):
    try:
        _orig_set_nodelay(sock)
    except OSError:
        pass
_bevs._set_nodelay = _safe_set_nodelay

sys.path.append(str(Path(__file__).resolve().parents[1]))

from config import config


_QUERY_VARIANTS = [
    # (label, sql, expects chat_id + user_id args)
    (
        "active_by_chat",
        """
        SELECT task_id FROM tasks
        WHERE chat_id = $1::bigint
          AND status IN ('active','done_waiting','deadline_waiting','cancel_waiting')
          AND (to_user_id = $2::bigint OR assignees @> $3::jsonb)
        ORDER BY expiration ASC NULLS LAST LIMIT 50
        """,
    ),
    (
        "overdue_chat",
        """
        SELECT task_id FROM tasks
        WHERE chat_id = $1::bigint
          AND status IN ('active','done_waiting')
          AND expiration < NOW()
          AND (to_user_id = $2::bigint OR assignees @> $3::jsonb)
        ORDER BY expiration ASC LIMIT 50
        """,
    ),
    (
        "all_chats",
        """
        SELECT task_id, chat_id FROM tasks
        WHERE status IN ('active','done_waiting')
          AND (to_user_id = $2::bigint OR assignees @> $3::jsonb)
          AND ($1::bigint IS NOT NULL)
        ORDER BY expiration ASC NULLS LAST LIMIT 100
        """,
    ),
]


async def _worker(
    worker_id: int,
    pg_url: str,
    iters: int,
    sample: list[tuple[int, int]],
    rng_seed: int,
    out_samples: list[float],
    connect_sem: asyncio.Semaphore,
) -> None:
    rng = random.Random(rng_seed + worker_id)
    async with connect_sem:
        conn = await asyncpg.connect(dsn=pg_url)
    try:
        for _ in range(iters):
            chat_id, user_id = rng.choice(sample)
            _, sql = rng.choice(_QUERY_VARIANTS)
            jsonb_arg = f'[{{"user_id": {user_id}}}]'
            t0 = time.perf_counter()
            await conn.fetch(sql, chat_id, user_id, jsonb_arg)
            out_samples.append((time.perf_counter() - t0) * 1000.0)
    finally:
        await conn.close()


def _percentiles(samples_ms: list[float]) -> dict[str, float]:
    s = sorted(samples_ms)
    n = len(s)
    if n == 0:
        return {}

    def pct(p: float) -> float:
        i = min(n - 1, int(round(p / 100 * (n - 1))))
        return s[i]
    return {
        "p50": pct(50), "p95": pct(95), "p99": pct(99),
        "p99_9": pct(99.9), "max": s[-1], "mean": statistics.mean(s), "n": n,
    }


async def _run(pg_url: str, users: int, iters: int, seed: int) -> None:
    # Sample chat/user pairs once so all workers share the same hot set
    bootstrap = await asyncpg.connect(dsn=pg_url)
    try:
        total = await bootstrap.fetchval("SELECT COUNT(*) FROM tasks")
        print(f"tasks total: {total:,}")
        rows = await bootstrap.fetch(
            "SELECT chat_id, \"user\" FROM ("
            "  SELECT DISTINCT chat_id, \"user\" FROM tasks WHERE chat_id IS NOT NULL"
            ") AS d ORDER BY random() LIMIT 5000"
        )
        sample = [(r["chat_id"], r["user"]) for r in rows]
        if not sample:
            print("no data — seed first")
            return
    finally:
        await bootstrap.close()

    print(f"spinning up {users} concurrent connections × {iters} queries each "
          f"= {users * iters:,} total queries")

    # Cap concurrent connect() calls to avoid macOS / docker-proxy backlog
    # exhaustion (Errno 54). Workers still execute queries fully in parallel
    # once connected.
    connect_sem = asyncio.Semaphore(64)

    samples: list[float] = []
    t0 = time.perf_counter()
    await asyncio.gather(*[
        _worker(i, pg_url, iters, sample, seed, samples, connect_sem) for i in range(users)
    ])
    wall = time.perf_counter() - t0

    p = _percentiles(samples)
    qps = len(samples) / max(wall, 0.001)
    print()
    print(f"wall time:     {wall:.2f}s")
    print(f"throughput:    {qps:,.0f} queries/sec")
    print(f"queries done:  {len(samples):,}")
    print(f"latency ms:    p50={p['p50']:.1f}  p95={p['p95']:.1f}  p99={p['p99']:.1f}  "
          f"p99.9={p['p99_9']:.1f}  max={p['max']:.1f}  mean={p['mean']:.1f}")


def _pg_url() -> str:
    # Force IPv4 — under heavy concurrent socket creation on macOS,
    # localhost-resolved IPv6 can hand back a transport where
    # TCP_NODELAY fails with OSError(22).
    return (
        config.db.postgres_url
        .replace("postgresql+asyncpg://", "postgresql://")
        .replace("@localhost:", "@127.0.0.1:")
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="Concurrent-user load test")
    ap.add_argument("--users", type=int, default=1000, help="concurrent workers (default 1000)")
    ap.add_argument("--iters", type=int, default=10, help="queries per worker (default 10)")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    asyncio.run(_run(_pg_url(), args.users, args.iters, args.seed))


if __name__ == "__main__":
    main()
