"""Render p95-latency and throughput plots from concurrent-test logs.

Reads `reports/loadtest/logs/concurrent_*x10.log`, parses the final summary
line, and writes two PNGs into `reports/loadtest/screenshots/`:

- `concurrent_p95.png` — p50/p95/p99 latency vs concurrent workers
- `concurrent_throughput.png` — throughput vs concurrent workers

Run from project root:
    ./venv/bin/python scripts/loadtest_plot.py
"""

from __future__ import annotations

import re
from pathlib import Path

import matplotlib.pyplot as plt


ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / "reports" / "loadtest" / "logs"
OUT_DIR = ROOT / "reports" / "loadtest" / "screenshots"
OUT_DIR.mkdir(parents=True, exist_ok=True)


_LAT = re.compile(
    r"p50=([\d.]+)\s+p95=([\d.]+)\s+p99=([\d.]+)\s+p99\.9=([\d.]+)\s+max=([\d.]+)\s+mean=([\d.]+)"
)
_QPS = re.compile(r"throughput:\s+([\d,]+)\s+queries/sec")


def _parse(log_path: Path) -> dict:
    text = log_path.read_text()
    lat = _LAT.search(text)
    qps = _QPS.search(text)
    return {
        "p50": float(lat.group(1)),
        "p95": float(lat.group(2)),
        "p99": float(lat.group(3)),
        "p99_9": float(lat.group(4)),
        "max": float(lat.group(5)),
        "mean": float(lat.group(6)),
        "qps": int(qps.group(1).replace(",", "")),
    }


def main() -> None:
    files = sorted(
        LOG_DIR.glob("concurrent_*x10.log"),
        key=lambda p: int(re.search(r"concurrent_(\d+)x", p.name).group(1)),
    )
    if not files:
        raise SystemExit(f"no concurrent_*x10.log in {LOG_DIR}")

    points = []
    for f in files:
        u = int(re.search(r"concurrent_(\d+)x", f.name).group(1))
        m = _parse(f)
        points.append({"users": u, **m})
        print(f"  users={u:>5}  p50={m['p50']:.1f}  p95={m['p95']:.1f}  "
              f"p99={m['p99']:.1f}  qps={m['qps']}")

    users = [p["users"] for p in points]

    # --- latency plot ---
    fig, ax = plt.subplots(figsize=(8, 5))
    ax.plot(users, [p["p50"] for p in points], "o-", label="p50", linewidth=2)
    ax.plot(users, [p["p95"] for p in points], "s-", label="p95", linewidth=2)
    ax.plot(users, [p["p99"] for p in points], "^-", label="p99", linewidth=2)
    ax.set_xlabel("Concurrent workers")
    ax.set_ylabel("Latency, ms")
    ax.set_title("Латентность запросов в зависимости от числа параллельных пользователей\n"
                 "(10М задач, MacBook Air M4, Postgres 14)")
    ax.grid(True, alpha=0.3)
    ax.legend(loc="upper left")
    ax.set_xticks(users)
    for x, y in zip(users, [p["p95"] for p in points]):
        ax.annotate(f"{y:.0f}", xy=(x, y), xytext=(5, 5),
                    textcoords="offset points", fontsize=9)
    out1 = OUT_DIR / "concurrent_p95.png"
    fig.tight_layout()
    fig.savefig(out1, dpi=140)
    print(f"\nsaved: {out1}")

    # --- throughput plot ---
    fig, ax = plt.subplots(figsize=(8, 5))
    ax.bar([str(u) for u in users], [p["qps"] for p in points],
           color="#4c8df6", edgecolor="black")
    ax.set_xlabel("Concurrent workers")
    ax.set_ylabel("Throughput, queries/sec")
    ax.set_title("Пропускная способность системы\n"
                 "(10М задач, MacBook Air M4, Postgres 14)")
    ax.grid(True, alpha=0.3, axis="y")
    for x, y in zip(range(len(users)), [p["qps"] for p in points]):
        ax.annotate(f"{y}", xy=(x, y), xytext=(0, 3),
                    textcoords="offset points", ha="center", fontsize=10)
    out2 = OUT_DIR / "concurrent_throughput.png"
    fig.tight_layout()
    fig.savefig(out2, dpi=140)
    print(f"saved: {out2}")


if __name__ == "__main__":
    main()
