"""Research v3: frequency-oriented NEW setup candidates, same gate battery.

Candidates (tested with the causal weekly Always-In gate, the production rule):
  MOMENTUM_V2      structure UP + bull signal bar closing in top 20% + rel volume >= 1.3
  PULLBACK_V2      structure UP + >=2 counter closes since last swing high + bull signal bar at/above EMA20
  COMPRESSION_V2   structure UP + break above an inside bar whose range <= 70% of 10-bar avg range
Baseline (context-free) is recomputed in the same folds/eras for reference.
"""
from __future__ import annotations

import json
from collections import defaultdict
from decimal import Decimal

import numpy as np
import pandas as pd

from titan.modules.sniper.harness import simulate
from titan.modules.sniper.setups import SetupSignal, _bull_signal_bar, _net_rr, detect_breakout_retest
from titan.modules.sniper.structure import evaluate_structure

TAKER_FEE = Decimal("0.0006")
SLIPPAGE = Decimal("0.0002")
MIN_NET_RR = Decimal("4.0")


def load(path):
    df = pd.read_csv(path, compression="gzip")
    df["open_time"] = pd.to_datetime(df["open_time"], utc=True)
    out = {}
    for symbol, group in df.groupby("symbol"):
        frame = group.set_index("open_time").sort_index()
        out[symbol] = frame[["open","high","low","close","volume","quote_volume"]].astype(float)
    return out


def weekly_gate_map(frame):
    weekly = frame.resample("W-SUN", label="left", closed="left").agg({
        "open": "first", "high": "max", "low": "min", "close": "last",
        "volume": "sum", "quote_volume": "sum",
    }).dropna()
    if len(weekly) < 10:
        return None
    states = evaluate_structure(weekly, k=2)
    avail = weekly.index + pd.Timedelta(days=7)
    return pd.Series([s.trend for s in states], index=avail).reindex(frame.index, method="ffill").tolist()


ERAS = [
    ("A", "2022-10-01", "2024-01-01"),
    ("B", "2024-01-01", "2025-07-01"),
    ("C", "2025-07-01", "2027-01-01"),
]


def metrics(trades):
    if not trades:
        return {"n": 0}
    rs = np.array([t.r_multiple for t in trades], dtype=float)
    wins, losses = rs[rs > 0], rs[rs <= 0]
    gp, gl = wins.sum(), -losses.sum()
    holds = np.array([max((t.exit_time - t.entry_time).total_seconds(), 0) for t in trades]) / 86400.0
    return {"n": int(len(rs)), "win_rate": round(float((rs > 0).mean()), 4),
            "profit_factor": round(float(gp / gl), 4) if gl > 0 else float("inf"),
            "expectancy_r": round(float(rs.mean()), 4),
            "avg_hold_days": round(float(holds.mean()), 2)}


def funding_drag(trades, rate):
    out = []
    for t in trades:
        entry, stop = float(t.entry), float(t.stop)
        risk = entry - stop
        if risk <= 0:
            out.append(t.r_multiple)
            continue
        periods = max((t.exit_time - t.entry_time).total_seconds(), 0) / 86400.0 * 3.0
        out.append(t.r_multiple - entry * rate * periods / risk)
    return out


def fold_metrics_rs(rs_list):
    rs = np.array(list(rs_list), dtype=float)
    if len(rs) == 0:
        return {"n": 0}
    wins, losses = rs[rs > 0], rs[rs <= 0]
    gp, gl = wins.sum(), -losses.sum()
    return {"n": int(len(rs)), "win_rate": round(float((rs > 0).mean()), 4),
            "profit_factor": round(float(gp / gl), 4) if gl > 0 else float("inf"),
            "expectancy_r": round(float(rs.mean()), 4)}


def det_momentum(frame, states, index, *, direction):
    long = direction == "LONG"
    st = states[index]
    if long and st.trend != "UP":
        return None
    if not long and st.trend != "DOWN":
        return None
    op, hi, lo, cl = (float(frame[k].iloc[index]) for k in ("open", "high", "low", "close"))
    rng = max(hi - lo, 1e-12)
    if long:
        strong = cl > op and (cl - lo) / rng >= 0.8
    else:
        strong = cl < op and (hi - cl) / rng >= 0.8
    if not strong:
        return None
    vol = frame["volume"].iloc[max(0, index - 20):index + 1].to_numpy(dtype=float)
    if len(vol) == 20 and vol[:-1].mean() > 0 and vol[-1] < 1.3 * vol[:-1].mean():
        return None
    atr = float((frame["high"] - frame["low"]).iloc[max(0, index - 14):index + 1].mean())
    entry = Decimal(str(hi + 1e-12) if long else str(lo - 1e-12))
    stop = Decimal(str(lo - atr * 0.25) if long else str(hi + atr * 0.25))
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    target = entry + (entry - stop) * Decimal("4.5") if long else entry - (stop - entry) * Decimal("4.5")
    net = _net_rr(entry, stop, target)
    if net < MIN_NET_RR:
        return None
    return SetupSignal("MOMENTUM_V2", direction, index, entry, stop, target, net, ("pv2_momentum",))


def det_pullback(frame, states, index, *, direction):
    long = direction == "LONG"
    st = states[index]
    if long and st.trend != "UP":
        return None
    if not long and st.trend != "DOWN":
        return None
    op, hi, lo, cl = (float(frame[k].iloc[index]) for k in ("open", "high", "low", "close"))
    closes = frame["close"].to_numpy(dtype=float)
    ema20 = pd.Series(closes).ewm(span=20, adjust=False).mean().to_numpy()[index]
    # count consecutive counter closes before this bar
    counter = 0
    j = index - 1
    while j >= 0:
        if long and closes[j] < closes[j - 1] if j >= 1 else False:
            counter += 1
            j -= 1
        elif not long and closes[j] > closes[j - 1] if j >= 1 else False:
            counter += 1
            j -= 1
        else:
            break
    if counter < 2:
        return None
    if long:
        if not (_bull_signal_bar(op, hi, lo, cl) and cl >= ema20 * 0.995):
            return None
        leg_low = float(frame["low"].iloc[max(0, index - 10):index + 1].min())
        entry, stop = Decimal(str(hi + 1e-12)), Decimal(str(leg_low - 1e-12))
    else:
        if not (_bear_signal_bar(op, hi, lo, cl) and cl <= ema20 * 1.005):
            return None
        leg_high = float(frame["high"].iloc[max(0, index - 10):index + 1].max())
        entry, stop = Decimal(str(lo - 1e-12)), Decimal(str(leg_high + 1e-12))
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    pole = None
    if st.last_swing_high and st.prev_swing_low:
        pole = abs(st.last_swing_high.price - st.prev_swing_low.price)
    atr = float((frame["high"] - frame["low"]).iloc[max(0, index - 14):index + 1].mean())
    if pole is None or pole <= 0:
        pole = 4.5 * atr
    target = entry + Decimal(str(pole)) if long else entry - Decimal(str(pole))
    net = _net_rr(entry, stop, target)
    if net < MIN_NET_RR:
        return None
    return SetupSignal("PULLBACK_V2", direction, index, entry, stop, target, net, ("pv2_pullback",))


def det_compression(frame, states, index, *, direction):
    long = direction == "LONG"
    st = states[index]
    # compression can fire inside an uptrend even if the structure bar itself is RANGE
    recent_up = st.trend == "UP" or (index >= 1 and states[index - 1].trend == "UP")
    if not long and st.trend != "DOWN" and not (index >= 1 and states[index - 1].trend == "DOWN"):
        return None
    if long and not recent_up:
        return None
    if index < 12:
        return None
    ranges = (frame["high"] - frame["low"]).to_numpy(dtype=float)
    avg10 = ranges[index - 11:index - 1].mean()
    mother = ranges[index - 1]
    op, hi, lo, cl = (float(frame[k].iloc[index]) for k in ("open", "high", "low", "close"))
    if mother > 0.7 * avg10:
        return None
    mh, ml = float(frame["high"].iloc[index - 1]), float(frame["low"].iloc[index - 1])
    if long:
        if not (cl > mh and _bull_signal_bar(op, hi, lo, cl)):
            return None
        entry, stop = Decimal(str(hi + 1e-12)), Decimal(str(ml - 1e-12))
    else:
        if not (cl < ml and _bear_signal_bar(op, hi, lo, cl)):
            return None
        entry, stop = Decimal(str(lo - 1e-12)), Decimal(str(mh + 1e-12))
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    atr = float(ranges[max(0, index - 14):index + 1].mean())
    target = entry + Decimal(str(atr * 4.5)) if long else entry - Decimal(str(atr * 4.5))
    net = _net_rr(entry, stop, target)
    if net < MIN_NET_RR:
        return None
    return SetupSignal("COMPRESSION_V2", direction, index, entry, stop, target, net, ("pv2_compression",))


DETECTORS = {"MOMENTUM_V2": det_momentum, "PULLBACK_V2": det_pullback, "COMPRESSION_V2": det_compression,
             "BREAKOUT_RETEST": detect_breakout_retest}

def _bear_signal_bar(o_, h_, l_, c_):
    if not c_ < o_:
        return False
    rng = max(h_ - l_, 1e-12)
    return (h_ - c_) / rng >= 0.6


def main():
    frames = load("data/candles_1d.csv.gz")
    gate_cache = {}
    fold_trades = defaultdict(list)
    era_trades = defaultdict(list)
    contract_net = defaultdict(float)
    for symbol, frame in frames.items():
        if len(frame) < 180:
            continue
        gate = weekly_gate_map(frame)
        if gate is None:
            continue
        gate_cache[symbol] = gate
        states = evaluate_structure(frame, k=2)
        n = len(frame)
        edges = [int(n * q) for q in (0, 1 / 3, 2 / 3, 1)]
        for i in range(60, n):
            if gate[i] != "UP":
                continue
            ts = frame.index[i]
            fold = 0 if i < edges[1] else (1 if i < edges[2] else 2)
            for name, det in DETECTORS.items():
                sig = det(frame, states, i, direction="LONG")
                if sig is None:
                    continue
                t = simulate(frame, sig)
                if t is None:
                    continue
                fold_trades[(name, fold)].append(t)
                contract_net[(name, symbol)] += t.r_multiple
                for label, start, end in ERAS:
                    if pd.Timestamp(start, tz="UTC") <= ts < pd.Timestamp(end, tz="UTC"):
                        era_trades[(name, label)].append(t)

    for name in DETECTORS:
        print(f"===== {name} (weekly UP gate) =====")
        for fold in range(3):
            tr = fold_trades[(name, fold)]
            print(f"fold{fold + 1}:", json.dumps(metrics(tr)))
        for label, _, _ in ERAS:
            print(f"era_{label}: ", json.dumps(metrics(era_trades[(name, label)])))
        f2 = fold_trades[(name, 1)]
        for label, rate in [("0.004%/8h", 0.00004), ("0.009%/8h", 0.00009), ("stress 0.01%/8h", 0.0001)]:
            print(f"fold2 funding {label}:", json.dumps(fold_metrics_rs(funding_drag(f2, rate))))
        nets = np.array([v for (n_, s_), v in contract_net.items() if n_ == name])
        print("per-contract:", json.dumps({
            "contracts": int(len(nets)), "profitable": int((nets > 0).sum()) if len(nets) else 0,
            "mean": round(float(nets.mean()), 2) if len(nets) else 0.0,
            "median": round(float(np.median(nets)), 2) if len(nets) else 0.0,
        }))


if __name__ == "__main__":
    main()
