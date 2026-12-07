"""Day Hunt v1 detector: volatility-compression release with ignition bar.

Design goal (owner, 2026-12-07): catch the relatively-large daily moves
(≈10–20%) that crypto perpetuals make, without chasing or weakening gates.
Emitted signals are candidates only — they reach Telegram solely if the
(setup, direction, timeframe) slice holds a VALIDATED verdict in
``titan.modules.sniper.validation`` AND the owner has signed off. As of
2026-12-07 no DAYHUNT slice is VALIDATED; the engine scans, counts and
suppresses silently, and sends nothing.

Detector looks at bars [0..index] only; entry executes on the NEXT bar.
All reference statistics (ATR, volume SMA) exclude the ignition bar itself,
so the decision uses only information available at the close.
"""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pandas as pd

from titan.modules.sniper.setups import SetupSignal, _net_rr

MIN_NET_RR = Decimal("4.0")

COMPRESSION_MAX = 0.75      # ATR10 / ATR60 must be at or below this (coiled)
IGNITION_RANGE_X = 1.6      # TR of the ignition bar >= 1.6x ATR20 (prior 20 bars)
IGNITION_CLOSE_LOC = 0.75   # close must finish in the extreme 25% of the range
IGNITION_VOLUME_X = 1.8     # volume >= 1.8x SMA20 of volume (prior 20 bars)
TARGET_MULT = Decimal("4.5")


def _true_ranges(frame: pd.DataFrame) -> np.ndarray:
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    prev_close = np.empty_like(close)
    prev_close[0] = close[0]
    prev_close[1:] = close[:-1]
    return np.maximum.reduce([
        high - low,
        np.abs(high - prev_close),
        np.abs(low - prev_close),
    ])


def _score(expansion: float, volume_x: float, compression: float, close_loc: float) -> float:
    """Causal, bounded 0–100 quality score for display/filtering only."""
    base = 55.0
    base += min(20.0, max(0.0, (expansion - IGNITION_RANGE_X)) * 12.0)
    base += min(10.0, max(0.0, (volume_x - IGNITION_VOLUME_X)) * 6.0)
    base += min(10.0, max(0.0, COMPRESSION_MAX - compression)) * 40.0
    base += 5.0 if close_loc >= 0.90 else 0.0
    return round(max(0.0, min(100.0, base)), 2)


def detect_dayhunt_ignition(
    frame: pd.DataFrame,
    states: list,
    index: int,
    *,
    direction: str,
) -> SetupSignal | None:
    """Detect compression release with an ignition bar at ``index`` (closed bar)."""
    if direction not in {"LONG", "SHORT"}:
        return None
    if index < 60:
        return None
    long = direction == "LONG"
    trs = _true_ranges(frame)
    atr20_prev = float(trs[index - 20:index].mean())
    atr60_prev = float(trs[index - 60:index].mean())
    atr10_prev = float(trs[index - 10:index].mean())
    if atr20_prev <= 0 or atr60_prev <= 0:
        return None
    compression = atr10_prev / atr60_prev
    if compression > COMPRESSION_MAX:
        return None
    tr = float(trs[index])
    expansion = tr / atr20_prev
    if expansion < IGNITION_RANGE_X or tr <= 0:
        return None
    op, hi, lo, cl = (float(frame[k].iloc[index]) for k in ("open", "high", "low", "close"))
    close_loc_long = (cl - lo) / tr
    close_loc = close_loc_long if long else (hi - cl) / tr
    if long and not (cl > op):
        return None
    if not long and not (cl < op):
        return None
    if close_loc < IGNITION_CLOSE_LOC:
        return None
    vol = frame["volume"].to_numpy(dtype=float)
    vol_sma20 = float(vol[index - 20:index].mean())
    if vol_sma20 <= 0:
        return None
    volume_x = float(vol[index]) / vol_sma20
    if volume_x < IGNITION_VOLUME_X:
        return None
    risk_pad = 0.25 * atr20_prev
    if long:
        entry = Decimal(str(hi + 1e-12))
        stop = Decimal(str(lo - risk_pad))
        risk = entry - stop
        target = entry + risk * TARGET_MULT
    else:
        entry = Decimal(str(lo - 1e-12))
        stop = Decimal(str(hi + risk_pad))
        risk = stop - entry
        target = entry - risk * TARGET_MULT
    if risk <= 0:
        return None
    net = _net_rr(entry, stop, target)
    if net < MIN_NET_RR:
        return None
    score = _score(expansion, volume_x, compression, close_loc)
    reasons = (
        "dayhunt_ignition",
        f"expansion={expansion:.2f}",
        f"vol_x={volume_x:.2f}",
        f"coil={compression:.2f}",
        f"score={score}",
    )
    return SetupSignal("DAYHUNT_IGNITION", direction, index, entry, stop, target, net, reasons)
