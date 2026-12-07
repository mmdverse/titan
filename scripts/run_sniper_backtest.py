"""Research backtest runner for the Sniper engine (causal, fees+slippage).

Reads a candle export (CSV, optionally .gz) with columns:
symbol, open_time, open, high, low, close, volume, quote_volume

Outputs JSON metrics to stdout; never writes to production paths.
IS = first 60% of bars per symbol by time; OOS = last 40%.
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


def load(path: str) -> dict[str, pd.DataFrame]:
    reader = lambda: (  # noqa: E731
        pd.read_csv(path, compression="gzip" if path.endswith(".gz") else "infer")
    )
    df = reader()
    df["open_time"] = pd.to_datetime(df["open_time"], utc=True)
    out: dict[str, pd.DataFrame] = {}
    for symbol, group in df.groupby("symbol"):
        frame = group.set_index("open_time").sort_index()
        frame = frame[["open", "high", "low", "close", "volume", "quote_volume"]].astype(float)
        out[symbol] = frame
    return out


def metrics(trades: list) -> dict:
    rs = [t.r_multiple for t in trades]
    if not rs:
        return {"n": 0}
    rs_arr = np.array(rs)
    wins = rs_arr[rs_arr > 0]
    losses = rs_arr[rs_arr <= 0]
    gp = float(wins.sum())
    gl = float(-losses.sum())
    return {
        "n": int(len(rs_arr)),
        "win_rate": float((rs_arr > 0).mean()),
        "expectancy_r": float(rs_arr.mean()),
        "profit_factor": float(gp / gl) if gl > 0 else float("inf"),
        "avg_r": float(rs_arr.mean()),
        "total_r": float(rs_arr.sum()),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    parser.add_argument("--timeframe", required=True)
    args = parser.parse_args()

    frames = load(args.data)
    report: dict = {"timeframe": args.timeframe, "symbols": len(frames), "per_setup": {}}
    agg: dict[tuple[str, str, str], list] = defaultdict(list)  # (setup, direction, split) -> trades
    total_signals = 0
    for _symbol, frame in frames.items():
        if len(frame) < 120:
            continue
        split = int(len(frame) * 0.6)
        for direction in ("LONG", "SHORT"):
            states = evaluate_structure(frame, k=2)
            for name, det in DETECTORS.items():
                for i in range(60, len(frame)):
                    sig = det(frame, states, i, direction=direction)
                    if sig is None:
                        continue
                    total_signals += 1
                    trade = simulate(frame, sig)
                    if trade is None:
                        continue
                    split_tag = "IS" if i < split else "OOS"
                    agg[(name, direction, split_tag)].append(trade)
    out = {}
    for (name, direction, split_tag), trades in sorted(agg.items()):
        out.setdefault(name, {}).setdefault(direction, {})[split_tag] = metrics(trades)
    report["per_setup"] = out
    report["total_signals_raw"] = total_signals
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
