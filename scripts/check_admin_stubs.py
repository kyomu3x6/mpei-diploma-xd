"""Smoke-test all admin_stub_* metrics by invoking the same ORM dispatch
that the admin Telegram buttons use. Prints OK / FAIL per stub.

Usage:
    ./venv/bin/python scripts/check_admin_stubs.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from database.engine import get_session
from bot.services.analytics.metrics import run_metric_query


STUBS = ["admin_stub_1", "admin_stub_2", "admin_stub_3", "admin_stub_4", "admin_stub_5"]


async def main() -> None:
    failures: list[tuple[str, str]] = []
    for name in STUBS:
        try:
            async with get_session() as session:
                res = await run_metric_query(session, name, params={
                    "chat_id": None,
                    "admin_user_id": None,
                })
            if res is None:
                failures.append((name, "returned None (ORM raised, see logs)"))
                print(f"  {name:>14} : FAIL — None (ORM error)")
            else:
                n = len(res) if hasattr(res, "__len__") else 1
                print(f"  {name:>14} : OK   — {n} metric keys")
        except Exception as e:
            failures.append((name, str(e)))
            print(f"  {name:>14} : FAIL — {e}")

    print()
    if failures:
        print(f"{len(failures)}/{len(STUBS)} stubs broken:")
        for name, err in failures:
            print(f"  - {name}: {err[:200]}")
        sys.exit(1)
    print(f"all {len(STUBS)} admin stubs work")


if __name__ == "__main__":
    asyncio.run(main())
