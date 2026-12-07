"""Causal market-structure engine (OHLCV only).

Every symbol is computed only from bars available at decision time. Swings are
fractals confirmed K bars later; a swing formed at bar i becomes visible at
bar i+K. No rule may read future bars.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import pandas as pd

Trend = Literal["UP", "DOWN", "RANGE"]


@dataclass(frozen=True, slots=True)
class Swing:
    index: int
    price: float
    kind: Literal["HIGH", "LOW"]
    confirmed_index: int  # first bar index at which this swing is known


@dataclass(slots=True)
class StructureState:
    trend: Trend = "RANGE"
    last_swing_high: Swing | None = None
    last_swing_low: Swing | None = None
    prev_swing_high: Swing | None = None
    prev_swing_low: Swing | None = None
    broken_high: Swing | None = None  # swing high already broken by a close (for BOS dedup)
    broken_low: Swing | None = None
    choch: str | None = None  # "CHOCH_UP" | "CHOCH_DOWN" | None on last evaluated bar
    bos: str | None = None    # "BOS_UP" | "BOS_DOWN" | None on last evaluated bar


def find_swings(frame: pd.DataFrame, k: int = 2) -> list[Swing]:
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    swings: list[Swing] = []
    for i in range(k, len(frame) - k):
        window_h = high[i - k : i + k + 1]
        higher = high[i] == window_h.max()
        if higher and (window_h[:k] < high[i]).all() and (window_h[k + 1 :] < high[i]).all():
            swings.append(Swing(i, float(high[i]), "HIGH", i + k))
        window_l = low[i - k : i + k + 1]
        lower = low[i] == window_l.min()
        if lower and (window_l[:k] > low[i]).all() and (window_l[k + 1 :] > low[i]).all():
            swings.append(Swing(i, float(low[i]), "LOW", i + k))
    swings.sort(key=lambda s: s.confirmed_index)
    return swings


def evaluate_structure(frame: pd.DataFrame, k: int = 2) -> list[StructureState]:
    """One state per bar; state at bar t reflects all confirmed information as of t."""
    n = len(frame)
    states = [StructureState() for _ in range(n)]
    if n == 0:
        return states
    swings = find_swings(frame, k=k)
    by_confirm: dict[int, list[Swing]] = {}
    for s in swings:
        by_confirm.setdefault(s.confirmed_index, []).append(s)

    trend: Trend = "RANGE"
    last_h = last_l = prev_h = prev_l = None
    broken_h = broken_l = None
    close = frame["close"].to_numpy(dtype=float)

    for t in range(n):
        choch = bos = None
        for s in by_confirm.get(t, ()):  # swings first visible exactly now
            if s.kind == "HIGH":
                prev_h, last_h = last_h, s
            else:
                prev_l, last_l = last_l, s
        # Break of structure uses only swings already confirmed at or before t-1
        # (a bar cannot break a swing confirmed by this same bar's information in a useful way;
        #  we allow same-bar confirmation since fractal needs k later bars — close at t knows them).
        if last_h is not None and close[t] > last_h.price and broken_h is not last_h:
            broken_h = last_h
            if trend == "DOWN":
                choch = "CHOCH_UP"
            bos = "BOS_UP"
            trend = "UP"
        elif last_l is not None and close[t] < last_l.price and broken_l is not last_l:
            broken_l = last_l
            if trend == "UP":
                choch = "CHOCH_DOWN"
            bos = "BOS_DOWN"
            trend = "DOWN"
        states[t] = StructureState(
            trend=trend,
            last_swing_high=last_h,
            last_swing_low=last_l,
            prev_swing_high=prev_h,
            prev_swing_low=prev_l,
            broken_high=broken_h,
            broken_low=broken_l,
            choch=choch,
            bos=bos,
        )
    return states


def always_in(states: list[StructureState], lookback: int = 40) -> list[str]:
    """AI_LONG / AI_SHORT / NONE per bar from the freshest BOS within lookback."""
    out: list[str] = []
    bias: str | None = None
    last_touch = -10**9
    for i, st in enumerate(states):
        if st.bos == "BOS_UP":
            bias, last_touch = "AI_LONG", i
        elif st.bos == "BOS_DOWN":
            bias, last_touch = "AI_SHORT", i
        if bias is not None and i - last_touch > lookback:
            bias = None
        out.append(bias or "NONE")
    return out


def pullback_leg_bounds(
    frame: pd.DataFrame, states: list[StructureState], index: int
) -> tuple[float, float] | None:
    """Bounds of the current pullback leg ending at `index` (long side).

    Leg starts after the most recent confirmed swing high; returns (leg_low, leg_high).
    """
    st = states[index]
    sh = st.last_swing_high
    if sh is None or sh.confirmed_index > index:
        return None
    start = sh.confirmed_index
    segment = frame.iloc[start : index + 1]
    if len(segment) < 1:
        return None
    return float(segment["low"].min()), float(segment["high"].max())


def range_bounds(frame: pd.DataFrame, index: int, lookback: int = 60) -> tuple[float, float] | None:
    start = max(0, index - lookback + 1)
    seg = frame.iloc[start : index + 1]
    if len(seg) < 20:
        return None
    return float(seg["low"].min()), float(seg["high"].max())
