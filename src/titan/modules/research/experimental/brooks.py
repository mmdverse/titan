"""Explicit, causal research proxies inspired by Brooks; NOT production signals.

These deterministic prototypes are not a reproduction of discretionary Brooks analysis.
No thresholds are calibrated; no notification, assignment or paper path imports them.
"""

from dataclasses import dataclass
from typing import Literal

import pandas as pd

Direction = Literal["LONG", "SHORT"]


@dataclass(frozen=True, slots=True)
class Context:
    state: Literal["BULL", "BEAR", "RANGE", "UNKNOWN"]
    efficiency: float | None
    available_at: object


@dataclass(frozen=True, slots=True)
class Observation:
    family: str
    direction: Direction
    setup_at: object
    confirmed_at: object
    level: float


def _window(frame: pd.DataFrame, lookback: int) -> pd.DataFrame | None:
    if lookback < 3:
        raise ValueError("lookback must be at least 3")
    if len(frame) < lookback or not frame.index.is_monotonic_increasing or not frame.index.is_unique:
        return None
    bars = frame.iloc[-lookback:]
    if not {"open", "high", "low", "close"}.issubset(bars.columns):
        raise ValueError("OHLC columns required")
    if bars[["open", "high", "low", "close"]].isna().any().any():
        return None
    if ((bars.high < bars.low) | (bars.close > bars.high) | (bars.close < bars.low)).any():
        return None
    return bars


def classify_context(frame: pd.DataFrame, *, lookback: int = 20, threshold: float = 0.4) -> Context:
    """Signed close-to-close path efficiency; a simple baseline, not Brooks Always-In."""
    if not 0 < threshold < 1:
        raise ValueError("threshold must be between 0 and 1")
    bars = _window(frame, lookback)
    stamp = frame.index[-1] if len(frame) else None
    if bars is None:
        return Context("UNKNOWN", None, stamp)
    changes = bars.close.diff().dropna()
    total = float(changes.abs().sum())
    if total == 0:
        return Context("RANGE", 0.0, stamp)
    efficiency = float((bars.close.iloc[-1] - bars.close.iloc[0]) / total)
    state: Literal["BULL", "BEAR", "RANGE", "UNKNOWN"] = "RANGE"
    if efficiency >= threshold:
        state = "BULL"
    elif efficiency <= -threshold:
        state = "BEAR"
    return Context(state, efficiency, stamp)


def detect_breakout(frame: pd.DataFrame, *, lookback: int = 20) -> Observation | None:
    """Close outside frozen extrema of the preceding lookback bars, no volume filter."""
    bars = _window(frame, lookback + 1)
    if bars is None:
        return None
    prior = bars.iloc[:-1]
    current = bars.iloc[-1]
    high, low = float(prior.high.max()), float(prior.low.min())
    if current.close > high:
        return Observation("BREAKOUT", "LONG", bars.index[-2], bars.index[-1], high)
    if current.close < low:
        return Observation("BREAKOUT", "SHORT", bars.index[-2], bars.index[-1], low)
    return None


def detect_second_entry(
    frame: pd.DataFrame, direction: Direction, *, lookback: int = 20
) -> Observation | None:
    """Simplified two-attempt proxy, emitted at trigger-bar close, not at signal-bar close.

    Count a first break of a prior bar extreme after a pullback, then a fresh pullback;
    the current bar breaking the previous bar extreme confirms attempt two. Uses only
    the passed closed-bar prefix. No trend/context filter is implied.
    """
    if direction not in ("LONG", "SHORT"):
        raise ValueError("direction must be LONG or SHORT")
    bars = _window(frame, lookback)
    if bars is None:
        return None
    pullback = False
    first_attempt = False
    renewed_pullback = False
    for i in range(1, len(bars)):
        prev, bar = bars.iloc[i - 1], bars.iloc[i]
        retreat = bar.low < prev.low if direction == "LONG" else bar.high > prev.high
        trigger = bar.high > prev.high if direction == "LONG" else bar.low < prev.low
        # Ambiguous outside bar: do not infer intrabar order; reset state conservatively.
        if retreat and trigger:
            pullback = first_attempt = renewed_pullback = False
            continue
        if retreat:
            if first_attempt:
                renewed_pullback = True
            else:
                pullback = True
        elif trigger:
            if first_attempt and renewed_pullback:
                if i == len(bars) - 1:
                    level = float(prev.high if direction == "LONG" else prev.low)
                    return Observation(
                        "H2" if direction == "LONG" else "L2",
                        direction,
                        bars.index[i - 1],
                        bars.index[i],
                        level,
                    )
                pullback = first_attempt = renewed_pullback = False
            elif pullback and not first_attempt:
                first_attempt = True
    return None
