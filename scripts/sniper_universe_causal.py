"""Causal rolling-universe validation of BREAKOUT_RETEST LONG (weekly UP gate).

The live scanner picks top-K contracts by CURRENT 24h quote volume. This script
reconstructs that rule causally from 1d candle quote_volume (the daily bar IS the
24h volume), so membership at day t uses only information available at t.
Time-based periods (A/B/C) are used for every contract regardless of listing date.
"""
import json
from collections import defaultdict
from importlib.util import module_from_spec, spec_from_file_location

import numpy as np
import pandas as pd

from titan.modules.sniper.harness import simulate
from titan.modules.sniper.setups import detect_breakout_retest
from titan.modules.sniper.structure import evaluate_structure

V3_PATH = "/home/user/titan/scripts/sniper_research_v3.py"
spec = spec_from_file_location("sniper_v3", V3_PATH)
v3 = module_from_spec(spec)
spec.loader.exec_module(v3)

PERIODS = [("A", "2022-10-01", "2024-01-01"),
           ("B", "2024-01-01", "2025-07-01"),
           ("C", "2025-07-01", "2027-01-01")]
KS = [50, 100, 200, 350, 10**9]

frames = v3.load("" )
print("contracts with 1d data:", len(frames))

qvol = pd.DataFrame({s: f["quote_volume"] for s, f in frames.items()}).sort_index()
vol30 = qvol.rolling(30, min_periods=30).mean()
print("panel:", qvol.shape)

rank_1d = qvol.rank(axis=1, ascending=False, method="min")
rank_30d = vol30.rank(axis=1, ascending=False, method="min")
rank_maps = {"vol1d": rank_1d, "vol30d": rank_30d}

# detect all signals once
signals = []  # (symbol, ts, trade)
for symbol, frame in frames.items():
    if len(frame) < 180:
        continue
    gate = v3.weekly_gate_map(frame)
    if gate is None:
        continue
    states = evaluate_structure(frame, k=2)
    n = len(frame)
    for i in range(60, n):
        if gate[i] != "UP":
            continue
        sig = detect_breakout_retest(frame, states, i, direction="LONG")
        if sig is None:
            continue
        t = simulate(frame, sig)
        if t is None:
            continue
        signals.append((symbol, frame.index[i], t))
print("total gated signals:", len(signals))


def metrics(trades):
    return v3.metrics(trades)


for rank_name, rank_map in rank_maps.items():
    print(f"\n===== causal ranking by {rank_name} =====")
    for k in KS:
        per = defaultdict(list)
        contract_net = defaultdict(float)
        total = []
        for symbol, ts, t in signals:
            if symbol not in rank_map.columns:
                continue
            r = rank_map.at[ts, symbol] if ts in rank_map.index else np.nan
            if pd.isna(r) or r > k:
                continue
            total.append(t)
            contract_net[symbol] += t.r_multiple
            for label, start, end in PERIODS:
                if pd.Timestamp(start, tz="UTC") <= ts < pd.Timestamp(end, tz="UTC"):
                    per[label].append(t)
        nets = np.array(list(contract_net.values()))
        print(f"K={'all' if k > 10**8 else k}: total", json.dumps(metrics(total)))
        for label, _, _ in PERIODS:
            print(f"   {label}:", json.dumps(metrics(per[label])))
        print("   per-contract:", json.dumps({
            "contracts": int(len(nets)),
            "profitable": int((nets > 0).sum()) if len(nets) else 0,
            "mean": round(float(nets.mean()), 2) if len(nets) else 0.0,
            "median": round(float(np.median(nets)), 2) if len(nets) else 0.0,
        }))
