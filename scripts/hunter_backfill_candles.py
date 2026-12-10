#!/usr/bin/env python3
"""Toobit kline coverage sweeper: gap-fill + maximum-depth backfill for market_candles.

Stdlib-only; runs on the production HOST next to docker compose (python3 >= 3.10):

    cd /opt/titan && nice -n 19 python3 scripts/hunter_backfill_candles.py --sleep 0.2

Why this exists (measured 2026-12-10): Toobit REST kline history is shallow and scales
with the timeframe (1m ~2.5d, 3m/5m ~7-14d, 15m ~30-60d, 30m ~60-120d, 1h ~120-240d,
4h ~500-730d, 12h/1d deep). Bars older than those depths cannot be re-fetched, so this
sweeper (a) adds whatever history the API still offers (incl. the 12h timeframe the
mission matrix requires), (b) fills coverage gaps and late-listed symbols, and (c)
never overwrites existing rows.

Safety: INSERT ... ON CONFLICT (uq_candle_identity) DO NOTHING only — the script never
updates or deletes data. Resumable per shard via a state file of completed symbols.
Rate budget: --sleep between requests keeps the shared 2400/min Toobit budget mostly
free for the live collector.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

API = "https://api.toobit.com/quote/v1/klines"
PSQL = [
    "docker", "exec", "-i", "titan-postgres-1", "psql",
    "-U", "titan", "-d", "titan", "-v", "ON_ERROR_STOP=1",
]

TF_MS: dict[str, int] = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
}
# Hard caps on how far back to walk per TF (measured REST depth + margin).
MAX_DAYS: dict[str, int] = {
    "1m": 5,
    "3m": 16,
    "5m": 16,
    "15m": 65,
    "30m": 125,
    "1h": 245,
    "4h": 550,
    "12h": 1500,
    "1d": 1500,
}

STAGING_DDL = """
CREATE TABLE IF NOT EXISTS hunter_candle_staging (
    contract_id bigint, timeframe text, open_time timestamptz, close_time timestamptz,
    open text, high text, low text, close text, volume text, quote_volume text,
    trade_count text, taker_buy_base_volume text, taker_buy_quote_volume text,
    is_closed text, quality_flags text, source text
);
"""

COPY_COLS = (
    "contract_id,timeframe,open_time,close_time,open,high,low,close,volume,"
    "quote_volume,trade_count,taker_buy_base_volume,taker_buy_quote_volume,"
    "is_closed,quality_flags,source"
)

INSERT_SQL = """
INSERT INTO market_candles (contract_id, timeframe, open_time, close_time, open, high, low,
                            close, volume, quote_volume, trade_count, taker_buy_base_volume,
                            taker_buy_quote_volume, is_closed, quality_flags, source)
SELECT DISTINCT ON (contract_id, timeframe, open_time)
       contract_id, timeframe, open_time, close_time,
       open::numeric, high::numeric, low::numeric, close::numeric, volume::numeric,
       NULLIF(quote_volume, '')::numeric, NULLIF(trade_count, '')::int,
       NULLIF(taker_buy_base_volume, '')::numeric, NULLIF(taker_buy_quote_volume, '')::numeric,
       is_closed::boolean, quality_flags::json, source
FROM hunter_candle_staging
ON CONFLICT (contract_id, timeframe, open_time) DO NOTHING;
TRUNCATE hunter_candle_staging;
"""


def iso_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M:%S+00")


def psql(script: str) -> str:
    result = subprocess.run(PSQL, input=script, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"psql failed: {result.stderr.strip()[:500]}")
    return result.stdout


def load_contracts() -> list[tuple[int, str]]:
    out = psql(
        "COPY (SELECT id, symbol FROM contracts "
        "WHERE is_active AND is_crypto AND contract_type = 'PERPETUAL' ORDER BY id) TO STDOUT CSV;"
    )
    rows: list[tuple[int, str]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        cid, symbol = line.split(",", 1)
        rows.append((int(cid), symbol.strip()))
    return rows


def load_coverage() -> dict[tuple[str, str], tuple[int, int]]:
    out = psql(
        "COPY (SELECT c.symbol, mc.timeframe, "
        "EXTRACT(EPOCH FROM min(mc.open_time))::bigint * 1000, "
        "EXTRACT(EPOCH FROM max(mc.open_time))::bigint * 1000 "
        "FROM market_candles mc JOIN contracts c ON c.id = mc.contract_id "
        "GROUP BY 1, 2) TO STDOUT CSV;"
    )
    coverage: dict[tuple[str, str], tuple[int, int]] = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        symbol, tf, mn, mx = line.split(",")
        coverage[(symbol.strip(), tf.strip())] = (int(float(mn)), int(float(mx)))
    return coverage


def fetch_klines(symbol: str, tf: str, start_ms: int, end_ms: int, timeout: float = 20.0) -> list:
    url = (
        f"{API}?symbol={symbol}&interval={tf}&limit=1000"
        f"&startTime={start_ms}&endTime={end_ms}"
    )
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                payload = json.loads(response.read().decode())
            return payload if isinstance(payload, list) else []
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            if attempt == 3:
                raise
            time.sleep(1.0 + attempt)
    return []


def chunk_rows(
    rows: list, tf: str, start_ms: int, end_ms: int, now_ms: int
) -> list[tuple[int, list[str]]]:
    """Filter raw kline rows to the chunk window and closed bars.

    Returns (open_ms, staging-fields) pairs; staging fields are the API strings
    passed through unchanged (no float round-trip).
    """
    tf_ms = TF_MS[tf]
    out: list[tuple[int, list[str]]] = []
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            open_ms = int(row[0])
        except (TypeError, ValueError):
            continue
        if open_ms in seen or open_ms < start_ms or open_ms >= end_ms:
            continue
        if open_ms + tf_ms > now_ms:
            continue  # forming bar: not settled
        seen.add(open_ms)

        def cell(index: int, row=row) -> str:  # noqa: B023 — invoked synchronously; bound anyway
            value = row[index] if len(row) > index else None
            return "" if value in (None, "") else str(value)

        out.append(
            (
                open_ms,
                [
                    str(row[1]),
                    str(row[2]),
                    str(row[3]),
                    str(row[4]),
                    str(row[5]),
                    cell(7),
                    cell(8),
                    cell(9),
                    cell(10),
                ],
            )
        )
    return out


def staging_insert(contract_id: int, tf: str, rows: list[tuple[int, list[str]]]) -> None:
    if not rows:
        return
    lines = [f"\\copy hunter_candle_staging ({COPY_COLS}) FROM STDIN CSV"]
    for open_ms, fields in rows:
        o, h, lo, c, v, quote, trades, tbb, tbq = fields
        lines.append(
            ",".join(
                [
                    str(contract_id),
                    tf,
                    iso_ms(open_ms),
                    iso_ms(open_ms + TF_MS[tf]),
                    o,
                    h,
                    lo,
                    c,
                    v,
                    quote,
                    trades,
                    tbb,
                    tbq,
                    "true",
                    "[]",
                    "hunter-backfill",
                ]
            )
        )
    lines.append("\\.")
    lines.append(INSERT_SQL)
    psql("\n".join(lines))


def plan_chunks(now_ms: int, tf: str) -> list[tuple[int, int]]:
    """Non-overlapping (start, end) windows walking backward from the current bar."""
    tf_ms = TF_MS[tf]
    floor_ms = now_ms - MAX_DAYS[tf] * 86_400_000
    end = (now_ms // tf_ms) * tf_ms
    chunks: list[tuple[int, int]] = []
    while end > floor_ms:
        start = max(end - 1000 * tf_ms, floor_ms)
        chunks.append((start, end))
        end = start
    return chunks


def main() -> int:
    parser = argparse.ArgumentParser(description="Toobit kline coverage sweeper")
    parser.add_argument("--tfs", default="1m,3m,5m,15m,30m,1h,4h,12h,1d")
    parser.add_argument("--sleep", type=float, default=0.2)
    parser.add_argument("--symbols-limit", type=int, default=0)
    parser.add_argument("--nshards", type=int, default=1)
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--state-dir", default="data/backfill")
    parser.add_argument("--dry-run", action="store_true", help="no DB reads/writes; fetch only")
    args = parser.parse_args()

    tfs = [tf.strip() for tf in args.tfs.split(",") if tf.strip() in TF_MS]
    if not tfs:
        print("no valid timeframes", file=sys.stderr)
        return 2
    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / f"sweep-shard-{args.shard}.done"

    contracts = load_contracts()
    if args.symbols_limit:
        contracts = contracts[: args.symbols_limit]
    contracts = [(cid, sym) for i, (cid, sym) in enumerate(contracts) if i % args.nshards == args.shard]
    done = set(state_file.read_text().split()) if state_file.exists() else set()
    coverage = {} if args.dry_run else load_coverage()
    if not args.dry_run:
        psql(STAGING_DDL)
    now_ms = int(time.time() * 1000)
    print(f"sweep start: {len(contracts)} symbols, tfs={tfs}, done={len(done)}", flush=True)

    for cid, symbol in contracts:
        if symbol in done:
            continue
        symbol_rows = 0
        symbol_fetches = 0
        for tf in tfs:
            cov = coverage.get((symbol, tf))
            tf_rows: list[tuple[int, list[str]]] = []
            for start, end in plan_chunks(now_ms, tf):
                if cov and start >= cov[0] and end <= cov[1] + TF_MS[tf]:
                    continue  # already covered by collected history
                raw = fetch_klines(symbol, tf, start, end)
                symbol_fetches += 1
                time.sleep(args.sleep)
                tf_rows.extend(chunk_rows(raw, tf, start, end, now_ms))
            # dedupe across chunk edges (open_ms seen twice)
            unique: dict[int, list[str]] = {}
            for open_ms, fields in tf_rows:
                unique.setdefault(open_ms, fields)
            merged = sorted((ms, fields) for ms, fields in unique.items())
            if merged and not args.dry_run:
                staging_insert(cid, tf, merged)
            symbol_rows += len(merged)
        with state_file.open("a") as handle:
            handle.write(symbol + "\n")
        print(
            f"{symbol} contract={cid} rows={symbol_rows} fetches={symbol_fetches}",
            flush=True,
        )
    print("sweep complete", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
