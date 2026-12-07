"""Research v2: DAYHUNT coil-break — stop-entry at the coil high BEFORE the move.

v1 bought the ignition bar after it closed (too late). v2 instead places a stop
order at the top of the coil (max high of the lookback) while the market is
coiled; entry executes on the break. Emitted only on the bar the compression
ratio crosses into the coiled state (avoids per-bar duplication).

Same battery: weekly Always-In gate (causal), time-based periods A/B/C,
per-contract dispersion, funding stress on period B.
"""
import json
from collections import defaultdict
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location

import numpy as np
import pandas as pd

from titan.modules.dayhunt.detector import _true_ranges
from titan.modules.sniper.harness import simulate
from titan.modules.sniper.setups import SetupSignal, _net_rr

V3_PATH = "/home/user/titan/scripts/sniper_research_v3.py"
spec = spec_from_file_location("sniper_v3", V3_PATH)
v3 = module_from_spec(spec)
spec.loader.exec_module(v3)

TAKER_FEE = Decimal("0.0006")
SLIPPAGE = Decimal("0.0002")
MIN_NET_RR = Decimal("4.0")

PERIODS = [("A", "2022-10-01", "2024-01-01"),
           ("B", "2024-01-01", "2025-07-01"),
           ("C", "2025-07-01", "2027-01-01")]
COMPRESSION_MAX = 0.75
LOOKBACK = 20
TARGET_MULT = Decimal("4.5")

frames = v3.load("/home/user/titan/data/candles_1d_all.csv.gz")
print("contracts:", len(frames))


def coil_break_signal(frame, index, *, direction):
    long = direction == "LONG"
    trs = _true_ranges(frame)
    if index < 60:
        return None
    atr10 = float(trs[index - 10:index + 1].mean())
    atr60 = float(trs[index - 60:index + 1].mean())
    atr20 = float(trs[index - 20:index + 1].mean())
    if atr60 <= 0 or atr20 <= 0:
        return None
    ratio = atr10 / atr60
    if ratio > COMPRESSION_MAX:
        return None
    # only on the transition bar into the coiled state
    if index < 61:
        return None
    atr10_prev = float(trs[index - 11:index].mean())
    atr60_prev = float(trs[index - 61:index].mean())
    if atr60_prev <= 0 or atr10_prev / atr60_prev <= COMPRESSION_MAX:
        return None
    hi = frame["high"].to_numpy(dtype=float)
    lo = frame["low"].to_numpy(dtype=float)
    if long:
        coil_hi = float(hi[index - LOOKBACK:index + 1].max())
        coil_lo = float(lo[index - LOOKBACK:index + 1].min())
        entry = Decimal(str(coil_hi + 1e-12))
        stop = Decimal(str(coil_lo - 0.25 * atr20))
        risk = entry - stop
        target = entry + risk * TARGET_MULT
    else:
        coil_hi = float(hi[index - LOOKBACK:index + 1].max())
        coil_lo = float(lo[index - LOOKBACK:index + 1].min())
        entry = Decimal(str(coil_lo - 1e-12))
        stop = Decimal(str(coil_hi + 0.25 * atr20))
        risk = stop - entry
        target = entry - risk * TARGET_MULT
    if risk <= 0:
        return None
    net = _net_rr(entry, stop, target)
    if net < MIN_NET_RR:
        return None
    return SetupSignal(
        "DAYHUNT_COILBREAK", direction, index, entry, stop, target, net,
        ("dayhunt_coilbreak", f"coil={ratio:.2f}"),
    )


def evaluate(direction: str, *, gated: bool) -> None:
    per = defaultdict(list)
    contract_net = defaultdict(float)
    total = []
    for symbol, frame in frames.items():
        if len(frame) < 180:
            continue
        gate = v3.weekly_gate_map(frame)
        n = len(frame)
        for i in range(60, n):
            if gated:
                trend = gate[i] if gate is not None else None
                if trend != ("UP" if direction == "LONG" else "DOWN"):
                    continue
            sig = coil_break_signal(frame, i, direction=direction)
            if sig is None:
                continue
            t = simulate(frame, sig)
            if t is None:
                continue
            total.append(t)
            contract_net[symbol] += t.r_multiple
            ts = frame.index[i]
            for label, start, end in PERIODS:
                if pd.Timestamp(start, tz="UTC") <= ts < pd.Timestamp(end, tz="UTC"):
                    per[label].append(t)
    nets = np.array(list(contract_net.values()))
    print(f"===== DAYHUNT_COILBREAK {direction} gated={gated} =====")
    print("total:", json.dumps(v3.metrics(total)))
    for label, _, _ in PERIODS:
        print(f"{label}:", json.dumps(v3.metrics(per[label])))
    middle = per["B"]
    for label, rate in [("0.004%/8h", 0.00004), ("stress", 0.0001)]:
        print(f"B funding {label}:", json.dumps(v3.fold_metrics_rs(v3.funding_drag(middle, rate))))
    print("per-contract:", json.dumps({
        "contracts": int(len(nets)),
        "profitable": int((nets > 0).sum()) if len(nets) else 0,
        "mean": round(float(nets.mean()), 2) if len(nets) else 0.0,
        "median": round(float(np.median(nets)), 2) if len(nets) else 0.0,
    }))


for direction in ("LONG", "SHORT"):
    for gated in (True, False):
        evaluate(direction, gated=gated)
