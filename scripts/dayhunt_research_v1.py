"""Research v1: DAYHUNT_IGNITION (compression release + ignition bar), 1d.

Same battery as the sniper candidates: weekly Always-In production gate
(causal), time-based periods A/B/C (same calendar cutoffs for all contracts),
per-contract dispersion, funding stress on period B's middle fold.
UNgATED variants are printed too, to expose pure beta.
"""
import json
from collections import defaultdict
from importlib.util import module_from_spec, spec_from_file_location

import numpy as np
import pandas as pd

from titan.modules.dayhunt.detector import detect_dayhunt_ignition
from titan.modules.sniper.harness import simulate
from titan.modules.sniper.structure import evaluate_structure

V3_PATH = "/home/user/titan/scripts/sniper_research_v3.py"
spec = spec_from_file_location("sniper_v3", V3_PATH)
v3 = module_from_spec(spec)
spec.loader.exec_module(v3)

PERIODS = [("A", "2022-10-01", "2024-01-01"),
           ("B", "2024-01-01", "2025-07-01"),
           ("C", "2025-07-01", "2027-01-01")]

frames = v3.load("/home/user/titan/data/candles_1d_all.csv.gz")
print("contracts with 1d data:", len(frames))


def evaluate(direction: str, *, gated: bool) -> None:
    per = defaultdict(list)
    contract_net = defaultdict(float)
    total = []
    for symbol, frame in frames.items():
        if len(frame) < 180:
            continue
        gate = v3.weekly_gate_map(frame)
        states = evaluate_structure(frame, k=2)
        n = len(frame)
        for i in range(60, n):
            if gated:
                trend = gate[i] if gate is not None else None
                expected = "UP" if direction == "LONG" else "DOWN"
                if trend != expected:
                    continue
            sig = detect_dayhunt_ignition(frame, states, i, direction=direction)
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
    print(f"===== DAYHUNT_IGNITION {direction} gated={gated} =====")
    print("total:", json.dumps(v3.metrics(total)))
    for label, _, _ in PERIODS:
        print(f"{label}:", json.dumps(v3.metrics(per[label])))
    middle = per["B"]
    for label, rate in [("0.004%/8h", 0.00004), ("0.009%/8h", 0.00009), ("stress", 0.0001)]:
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
