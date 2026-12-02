"""Causal, closed-candle floor discovery.

Detection only uses bars at or before the candidate's ``confirmed_at`` timestamp.  A swing
pivot is emitted on its right-confirmation bar, never backdated to its origin.  Historical
evaluation must call this code on truncated frames; future bars are reserved for outcome
measurement and can never alter a detected floor.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from titan.exchange.toobit.client import INTERVAL_MS
from titan.modules.floors.config import ALERT_STAGES
from titan.modules.intelligence.indicators import atr, confirmed_pivots, ema, rsi

MAX_POINTS = {
    "touches": 20.0,
    "reaction": 15.0,
    "volume": 10.0,
    "momentum": 15.0,
    "structure": 15.0,
    "confluence": 15.0,
    "recency": 5.0,
    "data_quality": 5.0,
}


@dataclass(slots=True)
class FloorCandidate:
    floor_type: str
    price_low: float
    price_high: float
    reference_price: float
    origin_time: datetime
    confirmed_at: datetime
    touches: int
    reaction_percent: float
    components: dict[str, dict[str, Any]]
    reasons: list[str]
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def score(self) -> float:
        return round(min(100.0, sum(float(item["points"]) for item in self.components.values())), 4)


@dataclass(frozen=True, slots=True)
class StageDecision:
    stage: str
    distance_percent: float
    reasons: list[str]


@dataclass(slots=True)
class _FrameContext:
    """Indicator/array cache shared by all candidates from one closed-candle frame."""

    frame: pd.DataFrame
    lows: np.ndarray
    highs: np.ndarray
    suffix_highs: np.ndarray
    rsi14: pd.Series
    ema9: pd.Series
    average_volume: float
    atr_value: float
    interval: timedelta


def _frame_context(frame: pd.DataFrame, atr_value: float) -> _FrameContext:
    highs = frame["high"].to_numpy(dtype=float)
    volume = frame["volume"]
    average_volume = float(volume.iloc[-21:-1].mean()) if len(volume) >= 21 else float(volume.mean())
    return _FrameContext(
        frame=frame,
        lows=frame["low"].to_numpy(dtype=float),
        highs=highs,
        suffix_highs=np.maximum.accumulate(highs[::-1])[::-1],
        rsi14=rsi(frame["close"], 14),
        ema9=ema(frame["close"], 9),
        average_volume=average_volume,
        atr_value=atr_value,
        interval=timedelta(milliseconds=INTERVAL_MS_FOR(frame)),
    )


def _dt(value: Any) -> datetime:
    if isinstance(value, pd.Timestamp):
        return value.to_pydatetime()
    if isinstance(value, datetime):
        return value
    raise TypeError(f"unsupported timestamp: {type(value)!r}")


def _factor_component(name: str, value: float, factor: float, explanation: str) -> dict[str, Any]:
    bounded = max(0.0, min(1.0, float(factor)))
    return {
        "value": round(float(value), 6),
        "factor": round(bounded, 6),
        "points": round(MAX_POINTS[name] * bounded, 4),
        "max_points": MAX_POINTS[name],
        "explanation": explanation,
    }


def build_score_components(
    *,
    touches: int,
    reaction_percent: float,
    relative_volume: float,
    momentum_factor: float,
    structure_factor: float,
    recency_factor: float,
    data_quality: float,
    confluence_factor: float = 0.4,
) -> dict[str, dict[str, Any]]:
    return {
        "touches": _factor_component("touches", touches, min(touches / 4, 1), "Distinct retests of the zone"),
        "reaction": _factor_component(
            "reaction",
            reaction_percent,
            min(max(reaction_percent, 0) / 3, 1),
            "Largest observed rebound from the zone, measured only after confirmation",
        ),
        "volume": _factor_component(
            "volume",
            relative_volume,
            (relative_volume - 0.7) / 1.3,
            "Current volume relative to its causal 20-bar average",
        ),
        "momentum": _factor_component(
            "momentum", momentum_factor, momentum_factor, "RSI turn, candle rejection and EMA reclaim"
        ),
        "structure": _factor_component(
            "structure", structure_factor, structure_factor, "Higher-low, range or support structure"
        ),
        "confluence": _factor_component(
            "confluence",
            confluence_factor,
            confluence_factor,
            "Nearby independently detected floors on other timeframes",
        ),
        "recency": _factor_component(
            "recency", recency_factor, recency_factor, "Recency of the floor origin"
        ),
        "data_quality": _factor_component(
            "data_quality", data_quality, data_quality / 100, "Validated closed-candle input quality"
        ),
    }


def _touch_stats(
    frame: pd.DataFrame,
    low: float,
    high: float,
    *,
    start: int,
    atr_value: float,
    context: _FrameContext | None = None,
) -> tuple[int, float]:
    touches = 0
    reaction = 0.0
    last_touch = -10
    tolerance = max(atr_value * 0.35, high * 0.0005)
    lows = context.lows if context is not None else frame["low"].to_numpy(dtype=float)
    suffix_highs = (
        context.suffix_highs
        if context is not None
        else np.maximum.accumulate(frame["high"].to_numpy(dtype=float)[::-1])[::-1]
    )
    for position in range(max(1, start), len(frame)):
        bar_low = float(lows[position])
        if low - tolerance <= bar_low <= high + tolerance and position - last_touch >= 2:
            touches += 1
            last_touch = position
            if high > 0:
                reaction = max(reaction, (float(suffix_highs[position]) - high) / high * 100)
    return touches, reaction


def _candidate(
    frame: pd.DataFrame,
    *,
    floor_type: str,
    low: float,
    high: float,
    origin_position: int,
    confirmed_position: int,
    atr_value: float,
    structure_factor: float,
    reasons: list[str],
    data_quality: float,
    details: dict[str, Any] | None = None,
    context: _FrameContext | None = None,
) -> FloorCandidate | None:
    if not all(np.isfinite(value) and value > 0 for value in (low, high, atr_value)) or high < low:
        return None
    close = frame["close"]
    volume = frame["volume"]
    current_close = float(close.iloc[-1])
    if current_close <= 0 or abs(current_close - low) / current_close > 0.25:
        return None
    context = context or _frame_context(frame, atr_value)
    touches, reaction = _touch_stats(
        frame, low, high, start=confirmed_position, atr_value=atr_value, context=context
    )
    average_volume = context.average_volume
    current_volume = float(volume.iloc[-1])
    relative_volume = current_volume / average_volume if average_volume > 0 else 0.0
    rsi14 = context.rsi14
    ema9 = context.ema9
    current_rsi = float(rsi14.iloc[-1]) if np.isfinite(rsi14.iloc[-1]) else 50.0
    previous_rsi = float(rsi14.iloc[-2]) if len(rsi14) > 1 and np.isfinite(rsi14.iloc[-2]) else current_rsi
    current = frame.iloc[-1]
    candle_range = max(float(current["high"] - current["low"]), 1e-12)
    close_location = (float(current["close"]) - float(current["low"])) / candle_range
    momentum = 0.0
    momentum += 0.25 if current_rsi > previous_rsi else 0.0
    momentum += 0.25 if float(current["close"]) > float(current["open"]) else 0.0
    momentum += 0.20 if close_location >= 0.6 else 0.0
    momentum += 0.15 if np.isfinite(ema9.iloc[-1]) and current_close > float(ema9.iloc[-1]) else 0.0
    momentum += 0.15 if touches >= 2 and reaction > 0 else 0.0
    bars_since_origin = max(0, len(frame) - 1 - origin_position)
    recency = max(0.0, 1 - bars_since_origin / max(50, len(frame)))
    components = build_score_components(
        touches=touches,
        reaction_percent=reaction,
        relative_volume=relative_volume,
        momentum_factor=momentum,
        structure_factor=structure_factor,
        recency_factor=recency,
        data_quality=data_quality,
    )
    interval = context.interval
    return FloorCandidate(
        floor_type=floor_type,
        price_low=float(low),
        price_high=float(high),
        reference_price=float((low + high) / 2),
        origin_time=_dt(frame.index[origin_position]),
        confirmed_at=_dt(frame.index[confirmed_position]) + interval,
        touches=touches,
        reaction_percent=reaction,
        components=components,
        reasons=reasons,
        details={
            **(details or {}),
            "atr": atr_value,
            "relative_volume": relative_volume,
            "rsi": current_rsi,
            "close_location": close_location,
            "calibration": "UNcalibrated analytical score; not a reversal probability",
        },
    )


def INTERVAL_MS_FOR(frame: pd.DataFrame) -> int:
    if len(frame.index) >= 2:
        delta = frame.index[-1] - frame.index[-2]
        return max(1, int(delta.total_seconds() * 1000))
    return 60_000


def _merge_nearby(candidates: list[FloorCandidate], atr_value: float) -> list[FloorCandidate]:
    """Remove same-type duplicate zones while preserving the strongest explanation."""
    ordered = sorted(candidates, key=lambda item: item.score, reverse=True)
    result: list[FloorCandidate] = []
    for candidate in ordered:
        duplicate = False
        for existing in result:
            if candidate.floor_type != existing.floor_type:
                continue
            overlap = min(candidate.price_high, existing.price_high) - max(
                candidate.price_low, existing.price_low
            )
            if overlap >= -atr_value * 0.2:
                duplicate = True
                break
        if not duplicate:
            result.append(candidate)
    return result


def detect_floor_candidates(
    frame: pd.DataFrame,
    timeframe: str,
    *,
    lookback: int = 250,
    data_quality: float = 100.0,
) -> list[FloorCandidate]:
    """Detect currently relevant floors using only the supplied closed-candle prefix."""
    required = {"open", "high", "low", "close", "volume"}
    if not required.issubset(frame.columns):
        raise ValueError(f"missing floor-detection columns: {sorted(required - set(frame.columns))}")
    if timeframe not in INTERVAL_MS:
        raise ValueError(f"unsupported timeframe: {timeframe}")
    if len(frame) < 60 or not frame.index.is_monotonic_increasing or not frame.index.is_unique:
        return []
    frame = frame.iloc[-max(lookback, 80) :].copy()
    atr_series = atr(frame, 14)
    if not np.isfinite(atr_series.iloc[-1]) or float(atr_series.iloc[-1]) <= 0:
        return []
    atr_value = float(atr_series.iloc[-1])
    current_low = float(frame["low"].iloc[-1])
    current_close = float(frame["close"].iloc[-1])
    candidates: list[FloorCandidate] = []
    context = _frame_context(frame, atr_value)

    def relevant(low: float, high: float) -> bool:
        reference = (low + high) / 2
        return current_close > 0 and abs(current_close - reference) / current_close <= 0.12

    # Confirmed swing lows are only visible at origin + right bars.
    pivots = confirmed_pivots(frame, left=3, right=3)
    swing_lows: list[tuple[int, float, int]] = []
    for position in range(len(frame)):
        origin = pivots["swing_low_origin"].iloc[position]
        if pd.isna(origin):
            continue
        origin_position = frame.index.get_loc(origin)
        if not isinstance(origin_position, int):
            continue
        price = float(pivots["swing_low"].iloc[position])
        swing_lows.append((position, price, origin_position))
        zone_high = price + atr_value * 0.25
        if not relevant(price, zone_high):
            continue
        candidate = _candidate(
            frame,
            floor_type="SWING_LOW",
            low=price,
            high=zone_high,
            origin_position=origin_position,
            confirmed_position=position,
            atr_value=atr_value,
            structure_factor=0.65,
            reasons=["Swing low confirmed by three right-hand closed candles"],
            data_quality=data_quality,
            details={"pivot_confirmation_bars": 3},
            context=context,
        )
        if candidate:
            candidates.append(candidate)

    if len(swing_lows) >= 2:
        previous = swing_lows[-2]
        latest = swing_lows[-1]
        higher_low = latest[1] > previous[1]
        zone_high = latest[1] + atr_value * 0.3
        candidate = (
            _candidate(
                frame,
                floor_type="STRUCTURAL_FLOOR",
                low=latest[1],
                high=zone_high,
                origin_position=latest[2],
                confirmed_position=latest[0],
                atr_value=atr_value,
                structure_factor=0.95 if higher_low else 0.45,
                reasons=[
                    "Higher-low market structure" if higher_low else "Latest confirmed structural low",
                    "Previous confirmed swing low used as structure reference",
                ],
                data_quality=data_quality,
                details={"higher_low": higher_low, "previous_swing_low": previous[1]},
                context=context,
            )
            if relevant(latest[1], zone_high)
            else None
        )
        if candidate:
            candidates.append(candidate)

    # Rolling-window floors use only bars before the current bar, so the level was known
    # before evaluating the current touch/approach.
    for window in (20, 50, 100):
        if len(frame) <= window + 2:
            continue
        prior = frame.iloc[:-1]
        segment = prior.iloc[-window:]
        low = float(segment["low"].min())
        origin_position = int(segment["low"].to_numpy().argmin()) + len(frame) - 1 - len(segment)
        zone_high = low + atr_value * 0.2
        if not relevant(low, zone_high):
            continue
        candidate = _candidate(
            frame,
            floor_type="ROLLING_FLOOR",
            low=low,
            high=zone_high,
            origin_position=origin_position,
            # A trailing-window low is observable on the origin bar's close.  Keeping this
            # timestamp fixed prevents the same rolling floor from being re-confirmed/backdated.
            confirmed_position=origin_position,
            atr_value=atr_value,
            structure_factor=0.55 + (0.1 if window >= 50 else 0),
            reasons=[f"Lowest low of the prior {window} closed candles"],
            data_quality=data_quality,
            details={"window": window},
            context=context,
        )
        if candidate:
            candidates.append(candidate)

    # Horizontal range floor: established range and repeated lower-boundary reactions.
    if len(frame) >= 50:
        range_frame = frame.iloc[-43:-3]
        range_low = float(range_frame["low"].min())
        range_high = float(range_frame["high"].max())
        width_percent = (range_high - range_low) / range_low * 100 if range_low > 0 else 999
        zone_high = range_low + atr_value * 0.25
        tolerance = atr_value * 0.35
        touches = sum(1 for value in range_frame["low"] if abs(float(value) - range_low) <= tolerance)
        if (
            width_percent <= 15
            and touches >= 2
            and current_close >= range_low - atr_value * 0.2
            and relevant(range_low, zone_high)
        ):
            range_start = len(frame) - 43
            origin_position = int(range_frame["low"].to_numpy().argmin()) + range_start
            touch_positions = [
                position
                for position, value in enumerate(range_frame["low"])
                if abs(float(value) - range_low) <= tolerance
            ]
            # The range floor is confirmable on the second observed test, not on every new bar.
            confirmation_position = range_start + touch_positions[1]
            candidate = _candidate(
                frame,
                floor_type="RANGE_FLOOR",
                low=range_low,
                high=zone_high,
                origin_position=origin_position,
                confirmed_position=confirmation_position,
                atr_value=atr_value,
                structure_factor=min(1.0, 0.55 + touches * 0.1),
                reasons=[
                    f"Horizontal range boundary with {touches} lower-zone tests",
                    f"Range width {width_percent:.2f}%",
                ],
                data_quality=data_quality,
                details={"range_low": range_low, "range_high": range_high, "range_tests": touches},
                context=context,
            )
            if candidate:
                candidates.append(candidate)

    prior_lows = frame["low"].iloc[:-1]
    if len(prior_lows) >= 20:
        prior_20_low = float(prior_lows.iloc[-20:].min())
        candle_range = max(float(frame["high"].iloc[-1] - frame["low"].iloc[-1]), 1e-12)
        close_location = (current_close - current_low) / candle_range
        current_open = float(frame["open"].iloc[-1])
        if current_low < prior_20_low and close_location >= 0.5:
            zone_high = current_low + atr_value * 0.3
            candidate = _candidate(
                frame,
                floor_type="NEW_LOW",
                low=current_low,
                high=zone_high,
                origin_position=len(frame) - 1,
                confirmed_position=len(frame) - 1,
                atr_value=atr_value,
                structure_factor=0.45,
                reasons=["New 20-bar low with a close in the upper half of the candle"],
                data_quality=data_quality,
                details={"prior_20_low": prior_20_low, "close_location": close_location},
                context=context,
            )
            if candidate:
                candidates.append(candidate)
            rsi14 = rsi(frame["close"], 14)
            bullish_momentum = (
                np.isfinite(rsi14.iloc[-1])
                and np.isfinite(rsi14.iloc[-2])
                and float(rsi14.iloc[-1]) > float(rsi14.iloc[-2])
            )
            if close_location >= 0.65 and current_close > current_open and bullish_momentum:
                candidate = _candidate(
                    frame,
                    floor_type="POTENTIAL_REVERSAL",
                    low=current_low,
                    high=zone_high,
                    origin_position=len(frame) - 1,
                    confirmed_position=len(frame) - 1,
                    atr_value=atr_value,
                    structure_factor=0.7,
                    reasons=[
                        "Liquidity sweep below the prior 20-bar low",
                        "Bullish rejection close with rising RSI",
                    ],
                    data_quality=data_quality,
                    details={"prior_20_low": prior_20_low, "close_location": close_location},
                    context=context,
                )
                if candidate:
                    candidates.append(candidate)

    nearby = [
        candidate
        for candidate in candidates
        if abs(current_close - candidate.reference_price) / current_close <= 0.12
    ]
    return _merge_nearby(nearby, atr_value)


def decide_stage(
    frame: pd.DataFrame,
    *,
    price_low: float,
    price_high: float,
    max_distance_percent: float,
) -> StageDecision | None:
    """Classify the current closed-bar lifecycle stage without using future bars."""
    if len(frame) < 20:
        return None
    current = frame.iloc[-1]
    previous = frame.iloc[-2]
    close = float(current["close"])
    low = float(current["low"])
    open_ = float(current["open"])
    atr_series = atr(frame, 14)
    atr_value = float(atr_series.iloc[-1]) if np.isfinite(atr_series.iloc[-1]) else 0.0
    if close < price_low - max(atr_value * 0.1, price_low * 0.0005):
        return StageDecision(
            "BROKEN",
            (close - price_high) / close * 100,
            ["Closed below the floor and its volatility buffer", "Floor break is not a buy signal"],
        )
    if low <= price_high and close >= price_low:
        candle_range = max(float(current["high"] - current["low"]), 1e-12)
        close_location = (close - low) / candle_range
        rsi14 = rsi(frame["close"], 14)
        ema9 = ema(frame["close"], 9)
        rsi_rising = (
            np.isfinite(rsi14.iloc[-1])
            and np.isfinite(rsi14.iloc[-2])
            and float(rsi14.iloc[-1]) > float(rsi14.iloc[-2])
        )
        rejection = close_location >= 0.6 and close > open_
        probable = rejection and (
            close > float(previous["high"]) or (rsi_rising and close > float(previous["close"]))
        )
        touched_recently = any(
            float(frame["low"].iloc[position]) <= price_high
            and float(frame["close"].iloc[position]) >= price_low
            for position in range(max(0, len(frame) - 3), len(frame))
        )
        confirmed = (
            probable
            and touched_recently
            and close > price_high + atr_value * 0.1
            and np.isfinite(ema9.iloc[-1])
            and close > float(ema9.iloc[-1])
        )
        reasons = [
            f"Price touched the zone; close location {close_location:.2f}",
            f"RSI rising: {rsi_rising}; rejection candle: {rejection}",
        ]
        if confirmed:
            return StageDecision("CONFIRMED_REVERSAL", (close - price_high) / close * 100, reasons)
        if probable:
            return StageDecision("PROBABLE_FLOOR", (close - price_high) / close * 100, reasons)
        return StageDecision("TOUCHED", (close - price_high) / close * 100, reasons)
    if close > price_high:
        distance = (close - price_high) / close * 100
        if distance <= max_distance_percent:
            return StageDecision(
                "APPROACHING",
                distance,
                [f"Close is {distance:.3f}% above the floor zone"],
            )
    return None


def stage_allowed(stage: str) -> bool:
    return stage in ALERT_STAGES


__all__ = [
    "FloorCandidate",
    "StageDecision",
    "build_score_components",
    "decide_stage",
    "detect_floor_candidates",
    "stage_allowed",
]
