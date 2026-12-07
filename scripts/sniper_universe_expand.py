"""Validate BREAKOUT_RETEST LONG (weekly UP gate) on the FULL exported universe,
split by live-universe membership: top-50 (validated sample) vs ranks 51-100 (live tail)."""
import json
import sys
from collections import defaultdict

import numpy as np
import pandas as pd

sys.path.insert(0, "/home/user/titan")
import importlib.util

spec = importlib.util.spec_from_file_location("sniper_v3", "/home/user/titan/scripts/sniper_research_v3.py")
v3 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v3)

from titan.modules.sniper.harness import simulate
from titan.modules.sniper.setups import detect_breakout_retest
from titan.modules.sniper.structure import evaluate_structure

frames = v3.load("/home/user/titan/data/candles_1d_all.csv.gz")
print("contracts with 1d data:", len(frames))

tickers = pd.read_csv("/home/user/titan/data/tickers_snapshot.csv")
tickers["quote_volume_24h"] = pd.to_numeric(tickers["quote_volume_24h"], errors="coerce").fillna(0.0)
ranked = tickers.sort_values("quote_volume_24h", ascending=False)["symbol"].tolist()
top50 = set(ranked[:50])
top100 = set(ranked[:100])
tail = top100 - top50
print("top50 with data:", len(top50 & set(frames)), "| ranks 51-100 with data:", len(tail & set(frames)))

# original validated export symbol set
orig = pd.read_csv("/home/user/titan/data/candles_1d.csv.gz", compression="gzip", usecols=["symbol"])["symbol"].unique().tolist()
print("original validated set size:", len(orig))

groups = {"top50": top50, "tail51_100": tail, "all": set(frames)}
ERAS = v3.ERAS

for gname, gset in groups.items():
    fold_trades = defaultdict(list)
    era_trades = defaultdict(list)
    contract_net = defaultdict(float)
    for symbol, frame in frames.items():
        if symbol not in gset or len(frame) < 180:
            continue
        gate = v3.weekly_gate_map(frame)
        if gate is None:
            continue
        states = evaluate_structure(frame, k=2)
        n = len(frame)
        edges = [int(n * q) for q in (0, 1 / 3, 2 / 3, 1)]
        for i in range(60, n):
            if gate[i] != "UP":
                continue
            ts = frame.index[i]
            fold = 0 if i < edges[1] else (1 if i < edges[2] else 2)
            sig = detect_breakout_retest(frame, states, i, direction="LONG")
            if sig is None:
                continue
            t = simulate(frame, sig)
            if t is None:
                continue
            fold_trades[fold].append(t)
            contract_net[symbol] += t.r_multiple
            for label, start, end in ERAS:
                if pd.Timestamp(start, tz="UTC") <= ts < pd.Timestamp(end, tz="UTC"):
                    era_trades[label].append(t)
    print(f"===== group {gname} =====")
    for fold in range(3):
        print(f"fold{fold + 1}:", json.dumps(v3.metrics(fold_trades[fold])))
    for label, _, _ in ERAS:
        print(f"era_{label}: ", json.dumps(v3.metrics(era_trades[label])))
    nets = np.array(list(contract_net.values()))
    print("per-contract:", json.dumps({
        "contracts": int(len(nets)),
        "profitable": int((nets > 0).sum()) if len(nets) else 0,
        "mean": round(float(nets.mean()), 2) if len(nets) else 0.0,
        "median": round(float(np.median(nets)), 2) if len(nets) else 0.0,
    }))
