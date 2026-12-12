#!/usr/bin/env python3
"""Hunter validation battery runner for the Production server (stdlib only).

Exports closed candles for all active crypto perpetuals of one timeframe from
the production Postgres (via ``docker exec ... psql``), replays the production
P1+P2 decision modules over them (hunter.validation.replay), and writes full
battery reports (time splits, walk-forward, regimes, double-cost, net-RR
sensitivity, symbol holdouts, gate funnel) as JSON.

Run on the prod host, e.g.:
    python3 /opt/titan/scripts/hunter_validation_battery.py --tf 1h
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime

REPO = os.environ.get("TITAN_REPO", "/opt/titan")
sys.path.insert(0, os.path.join(REPO, "src"))

from titan.hunter.research.moves import Candle  # noqa: E402
from titan.hunter.trigger.gates import parse_csv_ints  # noqa: E402
from titan.hunter.validation.battery import (  # noqa: E402
    TimedEpisode,
    TimedSignal,
    battery_report,
    timed_episodes,
    timed_signals,
    write_signal_dump,
)
from titan.hunter.validation.replay import (  # noqa: E402
    MIN_NET_RR,
    ReplayConfig,
    ReplayResult,
    replay_symbol,
)

HORIZON_HOURS = {"5m": 2.0, "15m": 2.0, "1h": 8.0}

EXPORT_SQL = """SELECT c.symbol,
       (EXTRACT(EPOCH FROM m.open_time) * 1000)::bigint AS open_ms,
       m.open, m.high, m.low, m.close, m.volume
FROM market_candles m
JOIN contracts c ON c.id = m.contract_id
WHERE m.timeframe = '{tf}' AND m.is_closed
  AND c.is_active AND c.is_crypto AND c.contract_type = 'PERPETUAL'
ORDER BY c.symbol, m.open_time;"""


def export_csv(tf: str, path: str) -> None:
    inner = EXPORT_SQL.format(tf=tf).rstrip().rstrip(";")
    sql = f"\\copy ({inner}) TO STDOUT WITH CSV"
    with open(path, "w", newline="") as fh:
        proc = subprocess.Popen(
            ["docker", "exec", "-i", "titan-postgres-1", "psql", "-U", "titan",
             "-d", "titan", "-v", "ON_ERROR_STOP=1", "-c", sql],
            stdout=fh, stderr=subprocess.PIPE, text=True,
        )
        _, err = proc.communicate()
    if proc.returncode != 0:
        raise SystemExit(f"psql export failed: {err[-800:]}")


def load_reference(path: str, since_ms: int = 0, until_ms: int = 0) -> list[tuple[int, float]]:
    """Pre-scan the symbol-ordered CSV for the BTC reference series."""
    out: list[tuple[int, float]] = []
    with open(path, newline="") as fh:
        for row in csv.reader(fh):
            if len(row) != 7 or not row[0].upper().startswith("BTC"):
                if out:
                    break
                continue
            try:
                ts, close = int(row[1]), float(row[5])
            except ValueError:
                continue
            if since_ms and ts < since_ms:
                continue
            if until_ms and ts >= until_ms:
                continue
            out.append((ts, close))
    return out


def load_by_symbol(path: str, max_bars: int, since_ms: int = 0, until_ms: int = 0):
    """Stream the symbol-ordered CSV; yield (symbol, candles).

    ``since_ms``/``until_ms`` (UTC, half-open) restrict the analysis window —
    e.g. one market regime — while the CSV itself stays the full export.
    """
    symbol = None
    rows: list[Candle] = []
    with open(path, newline="") as fh:
        for row in csv.reader(fh):
            if len(row) != 7:
                continue
            sym, open_ms, o, h, lo, c, v = row
            try:
                ts = int(open_ms)
            except ValueError:
                continue  # header or junk line
            if since_ms and ts < since_ms:
                continue
            if until_ms and ts >= until_ms:
                continue
            try:
                candle = Candle(ts, float(o), float(h), float(lo), float(c), float(v))
            except ValueError:
                continue  # header or junk line
            if sym != symbol:
                if symbol is not None:
                    yield symbol, rows[-max_bars:] if max_bars else rows
                symbol, rows = sym, []
            rows.append(candle)
    if symbol is not None:
        yield symbol, rows[-max_bars:] if max_bars else rows


def run(tf: str, vol_ratios: list[float], out_dir: str, max_bars: int,
        symbols_limit: int, skip_export: bool, tag: str = "",
        entry_style: str = "retest", management: str = "none",
        allow_momentum: bool = False, btc_filter: bool = False,
        time_expiry: bool = True, dump_signals: bool = False,
        min_net_rr: float = 0.0, skip_hours: str = "",
        skip_weekdays: str = "", since_ms: int = 0,
        until_ms: int = 0) -> None:
    os.makedirs(out_dir, exist_ok=True)
    csv_path = os.path.join(out_dir, f"battery-{tf}.csv")
    if not skip_export or not os.path.exists(csv_path):
        print(f"[export] {tf} -> {csv_path}", flush=True)
        export_csv(tf, csv_path)
    size = os.path.getsize(csv_path) / 1e6
    print(f"[export] {size:.1f} MB", flush=True)

    horizon = HORIZON_HOURS.get(tf, 2.0)
    skip_h = parse_csv_ints(skip_hours)
    skip_d = parse_csv_ints(skip_weekdays)
    configs = {
        vr: ReplayConfig(timeframe=tf, horizon_hours=horizon, vol_ratio_min=vr,
                         entry_style=entry_style, management=management,
                         allow_momentum=allow_momentum, btc_filter=btc_filter,
                         time_expiry=time_expiry,
                         min_net_rr=min_net_rr if min_net_rr > 0 else MIN_NET_RR,
                         skip_hours_utc=skip_h, skip_weekdays_utc=skip_d)
        for vr in vol_ratios
    }
    ref_series = load_reference(csv_path, since_ms, until_ms) if btc_filter else None
    if btc_filter:
        print(f"[ref] BTC series: {len(ref_series or [])} bars", flush=True)
    sigs: dict[float, list[TimedSignal]] = {vr: [] for vr in vol_ratios}
    eps: dict[float, list[TimedEpisode]] = {vr: [] for vr in vol_ratios}
    funnel: dict[float, ReplayResult] = {vr: ReplayResult() for vr in vol_ratios}
    ref_closes: list[tuple[int, float]] = []
    n_syms = n_bars = 0
    t0 = time.time()

    for symbol, candles in load_by_symbol(csv_path, max_bars, since_ms, until_ms):
        n_syms += 1
        n_bars += len(candles)
        if symbol.upper().startswith("BTC"):
            ref_closes = [(c.open_ms, c.close) for c in candles]
        open_ms = [c.open_ms for c in candles]
        for vr, cfg in configs.items():
            result = replay_symbol(candles, cfg, ref_series=ref_series)
            funnel[vr].add_funnel(result)
            sigs[vr].extend(timed_signals(symbol, result, open_ms))
            eps[vr].extend(timed_episodes(symbol, result, open_ms))
        if n_syms % 25 == 0:
            dt = time.time() - t0
            print(f"[replay] {n_syms} symbols, {n_bars} bars, "
                  f"{sum(len(s) for s in sigs.values())} signals, {dt:.0f}s", flush=True)
        if symbols_limit and n_syms >= symbols_limit:
            break

    if not ref_closes:
        print("[warn] no BTC reference series found; regime section will be skipped", flush=True)

    if dump_signals:
        for vr in vol_ratios:
            dump_path = os.path.join(out_dir, f"battery-{tf}{tag}-signals-{vr}.csv")
            write_signal_dump(dump_path, sigs[vr])
            print(f"[dump] {len(sigs[vr])} signals -> {dump_path}", flush=True)
        if ref_closes:
            ref_path = os.path.join(out_dir, f"battery-{tf}{tag}-btcref.csv")
            with open(ref_path, "w", newline="") as fh:
                csv.writer(fh).writerows([("open_ms", "close")] + list(ref_closes))
            print(f"[dump] BTC ref -> {ref_path}", flush=True)

    summary_path = os.path.join(out_dir, f"battery-{tf}{tag}-summary.json")
    all_reports = {}
    for vr, cfg in configs.items():
        report = battery_report(sigs[vr], eps[vr], cfg, ref_closes=ref_closes or None)
        report["funnel_totals"] = {
            "episodes": len(eps[vr]),
            "gate_moving": funnel[vr].gate_moving,
            "gate_pressure": funnel[vr].gate_pressure,
            "gate_pa": funnel[vr].gate_pa,
            "gate_evidence": funnel[vr].gate_evidence,
            "gate_drift": funnel[vr].gate_drift,
            "gate_plan": funnel[vr].gate_plan,
            "gate_consumed": funnel[vr].gate_consumed,
            "gate_time": funnel[vr].gate_time,
            "gate_zone": funnel[vr].gate_zone,
            "unfilled": funnel[vr].unfilled,
        }
        report["run"] = {"tf": tf, "vol_ratio_min": vr, "symbols": n_syms,
                         "bars": n_bars, "seconds": round(time.time() - t0, 1),
                         "entry_style": entry_style, "management": management,
                         "allow_momentum": allow_momentum, "btc_filter": btc_filter,
                         "time_expiry": time_expiry,
                         "min_net_rr": min_net_rr if min_net_rr > 0 else MIN_NET_RR,
                         "skip_hours_utc": list(skip_h),
                         "skip_weekdays_utc": list(skip_d),
                         "since_ms": since_ms, "until_ms": until_ms}
        all_reports[str(vr)] = report
        overall = report.get("overall", {})
        print(f"[vr={vr}] signals={overall.get('signals')} "
              f"win_rate={overall.get('win_rate')} "
              f"expectancy_r_net={overall.get('expectancy_r_net')} "
              f"funnel={report['funnel_totals']}", flush=True)

    with open(summary_path, "w") as fh:
        json.dump(all_reports, fh, indent=1, default=str)
    print(f"[done] wrote {summary_path}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tf", required=True, choices=["5m", "15m", "1h"])
    ap.add_argument("--vol-ratios", default="1.6")
    ap.add_argument("--out-dir", default=os.path.join(REPO, "data/research"))
    ap.add_argument("--max-bars", type=int, default=0, help="keep only the last N bars per symbol")
    ap.add_argument("--symbols-limit", type=int, default=0)
    ap.add_argument("--skip-export", action="store_true")
    ap.add_argument("--tag", default="", help="suffix for the summary filename")
    ap.add_argument("--entry-style", default="retest", choices=["retest", "confirmation"])
    ap.add_argument("--management", default="none", choices=["none", "breakeven", "be_partial"])
    ap.add_argument("--allow-momentum", action="store_true")
    ap.add_argument("--btc-filter", action="store_true",
                    help="only trade with the BTC 24h drift (Market Intelligence gate)")
    ap.add_argument("--no-time-expiry", action="store_true",
                    help="live policy: track until TP or SL (fills on any later "
                         "touch; open trades at data end are CENSORED, not EXPIRED)")
    ap.add_argument("--dump-signals", action="store_true",
                    help="write a per-signal CSV for winner/loser forensics")
    ap.add_argument("--min-net-rr", type=float, default=0.0,
                    help="quality gate: keep only plans with net_rr >= this (0=off)")
    ap.add_argument("--skip-hours", default="",
                    help="quality gate: comma-separated UTC hours to skip (e.g. 4,23)")
    ap.add_argument("--skip-weekdays", default="",
                    help="quality gate: comma-separated UTC weekdays to skip (0=Monday)")
    ap.add_argument("--since", default="",
                    help="window start UTC date YYYY-MM-DD (inclusive)")
    ap.add_argument("--until", default="",
                    help="window end UTC date YYYY-MM-DD (exclusive)")
    args = ap.parse_args()

    def _ms(iso: str) -> int:
        return int(datetime.fromisoformat(iso).replace(tzinfo=UTC).timestamp() * 1000) if iso else 0

    run(args.tf, [float(x) for x in args.vol_ratios.split(",")],
        args.out_dir, args.max_bars, args.symbols_limit, args.skip_export, args.tag,
        args.entry_style, args.management, args.allow_momentum, args.btc_filter,
        not args.no_time_expiry, args.dump_signals,
        args.min_net_rr, args.skip_hours, args.skip_weekdays,
        _ms(args.since), _ms(args.until))


if __name__ == "__main__":
    main()
