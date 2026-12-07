"""Fold-by-time validation + funnel diagnostics for Sniper setups.

Chronological 3-fold split per symbol (requires >= 180 bars).
Reports per setup/direction/fold: n, win_rate, profit_factor, expectancy_r.
Also per-contract dispersion for BREAKOUT_RETEST SHORT and an H2 funnel.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict

import numpy as np
import pandas as pd

from titan.modules.sniper.harness import simulate
from titan.modules.sniper.setups import detect_breakout_retest, detect_failed_breakout, detect_h2_pullback
from titan.modules.sniper.structure import evaluate_structure

DETECTORS = {
    "H2_PULLBACK": detect_h2_pullback,
    "BREAKOUT_RETEST": detect_breakout_retest,
    "FAILED_BREAKOUT": detect_failed_breakout,
}


def metrics(trades: list) -> dict:
    rs = np.array([t.r_multiple for t in trades], dtype=float)
    if len(rs) == 0:
        return {"n": 0}
    wins, losses = rs[rs > 0], rs[rs <= 0]
    gp, gl = wins.sum(), -losses.sum()
    holds = np.array([max((t.exit_time - t.entry_time).total_seconds(), 0) for t in trades]) / 86400.0
    timeouts = sum(1 for t in trades if t.outcome == "TIMEOUT")
    return {
        "n": int(len(rs)),
        "win_rate": float((rs > 0).mean()),
        "profit_factor": float(gp / gl) if gl > 0 else float("inf"),
        "expectancy_r": float(rs.mean()),
        "avg_hold_days": float(holds.mean()),
        "p90_hold_days": float(np.percentile(holds, 90)),
        "timeout_rate": float(timeouts / len(rs)),
        "total_r": float(rs.sum()),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    parser.add_argument("--timeframe", required=True)
    parser.add_argument("--k", type=int, default=2)
    args = parser.parse_args()

    df = pd.read_csv(args.data, compression="gzip" if args.data.endswith(".gz") else "infer")
    df["open_time"] = pd.to_datetime(df["open_time"], utc=True)
    frames: dict[str, pd.DataFrame] = {}
    for symbol, grp in df.groupby("symbol"):
        f = grp.set_index("open_time").sort_index()
        frames[symbol] = f[["open", "high", "low", "close", "volume", "quote_volume"]].astype(float)

    fold_trades: dict[tuple[str, str, int], list] = defaultdict(list)
    contract_net: dict[tuple[str, str], float] = defaultdict(float)
    contract_n: dict[tuple[str, str], int] = defaultdict(int)
    funnel: dict[str, int] = defaultdict(int)

    for symbol, frame in frames.items():
        if len(frame) < 180:
            continue
        n = len(frame)
        edges = [int(n * q) for q in (0, 1 / 3, 2 / 3, 1)]
        states = evaluate_structure(frame, k=args.k)
        for i in range(60, n):
            st = states[i]
            funnel["bars"] += 1
            if st.trend != "DOWN":
                continue
            funnel["trend_down"] += 1
            o = float(frame["open"].iloc[i])
            h = float(frame["high"].iloc[i])
            lo = float(frame["low"].iloc[i])
            c = float(frame["close"].iloc[i])
            if c < o and (h - c) / max(h - lo, 1e-12) >= 0.6:
                funnel["bear_signal_bar"] += 1
        for direction in ("LONG", "SHORT"):
            for name, det in DETECTORS.items():
                for i in range(60, n):
                    fold = 0 if i < edges[1] else (1 if i < edges[2] else 2)
                    sig = det(frame, states, i, direction=direction)
                    if sig is None:
                        continue
                    trade = simulate(frame, sig)
                    if trade is None:
                        continue
                    fold_trades[(name, direction, fold)].append(trade)
                    if name == "BREAKOUT_RETEST":
                        contract_net[(symbol, direction)] += trade.r_multiple
                        contract_n[(symbol, direction)] += 1

    print(f"timeframe={args.timeframe} symbols={len(frames)}")
    print("=== folds ===")
    out: dict[str, dict[str, dict]] = defaultdict(dict)
    for (name, direction, fold), trades in sorted(fold_trades.items()):
        out[f"{name}|{direction}"][f"fold{fold + 1}"] = metrics(trades)
    print(json.dumps(out, indent=2))
    for direction in ("LONG", "SHORT"):
        print(f"=== BREAKOUT_RETEST {direction} per-contract ===")
        nets = [v for (s_, d_), v in contract_net.items() if d_ == direction]
        ns = [contract_n[(s_, d_)] for s_, d_ in [(s_, d_) for (s_, d_) in contract_net if d_ == direction]]
        if nets:
            net = np.array(nets)
            print(json.dumps({
                "contracts": int(len(net)),
                "contracts_profitable": int((net > 0).sum()),
                "net_r_mean": float(net.mean()),
                "net_r_median": float(np.median(net)),
                "net_r_std": float(net.std()),
                "trades_per_contract_median": float(np.median(ns)) if ns else 0,
            }, indent=2))
    print("=== H2 funnel (SHORT) ===")
    print(json.dumps(dict(funnel), indent=2))


if __name__ == "__main__":
    main()
