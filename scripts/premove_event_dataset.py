"""Phase B: build the Pre-Move Hunter event/training dataset for 1d bars.

For every (symbol, bar t) with a full feature window and a closed bar t+1 label:
  - causal features computed with data <= t only (no lookahead),
  - cross-sectional market context for day t (universe breadth, mean |ret|, BTC 20d),
  - labels: next-bar returns and up/down >=5/10/20% flags (24h horizon).

Output: CSV at /home/user/dayhunt/events_1d_<date>.csv. Episode analysis for the
retrospective phase happens on top of this table (merge runs of same-sign >=5%
bars per symbol), not in this script.
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

SRC = Path("/home/user/1d-export-20261208.csv")
OUT = Path(f"/home/user/dayhunt/events_1d_{sys.argv[1] if len(sys.argv) > 1 else 'dataset'}.csv")

def atr(h, l, c, n):
    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    return tr.rolling(n, min_periods=n).mean()

def build(g: pd.DataFrame) -> pd.DataFrame:
    g = g.sort_values("open_time").reset_index(drop=True).copy()
    o, h, l, c, v, qv = g.open, g.high, g.low, g.close, g.volume, g.quote_volume
    g["ret_1d"] = c.pct_change()
    g["ret_5d"] = c.pct_change(5)
    g["ret_20d"] = c.pct_change(20)
    g["atr10"] = atr(h, l, c, 10)
    g["atr60"] = atr(h, l, c, 60)
    g["atr_ratio"] = g.atr10 / g.atr60
    g["tr_pct"] = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1) / c
    mid = c.rolling(20).mean()
    sd = c.rolling(20).std()
    g["bb_bw"] = (4 * sd) / mid
    g["bb_pct"] = g.bb_bw.rolling(120, min_periods=60).rank(pct=True)
    g["vol_ratio"] = v / v.rolling(20, min_periods=20).mean()
    g["qv_sma20"] = qv.rolling(20, min_periods=20).mean()
    g["sma20"] = c.rolling(20).mean()
    g["sma50"] = c.rolling(50).mean()
    g["dist_sma20"] = c / g.sma20 - 1
    g["dist_sma50"] = c / g.sma50 - 1
    g["hi20"] = h.rolling(20).max().shift(1)
    g["lo20"] = l.rolling(20).min().shift(1)
    g["dist_hi20"] = c / g.hi20 - 1
    g["dist_lo20"] = c / g.lo20 - 1
    g["pos_in_range"] = (c - l) / (h - l + 1e-12)
    g["gap_pct"] = o / c.shift(1) - 1
    g["next_ret"] = c.shift(-1) / c - 1
    g["next_hi_vs_close"] = h.shift(-1) / c - 1
    g["next_lo_vs_close"] = l.shift(-1) / c - 1
    g["next_mfe"] = (h.shift(-1) - c) / c
    g["next_mae"] = (c - l.shift(-1)) / c
    for thr in (0.05, 0.10, 0.20):
        g[f"up_{int(thr*100)}"] = g.next_ret >= thr
        g[f"dn_{int(thr*100)}"] = g.next_ret <= -thr
    g["year"] = g.open_time.dt.year
    return g

parts = []
for sym, g in pd.read_csv(SRC, parse_dates=["open_time"]).groupby("symbol"):
    if len(g) >= 130:
        parts.append(build(g))
df = pd.concat(parts).sort_values(["open_time", "symbol"]).reset_index(drop=True)

mkt = df.groupby("open_time").agg(
    mkt_ret=("ret_1d", "mean"),
    mkt_abs=("ret_1d", lambda s: s.abs().mean()),
    breadth_up=("ret_1d", lambda s: (s > 0).mean()),
    universe_n=("ret_1d", "size"),
).reset_index()
df = df.merge(mkt, on="open_time", how="left")
btc = df[df.symbol == "BTC-SWAP-USDT"][["open_time", "close"]].rename(columns={"close": "btc_close"})
btc["btc_ret_20"] = btc.btc_close.pct_change(20)
df = df.merge(btc[["open_time", "btc_ret_20"]], on="open_time", how="left")
# cross-sectional liquidity rank that day (causal)
df["qv_rank_day"] = df.groupby("open_time").qv_sma20.rank(pct=True)
df = df.dropna(subset=["atr_ratio", "next_ret", "qv_sma20"]).drop(columns=["sma20", "sma50"])
df.to_csv(OUT, index=False)
print("rows", len(df), "->", OUT)
print("symbols", df.symbol.nunique(), "range", df.open_time.min().date(), "->", df.open_time.max().date())
print()
print("=== label base rates ===")
for thr in (5, 10, 20):
    print(f">={thr}% up: {df[f'up_{thr}'].mean()*100:.2f}%  dn: {df[f'dn_{thr}'].mean()*100:.2f}%  either: {(df[f'up_{thr}']|df[f'dn_{thr}']).mean()*100:.2f}%")
print()
print("=== events by era (>=10% either) ===")
era = pd.cut(df.open_time, bins=[pd.Timestamp("2000-01-01", tz="UTC"), pd.Timestamp("2024-01-01", tz="UTC"), pd.Timestamp("2025-07-01", tz="UTC"), pd.Timestamp("2100-01-01", tz="UTC")], labels=["A", "B", "C"])
print(df.groupby(era, observed=True).apply(lambda s: (s.up_10 | s.dn_10).mean()*100, include_groups=False))
print()
print("=== rows per era ===")
print(df.groupby(era, observed=True).size())
