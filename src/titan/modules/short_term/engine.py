"""Causal short-horizon setup detection.

The engine is deliberately separate from the research/promotion pipeline.  It produces
technical, short-lived scenarios from closed candles; it does not claim that a setup has passed
historical validation and it never routes an order.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from titan.exchange.toobit.client import INTERVAL_MS
from titan.modules.intelligence.indicators import adx, atr, ema, macd, rsi, true_range

SHORT_TERM_TIMEFRAMES = ("1m", "3m", "5m", "15m", "30m", "1h", "4h")


@dataclass(frozen=True, slots=True)
class SetupCandidate:
    setup: str
    direction: str
    timeframe: str
    score: float
    entry_low: float
    entry_high: float
    stop_loss: float
    tp1: float
    tp2: float
    tp3: float
    risk_reward: float
    signal_time: datetime
    expires_at: datetime
    reasons: list[str]
    indicators: dict[str, Any]
    context: dict[str, Any] = field(default_factory=dict)


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if np.isfinite(result) else default


def _points(condition: bool, value: float) -> float:
    return value if condition else 0.0


@dataclass(frozen=True, slots=True)
class _SetupFrame:
    """Frame-invariant indicator values computed once per closed candle window."""

    observed_at: datetime
    price: float
    current_open: float
    candle_range: float
    close_location: float
    values: dict[str, float]
    relative_volume: float
    recent_low: float
    recent_high: float
    prior_high: float
    prior_low: float
    high_prev2: float
    low_prev2: float
    low_tail: np.ndarray
    high_tail: np.ndarray
    ema21_tail: np.ndarray
    ema50_tail: np.ndarray


def _prepare_setup_frame(frame: pd.DataFrame) -> _SetupFrame | None:
    if len(frame) < 210:
        return None
    close = frame["close"]
    high = frame["high"]
    low = frame["low"]
    volume = frame["volume"]
    current_high = float(high.iloc[-1])
    current_low = float(low.iloc[-1])
    current_open = float(frame["open"].iloc[-1])
    price = float(close.iloc[-1])
    if price <= 0:
        return None

    ema9 = ema(close, 9)
    ema21 = ema(close, 21)
    ema50 = ema(close, 50)
    ema200 = ema(close, 200)
    rsi14 = rsi(close, 14)
    tr = true_range(frame)
    atr14 = atr(frame, 14, _tr=tr)
    adx14 = adx(frame, 14, _tr=tr)
    macd_frame = macd(close)
    values = {
        "ema9": _finite(ema9.iloc[-1]),
        "ema21": _finite(ema21.iloc[-1]),
        "ema50": _finite(ema50.iloc[-1]),
        "ema200": _finite(ema200.iloc[-1]),
        "rsi": _finite(rsi14.iloc[-1], 50),
        "rsi_previous": _finite(rsi14.iloc[-2], 50),
        "atr": _finite(atr14.iloc[-1]),
        "adx": _finite(adx14["adx"].iloc[-1]),
        "plus_di": _finite(adx14["plus_di"].iloc[-1]),
        "minus_di": _finite(adx14["minus_di"].iloc[-1]),
        "macd_histogram": _finite(macd_frame["macd_histogram"].iloc[-1]),
        "macd_histogram_previous": _finite(macd_frame["macd_histogram"].iloc[-2]),
    }
    if values["atr"] <= 0 or values["ema200"] <= 0:
        return None
    candle_range = max(current_high - current_low, 1e-12)
    close_location = (price - current_low) / candle_range
    average_volume = float(volume.iloc[-21:-1].mean())
    relative_volume = float(volume.iloc[-1]) / average_volume if average_volume > 0 else 0.0
    observed_at = frame.index[-1]
    if isinstance(observed_at, pd.Timestamp):
        observed_at = observed_at.to_pydatetime()
    return _SetupFrame(
        observed_at=observed_at,
        price=price,
        current_open=current_open,
        candle_range=candle_range,
        close_location=close_location,
        values=values,
        relative_volume=relative_volume,
        recent_low=float(low.iloc[-10:].min()),
        recent_high=float(high.iloc[-10:].max()),
        prior_high=float(high.iloc[-21:-1].max()),
        prior_low=float(low.iloc[-21:-1].min()),
        high_prev2=float(high.iloc[-2]),
        low_prev2=float(low.iloc[-2]),
        low_tail=low.to_numpy(dtype=float)[-4:-1],
        high_tail=high.to_numpy(dtype=float)[-4:-1],
        ema21_tail=ema21.to_numpy(dtype=float)[-4:-1],
        ema50_tail=ema50.to_numpy(dtype=float)[-4:-1],
    )


def _score_setup(
    frame: pd.DataFrame | _SetupFrame,
    *,
    setup: str,
    direction: str,
    timeframe: str,
    higher_bias: float,
) -> SetupCandidate | None:
    prep = _prepare_setup_frame(frame) if isinstance(frame, pd.DataFrame) else frame
    if prep is None:
        return None
    values = prep.values
    price = prep.price
    candle_range = prep.candle_range
    close_location = prep.close_location
    relative_volume = prep.relative_volume
    recent_low = prep.recent_low
    recent_high = prep.recent_high
    prior_high = prep.prior_high
    prior_low = prep.prior_low
    long = direction == "LONG"

    trend = 0.0
    trend += _points(values["ema9"] > values["ema21"] if long else values["ema9"] < values["ema21"], 8)
    trend += _points(values["ema21"] > values["ema50"] if long else values["ema21"] < values["ema50"], 8)
    trend += _points(price > values["ema200"] if long else price < values["ema200"], 5)
    trend += _points(
        values["adx"] >= 18
        and (values["plus_di"] > values["minus_di"] if long else values["minus_di"] > values["plus_di"]),
        4,
    )

    momentum = 0.0
    momentum += _points(values["macd_histogram"] > 0 if long else values["macd_histogram"] < 0, 6)
    momentum += _points(
        values["macd_histogram"] > values["macd_histogram_previous"]
        if long
        else values["macd_histogram"] < values["macd_histogram_previous"],
        5,
    )
    rsi_ok = 50 <= values["rsi"] <= 70 if long else 30 <= values["rsi"] <= 50
    momentum += _points(rsi_ok, 5)
    momentum += _points(
        values["rsi"] > values["rsi_previous"] if long else values["rsi"] < values["rsi_previous"], 4
    )

    structure = 0.0
    reasons: list[str] = []
    if setup == "TREND_PULLBACK":
        trend_ok = values["ema21"] > values["ema50"] if long else values["ema21"] < values["ema50"]
        if not trend_ok or values["adx"] < 15:
            return None
        if long:
            pullback = any(
                float(prep.low_tail[i]) <= float(prep.ema21_tail[i]) * 1.001
                or float(prep.low_tail[i]) <= float(prep.ema50_tail[i]) * 1.002
                for i in range(3)
            )
            rejection = price > values["ema9"] and price > prep.current_open and close_location >= 0.6
        else:
            pullback = any(
                float(prep.high_tail[i]) >= float(prep.ema21_tail[i]) * 0.999
                or float(prep.high_tail[i]) >= float(prep.ema50_tail[i]) * 0.998
                for i in range(3)
            )
            rejection = price < values["ema9"] and price < prep.current_open and close_location <= 0.4
        if not pullback or not rejection:
            return None
        structure = 15 + _points(close_location >= 0.7 if long else close_location <= 0.3, 10)
        reasons.append("Trend-aligned pullback into EMA21/EMA50 with rejection close")
    elif setup == "BREAKOUT":
        breakout = price > prior_high if long else price < prior_low
        if not breakout or relative_volume < 1.2:
            return None
        structure = 18 + _points(close_location >= 0.7 if long else close_location <= 0.3, 7)
        reasons.append("Closed outside the prior 20-bar range on elevated volume")
    elif setup == "MOMENTUM":
        aligned = values["ema9"] > values["ema21"] if long else values["ema9"] < values["ema21"]
        price_ok = price > values["ema21"] if long else price < values["ema21"]
        hist_ok = values["macd_histogram"] > 0 if long else values["macd_histogram"] < 0
        rsi_band = 52 <= values["rsi"] <= 72 if long else 28 <= values["rsi"] <= 48
        if not (aligned and price_ok and hist_ok and rsi_band):
            return None
        structure = 10 + _points(price > prep.high_prev2 if long else price < prep.low_prev2, 10)
        reasons.append("EMA/MACD momentum continuation with RSI in a non-exhausted band")
    else:
        raise ValueError(f"unsupported short-term setup: {setup}")

    volume_points = 5 if relative_volume >= 1 else 0
    volume_points += 5 if relative_volume >= 1.5 else 0
    volume_points += 5 if relative_volume >= 2 else 0
    atr_percent = values["atr"] / price * 100
    volatility = _points(0.03 <= atr_percent <= 6, 5) + _points(candle_range <= values["atr"] * 2.5, 5)
    directional_bias = higher_bias if long else -higher_bias
    htf = max(0.0, min(10.0, directional_bias * 10))
    score = round(min(100.0, trend + momentum + structure + volume_points + volatility + htf), 4)
    if directional_bias < -0.35:
        return None

    # Structure-based stop with ATR bounds.  Targets are expressed in initial-risk multiples.
    if long:
        structure_stop = recent_low - values["atr"] * 0.25
        distance = min(max(price - structure_stop, values["atr"] * 1.0), values["atr"] * 2.5)
        stop = price - distance
        targets = [price + distance * multiple for multiple in (1.0, 2.0, 3.0)]
    else:
        structure_stop = recent_high + values["atr"] * 0.25
        distance = min(max(structure_stop - price, values["atr"] * 1.0), values["atr"] * 2.5)
        stop = price + distance
        targets = [price - distance * multiple for multiple in (1.0, 2.0, 3.0)]
    if stop <= 0 or any(target <= 0 for target in targets):
        return None
    max_stop_percent = {
        "1m": 2.0,
        "3m": 2.5,
        "5m": 3.0,
        "15m": 4.0,
        "30m": 5.0,
        "1h": 7.0,
        "4h": 10.0,
    }.get(timeframe, 5.0)
    if distance / price * 100 > max_stop_percent:
        return None
    entry_buffer = values["atr"] * 0.08
    reasons.extend(
        [
            f"ADX {values['adx']:.1f}; RSI {values['rsi']:.1f}",
            f"Relative volume {relative_volume:.2f}x; ATR {atr_percent:.2f}%",
            f"Higher-timeframe directional bias {directional_bias:+.2f}",
        ]
    )
    observed_at = prep.observed_at
    interval_ms = INTERVAL_MS[timeframe]
    return SetupCandidate(
        setup=setup,
        direction=direction,
        timeframe="",
        score=score,
        entry_low=price - entry_buffer,
        entry_high=price + entry_buffer,
        stop_loss=stop,
        tp1=targets[0],
        tp2=targets[1],
        tp3=targets[2],
        risk_reward=2.0,
        signal_time=observed_at + timedelta(milliseconds=interval_ms),
        expires_at=observed_at + timedelta(milliseconds=interval_ms) + timedelta(hours=24),
        reasons=reasons,
        indicators={
            **{key: round(value, 8) for key, value in values.items()},
            "relative_volume": round(relative_volume, 6),
            "close_location": round(close_location, 6),
            "atr_percent": round(atr_percent, 6),
            "trend_points": trend,
            "momentum_points": momentum,
            "structure_points": structure,
            "volume_points": volume_points,
            "volatility_points": volatility,
            "higher_timeframe_points": htf,
            "close": price,
        },
        context={"higher_timeframe_bias": higher_bias, "entry_policy": "INVALIDATION_OR_24H_V1"},
    )


def detect_short_term_setups(
    frame: pd.DataFrame,
    timeframe: str,
    *,
    higher_timeframe_bias: float = 0.0,
) -> list[SetupCandidate]:
    """Return at most one best setup per direction for the latest closed bar."""
    if timeframe not in INTERVAL_MS:
        raise ValueError(f"unsupported timeframe: {timeframe}")
    required = {"open", "high", "low", "close", "volume"}
    if not required.issubset(frame.columns) or len(frame) < 210:
        return []
    prep = _prepare_setup_frame(frame)
    if prep is None:
        return []
    candidates: list[SetupCandidate] = []
    for direction in ("LONG", "SHORT"):
        directional: list[SetupCandidate] = []
        for setup in ("TREND_PULLBACK", "BREAKOUT", "MOMENTUM"):
            candidate = _score_setup(
                prep,
                setup=setup,
                direction=direction,
                timeframe=timeframe,
                higher_bias=higher_timeframe_bias,
            )
            if candidate is not None:
                directional.append(candidate)
        if directional:
            best = max(directional, key=lambda item: item.score)
            candidates.append(replace(best, timeframe=timeframe))
    return candidates


__all__ = [
    "SHORT_TERM_TIMEFRAMES",
    "SetupCandidate",
    "detect_short_term_setups",
]
