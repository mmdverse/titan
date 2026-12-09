"""Causal event labels for offline research only. No live orders or alerts.

A decision is made at the open of the first *future* candle. OHLC extrema are
not executable prices, do not reveal first-touch ordering within a bar, and do
not include costs. Availability of the reference price must be checked upstream.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class Candle:
    open_time: datetime
    open: float
    high: float
    low: float
    close: float
    closed: bool = True


@dataclass(frozen=True)
class EventLabel:
    decision_time: datetime
    horizon: timedelta
    reference_price: float
    close_return: float
    long_mfe: float
    long_mae: float
    short_mfe: float
    short_mae: float
    up_hit: bool
    down_hit: bool
    first_touch: str  # UP, DOWN, AMBIGUOUS, or NONE
    first_touch_bar_end: datetime | None


def label_future(
    bars: list[Candle],
    *,
    decision_time: datetime,
    bar_duration: timedelta,
    horizon: timedelta,
    reference_price: float,
    threshold: float,
) -> EventLabel:
    """Label fully observed, contiguous post-decision bars; reject partial data.

    `reference_price` is a separately observed point-in-time price, not assumed
    to be an achievable fill. It must have been available at decision_time.
    First-touch is bar-resolution only, with simultaneous hits ambiguous.
    """
    if decision_time.tzinfo is None or decision_time.utcoffset() is None:
        raise ValueError("decision_time must be timezone-aware")
    if bar_duration <= timedelta(0) or horizon <= timedelta(0):
        raise ValueError("positive durations required")
    if horizon % bar_duration:
        raise ValueError("horizon must be divisible by bar duration")
    if not math.isfinite(reference_price) or reference_price <= 0:
        raise ValueError("positive finite reference price required")
    if not math.isfinite(threshold) or not 0 < threshold < 1:
        raise ValueError("threshold must be in (0, 1)")
    if len(bars) != horizon // bar_duration:
        raise ValueError("incomplete horizon")
    first = "NONE"
    first_end = None
    up_hit = down_hit = False
    highs, lows = [], []
    for i, bar in enumerate(bars):
        if bar.open_time.tzinfo is None or bar.open_time.utcoffset() is None:
            raise ValueError("bar timestamp must be timezone-aware")
        if bar.open_time != decision_time + i * bar_duration or not bar.closed:
            raise ValueError("gap, overlap, unordered or unclosed bar")
        if not all(math.isfinite(v) and v > 0 for v in (bar.open, bar.high, bar.low, bar.close)):
            raise ValueError("invalid price")
        if bar.low > min(bar.open, bar.close) or bar.high < max(bar.open, bar.close):
            raise ValueError("invalid OHLC")
        highs.append(bar.high)
        lows.append(bar.low)
        up = bar.high >= reference_price * (1 + threshold)
        down = bar.low <= reference_price * (1 - threshold)
        up_hit |= up
        down_hit |= down
        if first == "NONE" and (up or down):
            first = "AMBIGUOUS" if up and down else ("UP" if up else "DOWN")
            first_end = bar.open_time + bar_duration
    return EventLabel(
        decision_time,
        horizon,
        reference_price,
        bars[-1].close / reference_price - 1,
        max(0.0, max(highs) / reference_price - 1),
        max(0.0, 1 - min(lows) / reference_price),
        max(0.0, 1 - min(lows) / reference_price),
        max(0.0, max(highs) / reference_price - 1),
        up_hit,
        down_hit,
        first,
        first_end,
    )
