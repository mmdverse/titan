"""Phase B (4h): Pre-Move Hunter feature/label dataset for 4h bars.

Same causal feature set as the 1d builder, adapted to 4h; forward labels at
4h/12h/24h horizons (1/3/6 bars) with max favorable/adverse excursions.
Output: /home/user/dayhunt/events_4h_<date>.csv
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

SRC = Path("/home/user/dayhunt/4h-export-20261208T011635Z.csv")
OUT = Path(f"/home/user/dayhunt/events_4h_{sys.argv[1] if len(sys.argv) > 1 else 'dataset'}.csv")

def atr(h, l, c, n):
    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    return tr.rolling(n, min_periods=n).mean()

BARS = {"4h": 1, "12h": 3, "24h": 6}

def build(g: pd.DataFrame) -> pd.DataFrame:
    g = g.sort_values("open_time").reset_index(drop=True).copy()
    o, h, l, c, v, qv = g.open, g.high, g.low, g.close, g.volume, g.quote_volume
    g["ret_1bar"] = c.pct_change()
    g["ret_5bar"] = c.pct_change(5)
    g["ret_30bar"] = c.pct_change(30)
    g["atr10"] = atr(h, l, c, 10)
    g["atr60"] = atr(h, l, c, 60)
    g["atr_ratio"] = g.atr10 / g.atr60
    mid = c.rolling(20).mean()
    sd = c.rolling(20).std()
    g["bb_bw"] = (4 * sd) / mid
    g["bb_pct"] = g.bb_bw.rolling(120, min_periods=60).rank(pct=True)
    g["vol_ratio"] = v / v.rolling(20, min_periods=20).mean()
    g["qv_sma20"] = qv.rolling(20, min_periods=20).mean()
    g["dist_sma20"] = c / c.rolling(20).mean() - 1
    g["dist_sma60"] = c / c.rolling(60).mean() - 1
    g["hi20"] = h.rolling(20).max().shift(1)
    g["lo20"] = l.rolling(20).min().shift(1)
    g["dist_hi20"] = c / g.hi20 - 1
    g["dist_lo20"] = c / g.lo20 - 1
    g["pos_in_range"] = (c - l) / (h - l + 1e-12)
    g["gap_pct"] = o / c.shift(1) - 1
    # forward labels at 1/3/6 bars
    fwd_c = c.shift(-1)
    for name, k in BARS.items():
        g[f"ret_{name}"] = c.shift(-k) / c - 1
        g[f"up_exc_{name}"] = h.shift(-k).rolling(k, min_periods=1).max().shift(k - 1) / c - 1 if False else np.nan
        # cleaner: compute directly below
    hf = h.to_numpy(dtype=float)
    lf = l.to_numpy(dtype=float)
    cf = c.to_numpy(dtype=float)
    for name, k in BARS.items():
        up_exc, dn_exc = [], []
        for i in range(len(g)):
            if i + 1 > len(g) - 1:
                up_exc.append(np.nan); dn_exc.append(np.nan); continue
            hi = hf[i + 1: i + 1 + k]
            lo = lf[i + 1: i + 1 + k]
            if len(hi) == 0:
                up_exc.append(np.nan); dn_exc.append(np.nan); continue
            up_exc.append(hi.max() / cf[i] - 1)
            dn_exc.append(1 - lo.min() / cf[i])
        g[f"up_exc_{name}"] = up_exc
        g[f"dn_exc_{name}"] = dn_exc
    for thr in (0.02, 0.05, 0.10, 0.20):
        for name in BARS:
            g[f"up_{int(thr*100)}_{name}"] = g[f"ret_{name}"] >= thr
            g[f"dn_{int(thr*100)}_{name}"] = g[f"ret_{name}"] <= -thr
    return g

parts = []
for sym, g in pd.read_csv(SRC, parse_dates=["open_time"]).groupby("symbol"):
    if len(g) >= 150:
        parts.append(build(g))
df = pd.concat(parts).sort_values(["open_time", "symbol"]).reset_index(drop=True)
mkt = df.groupby("open_time").agg(
    mkt_ret=("ret_1bar", "mean"),
    mkt_abs=("ret_1bar", lambda s: s.abs().mean()),
    breadth_up=("ret_1bar", lambda s: (s > 0).mean()),
    universe_n=("ret_1bar", "size"),
).reset_index()
df = df.merge(mkt, on="open_time", how="left")
df["qv_rank_day"] = df.groupby("open_time").qv_sma20.rank(pct=True)
df = df.dropna(subset=["atr_ratio", "ret_24h"])
df.to_csv(OUT, index=False)
print("rows", len(df), "->", OUT)
print("range", df.open_time.min(), "->", df.open_time.max())
print()
print("=== base rates (either direction, close/close) ===")
for thr in (2, 5, 10, 20):
    print(f">={thr}% in 4h: {(df[f'up_{thr}_4h']|df[f'dn_{thr}_4h']).mean()*100:.2f}%  in 12h: {(df[f'up_{thr}_12h']|df[f'dn_{thr}_12h']).mean()*100:.2f}%  in 24h: {(df[f'up_{thr}_24h']|df[f'dn_{thr}_24h']).mean()*100:.2f}%")
