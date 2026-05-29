"""Seed synthetic data for the Taskana — Overview Grafana dashboard.

Populates two source tables:
- llm_timing_logs : ~3000 entries spread over the last 7 days, with a realistic
  mix of request types, latencies (lognormal), and a ~97% success rate
- product_metrics_daily : 7 daily snapshots × 4 metric_keys (active_cnt,
  done_cnt, done_over_active_added_bot_pct, done_over_active_executors_pct)

After running, the dashboard at /d/taskana-overview shows real-looking curves.
Safe to run multiple times — it appends (does not truncate).

Usage:
    ./venv/bin/python scripts/seed_dashboard_demo.py
"""

from __future__ import annotations

import asyncio
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg

sys.path.append(str(Path(__file__).resolve().parents[1]))

from config import config


REQUEST_TYPES = [
    ("intent_classifier", 0.30),
    ("task_extractor",    0.25),
    ("validator",         0.15),
    ("workload_defender", 0.10),
    ("inline_choice",     0.10),
    ("helper_dm",         0.05),
    ("media_extractor",   0.05),
]

MODELS = [("grok-4-fast", 1.0)]

# Approximate latency profile per request_type, in milliseconds (mean, sigma)
LAT_PROFILE = {
    "intent_classifier": (450, 0.35),
    "task_extractor":    (1800, 0.45),
    "validator":         (700, 0.4),
    "workload_defender": (900, 0.4),
    "inline_choice":     (550, 0.3),
    "helper_dm":         (650, 0.35),
    "media_extractor":   (2200, 0.5),
}


def _weighted(choices):
    items, weights = zip(*choices)
    return random.choices(items, weights=weights, k=1)[0]


def _gen_llm_row(now: datetime) -> tuple:
    rtype = _weighted(REQUEST_TYPES)
    model = _weighted(MODELS)

    # spread uniformly over last 7 days with mild diurnal bias (8-22 MSK busier)
    days_back = random.uniform(0, 7)
    ts = now - timedelta(days=days_back)
    hour_bias = random.choice([8, 10, 12, 14, 16, 18, 20])
    ts = ts.replace(hour=hour_bias, minute=random.randint(0, 59),
                    second=random.randint(0, 59))

    mean, sigma = LAT_PROFILE[rtype]
    duration = int(random.lognormvariate(0, sigma) * mean)
    duration = max(80, min(duration, 20000))

    # Network overhead 50–200 ms, openai_processing = duration - overhead
    overhead = random.randint(50, 200)
    processing = max(50, duration - overhead)

    prompt_tokens = random.randint(120, 1800) if rtype != "intent_classifier" else random.randint(80, 400)
    completion_tokens = random.randint(20, 400) if rtype not in ("intent_classifier", "inline_choice") else random.randint(5, 60)

    # ~3% errors, heavier on media_extractor and task_extractor
    err_rate = 0.07 if rtype in ("media_extractor", "task_extractor") else 0.02
    success = random.random() > err_rate

    return (
        str(uuid.uuid4()),       # session_id
        rtype,                   # request_type
        duration,                # duration_ms
        processing,              # openai_processing_ms
        overhead,                # network_overhead_ms
        prompt_tokens,
        completion_tokens,
        model,
        success,
        ts,                      # created_at
    )


async def seed_llm(conn: asyncpg.Connection, n: int) -> None:
    now = datetime.now(timezone.utc)
    rows = [_gen_llm_row(now) for _ in range(n)]
    await conn.executemany(
        """
        INSERT INTO llm_timing_logs
            (session_id, request_type, duration_ms, openai_processing_ms,
             network_overhead_ms, prompt_tokens, completion_tokens, model,
             success, created_at)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
        """,
        rows,
    )
    print(f"  llm_timing_logs: +{n:,} rows")


async def seed_metrics(conn: asyncpg.Connection) -> None:
    """One snapshot per day for the last 7 days, stub_name='admin_stub_5'."""
    now = datetime.now(timezone.utc)
    rows = []
    # Start from a baseline of 40 active / 8 done, drift over the week
    active_base = 35
    done_base = 6
    for day in range(7, -1, -1):
        ts = (now - timedelta(days=day)).replace(hour=12, minute=0,
                                                  second=0, microsecond=0)
        # gentle growth + noise
        active = max(5, active_base + day * 2 + random.randint(-4, 4))
        done   = max(0, done_base + day + random.randint(-2, 2))
        conv_bot = round(random.uniform(35, 72), 2)
        conv_exec = round(random.uniform(20, 55), 2)

        for utm in ("organic", "no_utm"):
            rows.extend([
                (ts, "admin_stub_5", "active_cnt", utm, None, active),
                (ts, "admin_stub_5", "done_cnt",   utm, None, done),
                (ts, "admin_stub_5", "done_over_active_added_bot_pct",
                 utm, None, conv_bot),
                (ts, "admin_stub_5", "done_over_active_executors_pct",
                 utm, None, conv_exec),
            ])
    await conn.executemany(
        """
        INSERT INTO product_metrics_daily
            (metric_ts, stub_name, metric_key, utm_label, chat_id, value)
        VALUES ($1,$2,$3,$4,$5,$6)
        ON CONFLICT (metric_ts, stub_name, metric_key, utm_label, chat_id)
        DO UPDATE SET value = EXCLUDED.value
        """,
        rows,
    )
    print(f"  product_metrics_daily: +{len(rows):,} rows (8 days × 4 keys × 2 utm)")


async def main(n_llm: int = 3000) -> None:
    pg_url = (config.db.postgres_url
              .replace("postgresql+asyncpg://", "postgresql://"))
    print(f"target: {pg_url}")
    conn = await asyncpg.connect(dsn=pg_url)
    try:
        await seed_llm(conn, n_llm)
        await seed_metrics(conn)
        print("\ndashboard at http://localhost:3000/d/taskana-overview "
              "should now render real data.")
    finally:
        await conn.close()


if __name__ == "__main__":
    random.seed(42)
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
    asyncio.run(main(n))
