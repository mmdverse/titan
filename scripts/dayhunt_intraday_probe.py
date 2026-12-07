"""Thread 3 (EXPLORATORY ONLY): intraday ignition probe for daily 10%+ movers.

NOT a validation. 1h data from 2026-09-30..2026-12-07 (50 contracts, ~2 months,
one regime) — enough only to measure feasibility, never to promote a family.

For each UTC day with range/open >= 10%: find the earliest 1h bar meeting the
ignition criteria (TR >= 1.6x ATR20_prev, volume >= 1.8x SMA20_prev, close in
extreme 25% of range in the day direction) and measure how much of the day's
move remained after detection. All statistics are descriptive.
"""
from importlib.util import module_from_spec, spec_from_file_location

import numpy as np
import pandas as pd

V3_PATH = "/home/user/titan/scripts/sniper_research_v3.py"
spec = spec_from_file_location("sniper_v3", V3_PATH)
v3 = module_from_spec(spec)
spec.loader.exec_module(v3)

EXPANSION_X = 1.6
CLOSE_LOC = 0.75
VOLUME_X = 1.8

frames = v3.load("/home/user/titan/data/candles_1h.csv.gz")
print("contracts (1h):", len(frames))

rows = []
for symbol, frame in frames.items():
    frame = frame.sort_index()
    trs = v3_frames_trs = None
    # true ranges per bar (causal)
    high, low, close = (frame[k].to_numpy(dtype=float) for k in ("high", "low", "close"))
    prev_close = np.empty_like(close)
    prev_close[0] = close[0]
    prev_close[1:] = close[:-1]
    tr = np.maximum.reduce([high - low, np.abs(high - prev_close), np.abs(low - prev_close)])
    vol = frame["volume"].to_numpy(dtype=float)
    days = frame.index.normalize()
    for day, day_idx in frame.groupby(days).indices.items():
        di = np.array(list(day_idx))
        if len(di) < 20:
            continue
        day_open = float(frame["open"].iloc[di[0]])
        day_high = float(frame["high"].iloc[di].max())
        day_low = float(frame["low"].iloc[di].min())
        day_close = float(frame["close"].iloc[di[-1]])
        if day_open <= 0:
            continue
        range_pct = (day_high - day_low) / day_open * 100.0
        move_pct = abs(day_close / day_open - 1.0) * 100.0
        if range_pct < 10.0:
            continue
        direction = "LONG" if day_close >= day_open else "SHORT"
        # first ignition bar inside the day (stats exclude that bar itself)
        detect_i = None
        for j in di:
            if j < 20:
                continue
            atr20 = float(tr[j - 20:j].mean())
            if atr20 <= 0:
                continue
            if tr[j] < EXPANSION_X * atr20:
                continue
            vmean = float(vol[j - 20:j].mean())
            if vmean <= 0 or vol[j] < VOLUME_X * vmean:
                continue
            rng = max(high[j] - low[j], 1e-12)
            loc_long = (close[j] - low[j]) / rng
            loc_short = (high[j] - close[j]) / rng
            loc = loc_long if direction == "LONG" else loc_short
            if loc < CLOSE_LOC:
                continue
            detect_i = j
            break
        entry_close = float(frame["close"].iloc[detect_i]) if detect_i is not None else None
        # how much of the move remained after detection
        if direction == "LONG":
            day_extreme = day_high
        else:
            day_extreme = day_low
        remaining_pct = None
        if detect_i is not None and day_open > 0 and day_extreme != day_open:
            remaining_pct = abs(day_extreme - entry_close) / day_open * 100.0
        hours_in = (detect_i - di[0]) if detect_i is not None else None
        rows.append({
            "symbol": symbol, "day": str(pd.Timestamp(day).date()), "direction": direction,
            "range_pct": round(range_pct, 2), "move_pct": round(move_pct, 2),
            "detected": detect_i is not None, "hours_in": hours_in,
            "remaining_pct": round(remaining_pct, 2) if remaining_pct is not None else None,
        })

df = pd.DataFrame(rows)
print("big-move days (range>=10%):", len(df))
if len(df):
    print("direction counts:", df["direction"].value_counts().to_dict())
    print("median range_pct:", round(df["range_pct"].median(), 2),
          "| median |move|:", round(df["move_pct"].median(), 2))
    det = df["detected"].mean()
    print(f"detectable same-day ignition: {det:.2%} of days")
    det_df = df[df["detected"]]
    if len(det_df):
        print("median hours into day at detection:", det_df["hours_in"].median())
        print("median remaining move after detection (pct of open):", det_df["remaining_pct"].median())
        early = det_df[det_df["hours_in"] <= 2]
        med = early["remaining_pct"].median() if len(early) else None
        print(f"detected within first 2h: {len(early)}/{len(det_df)} | median remaining: {med}")
    print("\nper-symbol big-move days (top 10):")
    print(df.groupby("symbol").size().sort_values(ascending=False).head(10).to_dict())
