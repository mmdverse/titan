"""Deep backfill of Toobit funding history (public API, id-paginated) for research.

Toobit semantics (verified 2026-12-08 via curl): fromId = UPPER bound on record id;
returns the `limit` NEWEST records with id <= fromId, descending; page back with
cursor = min_seen_id - 1. Start at GLOBAL_MAX_ID, walk back to MIN_ID (~2024-05).

Sharding: --nshards N --shard i splits the symbol list round-robin; each shard
writes /home/user/dayhunt/funding-deep-shard-<i>.csv and a done-list state file.
Merge downstream by funding_id (unique). Resumable per shard.
"""
import argparse
import csv
import json
import time
import urllib.request
from pathlib import Path

DATA = Path("/home/user/1d-export-20261208.csv")
SLEEP_S = 0.28
GLOBAL_MAX_ID = 3_000_000
MIN_ID = 100_000
NOW_MS = int(time.time() * 1000)

parser = argparse.ArgumentParser()
parser.add_argument("--nshards", type=int, default=1)
parser.add_argument("--shard", type=int, default=0)
args = parser.parse_args()

OUT = Path(f"/home/user/dayhunt/funding-deep-shard-{args.shard}.csv")
STATE = Path(f"/home/user/dayhunt/state/funding-backfill-shard-{args.shard}.done")
LEGACY_STATE = Path("/home/user/dayhunt/state/funding-backfill.done")
LOG_EVERY = 20

def symbols() -> list[str]:
    seen, out = set(), []
    with DATA.open() as f:
        for row in csv.DictReader(f):
            if row["symbol"] not in seen:
                seen.add(row["symbol"])
                out.append(row["symbol"])
    return [s for i, s in enumerate(out) if i % args.nshards == args.shard]

def fetch(symbol: str, from_id: int):
    url = f"https://api.toobit.com/api/v1/futures/historyFundingRate?symbol={symbol}&fromId={from_id}&limit=100"
    last = None
    for backoff in [0, 1, 2, 4, 8]:
        if backoff:
            time.sleep(backoff)
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                payload = json.loads(r.read().decode("utf-8", "replace"))
            return payload if isinstance(payload, list) else []
        except Exception as exc:
            last = exc
    print(f"ERROR {symbol} fromId={from_id}: {last}", flush=True)
    return None

def done_set() -> set[str]:
    done = set(STATE.read_text().split()) if STATE.exists() else set()
    # the earlier single-worker run already wrote these; reuse to avoid refetch
    if LEGACY_STATE.exists():
        done |= set(LEGACY_STATE.read_text().split())
    return done

def main():
    done = done_set()
    todo = [s for s in symbols() if s not in done]
    print(f"shard {args.shard}/{args.nshards}: remaining {len(todo)}", flush=True)
    new_file = not OUT.exists()
    with OUT.open("a", newline="") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["symbol", "funding_id", "settle_time", "settle_rate", "period"])
        calls = 0
        for sym in todo:
            cursor = GLOBAL_MAX_ID
            rows_out: list[tuple] = []
            page = None
            while cursor > MIN_ID:
                page = fetch(sym, cursor)
                calls += 1
                if calls % LOG_EVERY == 0:
                    print(f"calls={calls} sym={sym} cursor={cursor}", flush=True)
                if page is None:
                    break
                if not page:
                    break
                min_id = min(int(r["id"]) for r in page)
                for r in page:
                    settle = int(r["settleTime"])
                    if settle < NOW_MS:
                        rows_out.append((sym, r["id"], settle, r["settleRate"], r.get("period")))
                if min_id <= MIN_ID:
                    break
                cursor = min_id - 1
                time.sleep(SLEEP_S)
            if page is None:
                continue
            for row in rows_out:
                w.writerow(row)
            f.flush()
            with STATE.open("a") as sf:
                sf.write(sym + "\n")
            print(f"DONE {sym} rows={len(rows_out)}", flush=True)
    print("ALL DONE", flush=True)

if __name__ == "__main__":
    main()
