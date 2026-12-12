#!/usr/bin/env python3
"""Daily archive of closed candles before retention prunes them (research depth).

Why: retention keeps 15m bars for ~60 days and then deletes them. Those bars are not
re-fetchable from the exchange beyond ~36 days, so deletion is irreversible. This script
only ADDS files: one gzipped CSV per UTC day per timeframe. It never deletes from the DB.

Runs on the Production host (stdlib only) through ``docker exec ... psql``:

    python3 /opt/titan/scripts/archive_candles.py                       # yesterday (UTC), 15m
    python3 /opt/titan/scripts/archive_candles.py --start 2026-11-03 --end 2026-12-12   # backfill

Cron (daily 03:20 UTC):
    20 3 * * * root python3 /opt/titan/scripts/archive_candles.py >> /var/log/titan-archive.log 2>&1

Existing day files are skipped (idempotent). Output: <out-dir>/<tf>/<YYYY-MM-DD>.csv.gz
"""

from __future__ import annotations

import argparse
import gzip
import re
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

DB_CONTAINER = "titan-postgres-1"
DEFAULT_OUT_DIR = "/opt/titan/data/archive"
ALLOWED_TF = ("1m", "3m", "5m", "15m", "30m", "1h")
TF_RE = re.compile(r"^[0-9]+[mh]$")
HEADER = "symbol,open_time,open,high,low,close,volume,quote_volume,trade_count,source"


def build_sql(tf: str, day: date) -> str:
    """SQL for one UTC day. ``tf`` is validated against an allow-list (no injection surface)."""
    if tf not in ALLOWED_TF or not TF_RE.match(tf):
        raise ValueError(f"unsupported timeframe: {tf!r}")
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    end = start + timedelta(days=1)
    return (
        "SELECT c.symbol, mc.open_time, mc.open, mc.high, mc.low, mc.close, mc.volume, "
        "mc.quote_volume, mc.trade_count, mc.source "
        "FROM market_candles mc JOIN contracts c ON c.id = mc.contract_id "
        f"WHERE mc.timeframe = '{tf}' AND mc.is_closed "
        f"AND mc.open_time >= '{start:%Y-%m-%d %H:%M:%S}+00' "
        f"AND mc.open_time < '{end:%Y-%m-%d %H:%M:%S}+00' "
        "ORDER BY c.symbol, mc.open_time"
    )


def day_path(out_dir: Path, tf: str, day: date) -> Path:
    return out_dir / tf / f"{day.isoformat()}.csv.gz"


def days_between(start: date, end: date) -> list[date]:
    """Days in [start, end) — end is exclusive."""
    count = (end - start).days
    return [start + timedelta(days=i) for i in range(max(count, 0))]


def archive_day(tf: str, day: date, out_dir: Path) -> tuple[str, int]:
    """Returns (status, rows). Status is WRITTEN, SKIPPED or EMPTY."""
    target = day_path(out_dir, tf, day)
    if target.exists():
        return "SKIPPED", 0
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    sql = build_sql(tf, day)
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, SQL built from validated inputs
        [
            "docker",
            "exec",
            DB_CONTAINER,
            "psql",
            "-U",
            "titan",
            "-d",
            "titan",
            "-At",
            "-F",
            ",",
            "-c",
            f"\\copy ({sql}) TO STDOUT WITH CSV",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    rows = 0
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        fh.write(HEADER + "\n")
        assert proc.stdout is not None
        for raw in proc.stdout:
            fh.write(raw.decode("utf-8"))
            rows += 1
    stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
    if proc.wait() != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"psql failed for {tf} {day}: {stderr.strip()[:300]}")
    if rows == 0:
        tmp.unlink(missing_ok=True)
        return "EMPTY", 0
    tmp.replace(target)
    return "WRITTEN", rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Archive closed candles per UTC day (add-only).")
    parser.add_argument("--tf", default="15m", choices=ALLOWED_TF)
    parser.add_argument("--start", help="first UTC day YYYY-MM-DD (inclusive); default: yesterday")
    parser.add_argument("--end", help="last UTC day YYYY-MM-DD (exclusive); default: today")
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    args = parser.parse_args(argv)

    today = datetime.now(tz=UTC).date()
    end = date.fromisoformat(args.end) if args.end else today
    start = date.fromisoformat(args.start) if args.start else end - timedelta(days=1)
    if end > today:
        raise SystemExit("--end cannot be in the future (a day is archived only after it closed)")
    out_dir = Path(args.out_dir)
    totals: dict[str, int] = {"WRITTEN": 0, "SKIPPED": 0, "EMPTY": 0}
    rows_total = 0
    for day in days_between(start, end):
        status, rows = archive_day(args.tf, day, out_dir)
        totals[status] += 1
        rows_total += rows
        print(f"[archive] {args.tf} {day.isoformat()} {status} rows={rows}", flush=True)
    print(
        f"[done] tf={args.tf} written={totals['WRITTEN']} skipped={totals['SKIPPED']} "
        f"empty={totals['EMPTY']} rows={rows_total}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
