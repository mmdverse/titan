"""Thread 2: era-C dilution by volume tier / listing age.

Splits signals causally: trailing 30d avg quote volume at the signal day ranks
the contract vs all contracts with data that day (tiers: T1=top100, T2=100-250,
T3=rest); and listing age = days since the contract's first available 1d bar
(fresh <120d vs established). Reports weekly-gated LONG variants of the
validated family and the v2 dayhunt candidate to see where era C edge breaks.
"""
import json
from collections import defaultdict
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location

import pandas as pd

from titan.modules.dayhunt.detector import _true_ranges
from titan.modules.sniper.harness import simulate
from titan.modules.sniper.setups import SetupSignal, _net_rr, detect_breakout_retest
from titan.modules.sniper.structure import evaluate_structure

V3_PATH = "/home/user/titan/scripts/sniper_research_v3.py"
spec = spec_from_file_location("sniper_v3", V3_PATH)
v3 = module_from_spec(spec)
spec.loader.exec_module(v3)

PERIOD_C = pd.Timestamp("2025-07-01", tz="UTC")
COMPRESSION_MAX = 0.75
LOOKBACK = 20
MIN_NET_RR = Decimal("4.0")
TARGET_MULT = Decimal("4.5")


def coil_break_signal(frame, index, *, direction):
    long = direction == "LONG"
    trs = _true_ranges(frame)
    if index < 61:
        return None
    atr10 = float(trs[index - 10:index + 1].mean())
    atr60 = float(trs[index - 60:index + 1].mean())
    atr20 = float(trs[index - 20:index + 1].mean())
    if atr60 <= 0 or atr20 <= 0:
        return None
    ratio = atr10 / atr60
    if ratio > COMPRESSION_MAX:
        return None
    atr10_prev = float(trs[index - 11:index].mean())
    atr60_prev = float(trs[index - 61:index].mean())
    if atr60_prev <= 0 or atr10_prev / atr60_prev <= COMPRESSION_MAX:
        return None
    hi = frame["high"].to_numpy(dtype=float)
    lo = frame["low"].to_numpy(dtype=float)
    coil_hi = float(hi[index - LOOKBACK:index + 1].max())
    coil_lo = float(lo[index - LOOKBACK:index + 1].min())
    if long:
        entry = Decimal(str(coil_hi + 1e-12))
        stop = Decimal(str(coil_lo - 0.25 * atr20))
        risk = entry - stop
        target = entry + risk * TARGET_MULT
    else:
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


frames = v3.load("/home/user/titan/data/candles_1d_all.csv.gz")
qvol = pd.DataFrame({s: f["quote_volume"] for s, f in frames.items()}).sort_index()
vol30 = qvol.rolling(30, min_periods=30).mean()
first_bar = {s: f.index[0] for s, f in frames.items()}
vol30_index = vol30.index

print("contracts:", len(frames))


def tier_of(symbol, ts):
    pos = vol30_index.searchsorted(ts)
    if pos == 0:
        return "NA"
    row = vol30.iloc[pos - 1].dropna()
    if len(row) < 150 or symbol not in row.index:
        return "NA"
    rank = int((row > row[symbol]).sum()) + 1
    if rank <= 100:
        return "T1_top100"
    if rank <= 250:
        return "T2_100_250"
    return "T3_250+"


def run(name, detector, direction="LONG"):
    buckets = defaultdict(list)
    for symbol, frame in frames.items():
        if len(frame) < 180:
            continue
        gate = v3.weekly_gate_map(frame)
        if gate is None:
            continue
        states = evaluate_structure(frame, k=2)
        n = len(frame)
        for i in range(60, n):
            ts = frame.index[i]
            if ts < PERIOD_C:
                continue
            if gate[i] != ("UP" if direction == "LONG" else "DOWN"):
                continue
            sig = detector(frame, states, i, direction=direction)
            if sig is None:
                continue
            t = simulate(frame, sig)
            if t is None:
                continue
            buckets[tier_of(symbol, ts)].append(t)
            age = (ts - first_bar[symbol]).days
            buckets["fresh<120d" if age < 120 else "established"].append(t)
    print(f"===== {name} era C by tier =====")
    for key in ["T1_top100", "T2_100_250", "T3_250+", "fresh<120d", "established"]:
        print(key, json.dumps(v3.metrics(buckets[key])))


run("BREAKOUT_RETEST (validated family)", detect_breakout_retest, "LONG")
def coil_det(f, s, i, direction):
    return coil_break_signal(f, i, direction=direction)


run("DAYHUNT_COILBREAK (v2 candidate)", coil_det, "LONG")
