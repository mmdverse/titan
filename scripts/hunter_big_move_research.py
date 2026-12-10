#!/usr/bin/env python3
"""Big-move reverse research runner (P0-3) — stdlib-only, runs on the Production host.

Scans closed candles for significant expansions (5/10/20/50%+ both directions),
extracts what was observable BEFORE each move (volume, compression, trend,
location, and — where rows exist — OI/funding), and compares event windows
against sampled control windows. Output: per-event CSV + summary JSON + a
Persian markdown digest. The results become algorithmic pre-move rules only
where the data actually supports them.

Usage (on the server, from /opt/titan):
  python3 scripts/hunter_big_move_research.py --tfs 5m,15m,1h \
      --thresholds 5,10,20,50 --enrich --out data/research

Tested pure logic lives in src/titan/hunter/research/moves.py (unit-tested).
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import subprocess
import sys
from datetime import UTC, datetime

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, "src"))

from titan.hunter.research.moves import (  # noqa: E402
    BASE_BARS,
    PRE_BARS,
    Candle,
    detect_big_moves,
    pre_move_features,
    sample_control_indices,
    summarize_features,
)

PSQL = [
    "docker", "exec", "-i", "titan-postgres-1", "psql", "-U", "titan", "-d", "titan",
    "-v", "ON_ERROR_STOP=1", "-q", "-A", "-F", ",",
]
DEFAULT_LOOKAHEAD = {"5m": 12, "15m": 8, "30m": 8, "1h": 8, "4h": 6}
FEATURE_KEYS = (
    "vol_ratio", "range_ratio", "range_shrink", "vol_spike_bars",
    "dist_high_24h_pct", "dist_low_24h_pct", "trend_12bar_pct", "trend_48bar_pct",
)


def psql_copy(sql: str) -> str:
    proc = subprocess.run(PSQL + ["-c", sql], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"psql failed: {proc.stderr[:400]}")
    return proc.stdout


def fetch_candles(cid: int, tf: str) -> list[Candle]:
    rows = psql_copy(
        "COPY (SELECT (extract(epoch from open_time)*1000)::bigint, open, high, low, close, volume "
        f"FROM market_candles WHERE contract_id={cid} AND timeframe='{tf}' AND is_closed "
        "ORDER BY open_time) TO STDOUT WITH CSV"
    )
    out: list[Candle] = []
    for line in rows.splitlines():
        parts = line.split(",")
        if len(parts) < 6:
            continue
        try:
            out.append(Candle(
                int(float(parts[0])), float(parts[1]), float(parts[2]),
                float(parts[3]), float(parts[4]), float(parts[5]),
            ))
        except ValueError:
            continue
    return out


RowList = list[tuple[int, float]]


def fetch_enrichment(cid: int, start_ms: int, end_ms: int) -> tuple[RowList, RowList]:
    """(oi rows, funding rows) covering [start-3d, end] — one query per table."""
    lo, hi = (start_ms - 3 * 86_400_000) / 1000.0, end_ms / 1000.0
    oi_rows: list[tuple[int, float]] = []
    fund_rows: list[tuple[int, float]] = []
    try:
        raw = psql_copy(
            "COPY (SELECT (extract(epoch from observed_at)*1000)::bigint, open_interest "
            f"FROM open_interest_history WHERE contract_id={cid} "
            f"AND observed_at >= to_timestamp({lo}) AND observed_at <= to_timestamp({hi}) "
            "ORDER BY observed_at) TO STDOUT WITH CSV"
        )
        for line in raw.splitlines():
            p = line.split(",")
            if len(p) >= 2:
                oi_rows.append((int(float(p[0])), float(p[1])))
        raw = psql_copy(
            "COPY (SELECT (extract(epoch from funding_time)*1000)::bigint, rate "
            f"FROM funding_history WHERE contract_id={cid} "
            f"AND funding_time >= to_timestamp({lo}) AND funding_time <= to_timestamp({hi}) "
            "ORDER BY funding_time) TO STDOUT WITH CSV"
        )
        for line in raw.splitlines():
            p = line.split(",")
            if len(p) >= 2:
                fund_rows.append((int(float(p[0])), float(p[1])))
    except Exception as exc:  # enrichment is best-effort; candles-only still valid
        print(f"    enrich failed for contract {cid}: {exc}", flush=True)
    return oi_rows, fund_rows


def _last_at_or_before(rows: list[tuple[int, float]], ts_ms: int) -> float | None:
    best = None
    for t, v in rows:
        if t <= ts_ms:
            best = v
        else:
            break
    return best


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M")


def main() -> int:
    ap = argparse.ArgumentParser(description="Big-move reverse research")
    ap.add_argument("--tfs", default="5m,15m,1h")
    ap.add_argument("--thresholds", default="5,10,20,50")
    ap.add_argument("--controls", type=int, default=2, help="control windows per event")
    ap.add_argument("--symbols-limit", type=int, default=0)
    ap.add_argument("--enrich", action="store_true", help="attach OI/funding context where rows exist")
    ap.add_argument("--out", default="data/research")
    ap.add_argument("--sleep", type=float, default=0.05)
    args = ap.parse_args()

    tfs = [t.strip() for t in args.tfs.split(",") if t.strip()]
    thresholds = [float(t) for t in args.thresholds.split(",") if t.strip()]
    os.makedirs(args.out, exist_ok=True)

    contracts = []
    raw = psql_copy(
        "COPY (SELECT id, symbol FROM contracts WHERE is_active AND is_crypto "
        "AND contract_type='PERPETUAL' ORDER BY id) TO STDOUT WITH CSV"
    )
    for line in raw.splitlines():
        p = line.split(",")
        if len(p) >= 2:
            contracts.append((int(p[0]), p[1]))
    if args.symbols_limit > 0:
        contracts = contracts[: args.symbols_limit]
    print(f"research: {len(contracts)} contracts × {tfs} × {thresholds}", flush=True)

    csv_files: dict[str, object] = {}
    writers: dict[str, csv.DictWriter] = {}
    fieldnames = (
        ["contract_id", "symbol", "timeframe", "threshold_pct", "direction", "start_time",
         "start_ms", "magnitude_pct", "first_bar_share_pct", "reference_price"]
        + list(FEATURE_KEYS) + ["oi_delta_1h_pct", "oi_avail", "funding_last", "funding_avail"]
    )
    for tf in tfs:
        fh = open(os.path.join(args.out, f"big-moves-{tf}.csv"), "w", newline="")
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        csv_files[tf], writers[tf] = fh, w

    buckets: dict[str, dict] = {}
    scanned_rows = 0
    contracts_with_events = 0

    for ci, (cid, symbol) in enumerate(contracts):
        for tf in tfs:
            candles = fetch_candles(cid, tf)
            scanned_rows += len(candles)
            if len(candles) < PRE_BARS + BASE_BARS + 10:
                continue
            lookahead = DEFAULT_LOOKAHEAD.get(tf, 8)
            had_event = False
            for thr in thresholds:
                events = detect_big_moves(
                    candles, threshold_pct=thr, lookahead=lookahead,
                    pre_bars=PRE_BARS, base_bars=BASE_BARS,
                )
                if not events:
                    continue
                had_event = True
                key = f"{tf}|{thr:g}"
                b = buckets.setdefault(key, {"events": [], "controls": [], "rows": []})
                rng = random.Random(f"{cid}:{tf}:{thr:g}")
                control_idx = sample_control_indices(
                    candles, events, count_per_event=args.controls,
                    lookahead=lookahead, rng=rng,
                )
                control_feats = [pre_move_features(candles, j) for j in control_idx]
                oi_rows: list[tuple[int, float]] = []
                fund_rows: list[tuple[int, float]] = []
                if args.enrich:
                    oi_rows, fund_rows = fetch_enrichment(
                        cid, events[0].start_ms, max(e.start_ms for e in events)
                    )
                for ev in events:
                    oi_pre = _last_at_or_before(oi_rows, ev.start_ms - 3_600_000)
                    oi_now = _last_at_or_before(oi_rows, ev.start_ms)
                    fund = _last_at_or_before(fund_rows, ev.start_ms)
                    row = {
                        "contract_id": cid, "symbol": symbol, "timeframe": tf,
                        "threshold_pct": thr, "direction": ev.direction,
                        "start_time": iso(ev.start_ms), "start_ms": ev.start_ms,
                        "magnitude_pct": round(ev.magnitude_pct, 3),
                        "first_bar_share_pct": round(ev.first_bar_share_pct, 2),
                        "reference_price": ev.reference_price,
                        **{k: round(ev.features.get(k, 0.0), 5) for k in FEATURE_KEYS},
                        "oi_delta_1h_pct": (
                            round((oi_now / oi_pre - 1.0) * 100.0, 3)
                            if oi_pre and oi_now and oi_pre > 0 else ""
                        ),
                        "oi_avail": 1 if (oi_pre and oi_now) else 0,
                        "funding_last": fund if fund is not None else "",
                        "funding_avail": 1 if fund is not None else 0,
                    }
                    b["rows"].append(row)
                    b["events"].append(ev.features)
                    writers[tf].writerow(row)
                b["controls"].extend(control_feats)
            if had_event:
                contracts_with_events += 1
        if (ci + 1) % 25 == 0 or ci + 1 == len(contracts):
            print(f"  scanned {ci + 1}/{len(contracts)} contracts ({scanned_rows} rows)", flush=True)
        if args.sleep:
            import time
            time.sleep(args.sleep)

    for fh in csv_files.values():
        fh.close()

    summary = {
        "generated_at": datetime.now(tz=UTC).isoformat(timespec="seconds"),
        "config": {
            "tfs": tfs, "thresholds": thresholds, "controls_per_event": args.controls,
            "pre_bars": PRE_BARS, "base_bars": BASE_BARS,
            "lookahead": {tf: DEFAULT_LOOKAHEAD.get(tf, 8) for tf in tfs},
            "enrich": bool(args.enrich),
        },
        "coverage": {
            "contracts": len(contracts),
            "contracts_with_events": contracts_with_events,
            "rows_scanned": scanned_rows,
        },
        "by_tf_threshold": {},
    }

    for key, b in sorted(buckets.items()):
        rows = b["rows"]
        entry = {
            "count": len(rows),
            "up": sum(1 for r in rows if r["direction"] == "up"),
            "down": sum(1 for r in rows if r["direction"] == "down"),
            "magnitude_mean_pct": round(sum(r["magnitude_pct"] for r in rows) / len(rows), 3),
            "first_bar_share_mean_pct": round(sum(r["first_bar_share_pct"] for r in rows) / len(rows), 2),
            "features_all": summarize_features(b["events"], b["controls"]),
            "features_up": summarize_features(
                [e for e, r in zip(b["events"], rows, strict=True) if r["direction"] == "up"],
                b["controls"],
            ),
            "features_down": summarize_features(
                [e for e, r in zip(b["events"], rows, strict=True) if r["direction"] == "down"],
                b["controls"],
            ),
        }
        if args.enrich:
            oi_vals = [r["oi_delta_1h_pct"] for r in rows if r["oi_avail"]]
            fund_vals = [r["funding_last"] for r in rows if r["funding_avail"]]
            entry["oi_avail_pct"] = round(100.0 * len(oi_vals) / len(rows), 1)
            entry["oi_delta_1h_mean_pct"] = (
                round(sum(oi_vals) / len(oi_vals), 3) if oi_vals else None
            )
            entry["funding_avail_pct"] = round(100.0 * len(fund_vals) / len(rows), 1)
            entry["funding_mean"] = (
                round(sum(fund_vals) / len(fund_vals), 8) if fund_vals else None
            )
        summary["by_tf_threshold"][key] = entry

    with open(os.path.join(args.out, "big-moves-summary.json"), "w") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)

    # Persian digest
    print("\n=== خلاصهٔ پژوهش حرکات بزرگ ===")
    print(f"قراردادها: {len(contracts)} | دارای رویداد: {contracts_with_events} | "
          f"ردیف اسکن‌شده: {scanned_rows}")
    print("| TF | آستانه | رویداد | بالا/پایین | میانگین بزرگی | سهم کندل اول |")
    print("|---|---|---|---|---|---|")
    for key, e in sorted(summary["by_tf_threshold"].items()):
        tf, thr = key.split("|")
        print(f"| {tf} | {thr}% | {e['count']} | {e['up']}/{e['down']} | "
              f"{e['magnitude_mean_pct']}% | {e['first_bar_share_mean_pct']}% |")
    for key, e in sorted(summary["by_tf_threshold"].items()):
        feats = e.get("features_all", {})
        top = sorted(feats.items(), key=lambda kv: -abs(kv[1].get("lift", 0) - 1.0))[:4]
        if top:
            print(f"\n{key}: بالاترین lift نسبت به کنترل:")
            for name, s in top:
                print(f"  {name}: رویداد={s['event_mean']:.3f} کنترل={s['control_mean']:.3f} "
                      f"lift={s['lift']:.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
