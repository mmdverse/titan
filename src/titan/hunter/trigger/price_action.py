"""Brooks-style price-action confirmation for the entry trigger (pure).

V1 implements the five highest-value setups from the catalog in
docs/rebuild/05-entry-trigger_FA.md. Each setup has explicit formation,
confirmation and invalidation (see ``SETUP_SPECS``); anything not listed is NOT
implemented yet and can never pass the gate (silence over false confidence).

Bars are (open, high, low, close) sequences, oldest FIRST, closed bars only.
"""

from __future__ import annotations

from dataclasses import dataclass

SETUP_SPECS: dict[str, dict[str, str]] = {
    "H1": {
        "formation": "bull leg (HH/HL) + 1-3 bar pullback contained above the impulse midpoint",
        "confirmation": "bull reversal bar (close in top 40% of its range) after the pullback",
        "invalidation": "the pullback swing low",
        "entry": "break above the confirmation bar high (here: executable price check in engine)",
        "stop": "below the pullback swing low",
        "target": "structure: 24h high / measured move (risk module)",
        "not_to_trade": "pullback deeper than the impulse midpoint, or no reversal bar",
    },
    "H2": {
        "formation": "bull leg + two-legged pullback holding above the H1 low",
        "confirmation": "bull reversal bar after the second leg",
        "invalidation": "the second pullback low (must hold above the H1 low)",
        "entry": "break above the confirmation bar high",
        "stop": "below the second pullback low",
        "target": "structure: 24h high / measured move",
        "not_to_trade": "second leg undercuts the first pullback low",
    },
    "L1": {
        "formation": "bear leg (LH/LL) + 1-3 bar pullback contained below the impulse midpoint",
        "confirmation": "bear reversal bar (close in bottom 40% of its range)",
        "invalidation": "the pullback swing high",
        "entry": "break below the confirmation bar low",
        "stop": "above the pullback swing high",
        "target": "structure: 24h low / measured move",
        "not_to_trade": "pullback above the impulse midpoint, or no reversal bar",
    },
    "L2": {
        "formation": "bear leg + two-legged pullback holding below the L1 high",
        "confirmation": "bear reversal bar after the second leg",
        "invalidation": "the second pullback high (must hold below the L1 high)",
        "entry": "break below the confirmation bar low",
        "stop": "above the second pullback high",
        "target": "structure: 24h low / measured move",
        "not_to_trade": "second leg above the first pullback high",
    },
    "FAILED_BREAKOUT": {
        "formation": "breakout bar beyond a swing extreme that fails: closes back inside",
        "confirmation": "the failed-breakout bar itself (close back inside the range)",
        "invalidation": "the failed-breakout bar's extreme (its high for up-signals)",
        "entry": "beyond the failure bar close in the reversal direction",
        "stop": "beyond the failure bar's extreme",
        "target": "opposite side of the range / measured move",
        "not_to_trade": "close does not reclaim the broken level",
    },
}


@dataclass(frozen=True)
class PriceActionRead:
    trend_state: str  # TREND_UP | TREND_DOWN | RANGE
    setup: str        # one of SETUP_SPECS or "NONE"
    confirmed: bool
    invalidation: float | None  # structural invalidation level
    aligned: bool  # trend agrees with the requested direction (or reversal setup)
    confirmation_extreme: float | None = None  # signal-bar extreme: entry reference
    retest_ref: float | None = None  # signal-bar 50% level: limit-entry reference (Brooks)


def _swing_points(bars: list[tuple[float, float, float, float]]) -> tuple[list[int], list[int]]:
    highs: list[int] = []
    lows: list[int] = []
    for i in range(1, len(bars) - 1):
        h_prev, h, h_next = bars[i - 1][1], bars[i][1], bars[i + 1][1]
        lo_prev, lo, lo_next = bars[i - 1][2], bars[i][2], bars[i + 1][2]
        if h > h_prev and h > h_next:
            highs.append(i)
        if lo < lo_prev and lo < lo_next:
            lows.append(i)
    return highs, lows


def trend_state(bars: list[tuple[float, float, float, float]]) -> str:
    highs, lows = _swing_points(bars)
    if len(highs) < 2 or len(lows) < 2:
        return "RANGE"
    hh = bars[highs[-1]][1] > bars[highs[-2]][1]
    hl = bars[lows[-1]][2] > bars[lows[-2]][2]
    lh = bars[highs[-1]][1] < bars[highs[-2]][1]
    ll = bars[lows[-1]][2] < bars[lows[-2]][2]
    if hh and hl:
        return "TREND_UP"
    if lh and ll:
        return "TREND_DOWN"
    return "RANGE"


def _is_bull_reversal(bar: tuple[float, float, float, float]) -> bool:
    o, h, low, c = bar
    rng = h - low
    return c > o and rng > 0 and (c - low) / rng >= 0.6


def _is_bear_reversal(bar: tuple[float, float, float, float]) -> bool:
    o, h, low, c = bar
    rng = h - low
    return c < o and rng > 0 and (h - c) / rng >= 0.6


def _analyze_up(bars: list[tuple[float, float, float, float]], trend: str) -> PriceActionRead:
    n = len(bars)
    if n < 6:
        return PriceActionRead(trend, "NONE", False, None, False)
    highs, lows = _swing_points(bars)
    # Failed breakout down: last bar broke a swing low but closed back above it
    if lows:
        swing = bars[lows[-1]][2]
        o, h, low, c = bars[-1]
        if low < swing and c > swing and c > o:
            return PriceActionRead(trend, "FAILED_BREAKOUT", True, low, True, h, (h + low) / 2.0)
    if trend != "TREND_UP" or not lows:
        return PriceActionRead(trend, "NONE", False, None, False)
    # Pullback after the recent high: contained above the impulse midpoint
    leg_high_i = max(range(n - 6, n), key=lambda i: bars[i][1])
    leg_low_i = min((i for i in lows if i <= leg_high_i), default=lows[-1])
    leg_low, leg_high = bars[leg_low_i][2], bars[leg_high_i][1]
    midpoint = (leg_low + leg_high) / 2.0
    pullback = bars[leg_high_i + 1 :]
    if not pullback or len(pullback) > 4:
        return PriceActionRead(trend, "NONE", False, None, False)
    pb_low = min(b[2] for b in pullback)
    if pb_low < midpoint or pb_low <= leg_low:
        return PriceActionRead(trend, "NONE", False, None, False)
    last = bars[-1]
    if not _is_bull_reversal(last):
        return PriceActionRead(trend, "NONE", False, None, False)
    # H1 vs H2: two-legged pullback = at least one lower low then higher low inside
    down_ups = sum(
        1 for i in range(1, len(pullback))
        if pullback[i][2] < pullback[i - 1][2]
    )
    setup = "H2" if down_ups >= 2 and pb_low > bars[leg_low_i][2] else "H1"
    return PriceActionRead(trend, setup, True, pb_low, True, last[1], (last[1] + last[2]) / 2.0)


def _analyze_down(bars: list[tuple[float, float, float, float]], trend: str) -> PriceActionRead:
    n = len(bars)
    if n < 6:
        return PriceActionRead(trend, "NONE", False, None, False)
    highs, lows = _swing_points(bars)
    # Failed breakout up: last bar broke a swing high but closed back below it
    if highs:
        swing = bars[highs[-1]][1]
        o, h, low, c = bars[-1]
        if h > swing and c < swing and c < o:
            return PriceActionRead(trend, "FAILED_BREAKOUT", True, h, True, low, (h + low) / 2.0)
    if trend != "TREND_DOWN" or not highs:
        return PriceActionRead(trend, "NONE", False, None, False)
    leg_low_i = min(range(n - 6, n), key=lambda i: bars[i][2])
    leg_high_i = max((i for i in highs if i <= leg_low_i), default=highs[-1])
    leg_low, leg_high = bars[leg_low_i][2], bars[leg_high_i][1]
    midpoint = (leg_low + leg_high) / 2.0
    pullback = bars[leg_low_i + 1 :]
    if not pullback or len(pullback) > 4:
        return PriceActionRead(trend, "NONE", False, None, False)
    pb_high = max(b[1] for b in pullback)
    if pb_high > midpoint or pb_high >= leg_high:
        return PriceActionRead(trend, "NONE", False, None, False)
    last = bars[-1]
    if not _is_bear_reversal(last):
        return PriceActionRead(trend, "NONE", False, None, False)
    up_downs = sum(
        1 for i in range(1, len(pullback))
        if pullback[i][1] > pullback[i - 1][1]
    )
    setup = "L2" if up_downs >= 2 and pb_high < bars[leg_high_i][1] else "L1"
    return PriceActionRead(trend, setup, True, pb_high, True, last[2], (last[1] + last[2]) / 2.0)


def analyze_price_action(
    bars: list[tuple[float, float, float, float]], direction: str
) -> PriceActionRead:
    """Classify the chart and look for a direction-aligned, confirmed setup."""
    if direction not in ("up", "down"):
        raise ValueError("direction must be up or down")
    if len(bars) < 6:
        raise ValueError("need at least 6 closed bars")
    trend = trend_state(bars)
    if direction == "up":
        return _analyze_up(bars, trend)
    return _analyze_down(bars, trend)
