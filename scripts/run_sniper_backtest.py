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
    "BASELINE_TREND_SHORT": None,  # sentinel, see baseline_short()
    "BASELINE_TREND_LONG": None,   # sentinel, see baseline_long()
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


def baseline_long(frame, states, index):
    """Baseline: any bull signal bar in UP structure, RR>=4 with ATR-based exits."""
    from decimal import Decimal

    from titan.modules.sniper.setups import SetupSignal, _bull_signal_bar, _net_rr

    st = states[index]
    if st.trend != "UP":
        return None
    o = float(frame["open"].iloc[index])
    h = float(frame["high"].iloc[index])
    lo = float(frame["low"].iloc[index])
    c = float(frame["close"].iloc[index])
    if not _bull_signal_bar(o, h, lo, c):
        return None
    atr = float((frame["high"] - frame["low"]).iloc[max(0, index - 14):index + 1].mean())
    entry = Decimal(str(h + 1e-12))
    stop = Decimal(str(lo - atr * 0.25))
    target = entry + Decimal(str(atr * 4.5))
    net = _net_rr(entry, stop, target)
    if net < Decimal("4.0"):
        return None
    return SetupSignal("BASELINE_TREND_LONG", "LONG", index, entry, stop, target, net, ("baseline",))


def baseline_short(frame, states, index):
    """Baseline: any bear signal bar in DOWN structure, RR>=4 with ATR-based exits.

    No BOS/retest context filters. Isolates the added value of the
    breakout-retest context vs plain trend shorting.
    """
    from decimal import Decimal

    from titan.modules.sniper.setups import SetupSignal, _bear_signal_bar, _net_rr

    st = states[index]
    if st.trend != "DOWN":
        return None
    o = float(frame["open"].iloc[index])
    h = float(frame["high"].iloc[index])
    lo = float(frame["low"].iloc[index])
    c = float(frame["close"].iloc[index])
    if not _bear_signal_bar(o, h, lo, c):
        return None
    atr = float((frame["high"] - frame["low"]).iloc[max(0, index - 14):index + 1].mean())
    entry = Decimal(str(lo - 1e-12))
    stop = Decimal(str(h + atr * 0.25))
    target = entry - Decimal(str(atr * 4.5))
    net = _net_rr(entry, stop, target)
    if net < Decimal("4.0"):
        return None
    return SetupSignal("BASELINE_TREND_SHORT", "SHORT", index, entry, stop, target, net, ("baseline",))


def metrics(trades: list) -> dict:
    rs = [t.r_multiple for t in trades]
    if not rs:
        return {"n": 0}
    rs_arr = np.array(rs)
    wins = rs_arr[rs_arr > 0]
    losses = rs_arr[rs_arr <= 0]
    gp = float(wins.sum())
    gl = float(-losses.sum())
    holds = np.array([max((t.exit_time - t.entry_time).total_seconds(), 0) for t in trades]) / 86400.0
    timeouts = sum(1 for t in trades if t.outcome == "TIMEOUT")
    return {
        "n": int(len(rs_arr)),
        "win_rate": float((rs_arr > 0).mean()),
        "expectancy_r": float(rs_arr.mean()),
        "profit_factor": float(gp / gl) if gl > 0 else float("inf"),
        "avg_r": float(rs_arr.mean()),
        "avg_hold_days": float(holds.mean()),
        "p90_hold_days": float(np.percentile(holds, 90)),
        "timeout_rate": float(timeouts / len(rs_arr)),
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
                    if det is None:
                        if name == "BASELINE_TREND_SHORT" and direction == "SHORT":
                            sig = baseline_short(frame, states, i)
                        elif name == "BASELINE_TREND_LONG" and direction == "LONG":
                            sig = baseline_long(frame, states, i)
                        else:
                            continue
                    else:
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
