from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from titan.modules.intelligence.indicators import (
    adx,
    atr,
    divergences,
    ema,
    market_structure,
    relative_volume,
    rsi,
)

REGIMES = (
    "STRONG_BULLISH_TREND",
    "WEAK_BULLISH_TREND",
    "STRONG_BEARISH_TREND",
    "WEAK_BEARISH_TREND",
    "SIDEWAYS",
    "HIGH_VOLATILITY",
    "LOW_VOLATILITY",
    "BREAKOUT",
    "BREAKDOWN",
    "REVERSAL_CANDIDATE",
    "UNCERTAIN",
)


@dataclass(frozen=True, slots=True)
class RegimeResult:
    regime: str
    confidence: float
    observed_at: datetime
    features: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "regime": self.regime,
            "confidence": self.confidence,
            "observed_at": self.observed_at.isoformat(),
            "features": self.features,
        }


def _finite(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if np.isfinite(result) else None


def detect_regime(
    frame: pd.DataFrame,
    *,
    btc_frame: pd.DataFrame | None = None,
    oi_change_percent: float | None = None,
    funding_rate: float | None = None,
    data_quality_score: float = 100.0,
) -> RegimeResult:
    if frame.empty:
        return RegimeResult("UNCERTAIN", 0.0, datetime.now(tz=UTC), {"reason": "EMPTY_DATA"})
    if len(frame) < 60:
        return RegimeResult(
            "UNCERTAIN", 0.0, frame.index[-1].to_pydatetime(), {"reason": "INSUFFICIENT_BARS"}
        )
    if data_quality_score < 95:
        return RegimeResult(
            "UNCERTAIN",
            0.0,
            frame.index[-1].to_pydatetime(),
            {"reason": "DATA_QUALITY_BELOW_THRESHOLD", "data_quality_score": data_quality_score},
        )

    close = frame["close"]
    ema20 = ema(close, 20)
    ema50 = ema(close, 50)
    ema200 = ema(close, 200)
    adx_frame = adx(frame, 14)
    atr_percent = atr(frame, 14) / close * 100
    rsi14 = rsi(close, 14)
    rel_volume = relative_volume(frame["volume"], 20)
    structure = market_structure(frame)
    divergence = divergences(frame, rsi14, left=3, right=3)

    current_close = float(close.iloc[-1])
    current_adx = _finite(adx_frame["adx"].iloc[-1])
    current_rsi = _finite(rsi14.iloc[-1])
    current_atr_percent = _finite(atr_percent.iloc[-1])
    current_rel_volume = _finite(rel_volume.iloc[-1])
    if any(value is None for value in (current_adx, current_rsi, current_atr_percent, current_rel_volume)):
        return RegimeResult(
            "UNCERTAIN",
            0.0,
            frame.index[-1].to_pydatetime(),
            {"reason": "INDICATOR_WARMUP_INCOMPLETE"},
        )

    assert current_adx is not None
    assert current_rsi is not None
    assert current_atr_percent is not None
    assert current_rel_volume is not None

    ema_fast = float(ema20.iloc[-1])
    ema_medium = float(ema50.iloc[-1])
    ema_slow = float(ema200.iloc[-1]) if np.isfinite(ema200.iloc[-1]) else None
    bullish_structure = structure["structure"].iloc[-1] == "BULLISH"
    bearish_structure = structure["structure"].iloc[-1] == "BEARISH"

    direction_score = 0
    direction_score += 1 if current_close > ema_fast else -1
    direction_score += 1 if ema_fast > ema_medium else -1
    if ema_slow is not None:
        direction_score += 1 if ema_medium > ema_slow else -1
    if bullish_structure:
        direction_score += 1
    elif bearish_structure:
        direction_score -= 1

    volatility_window = atr_percent.dropna().iloc[-100:]
    volatility_percentile = (
        float((volatility_window <= current_atr_percent).mean()) if len(volatility_window) >= 20 else 0.5
    )
    recent_high = frame["high"].shift(1).rolling(20, min_periods=20).max().iloc[-1]
    recent_low = frame["low"].shift(1).rolling(20, min_periods=20).min().iloc[-1]
    breakout = bool(np.isfinite(recent_high) and current_close > recent_high and current_rel_volume >= 1.2)
    breakdown = bool(np.isfinite(recent_low) and current_close < recent_low and current_rel_volume >= 1.2)
    reversal = bool(
        divergence[["regular_bullish", "regular_bearish"]].iloc[-3:].any().any()
        and (current_rsi <= 40 or current_rsi >= 60)
    )

    regime = "UNCERTAIN"
    confidence = 0.4
    if breakout:
        regime, confidence = "BREAKOUT", min(0.9, 0.55 + (current_rel_volume - 1.2) * 0.15)
    elif breakdown:
        regime, confidence = "BREAKDOWN", min(0.9, 0.55 + (current_rel_volume - 1.2) * 0.15)
    elif reversal:
        regime, confidence = "REVERSAL_CANDIDATE", 0.55
    elif current_adx >= 25 and direction_score >= 3:
        regime, confidence = "STRONG_BULLISH_TREND", min(0.95, 0.55 + current_adx / 100)
    elif current_adx >= 25 and direction_score <= -3:
        regime, confidence = "STRONG_BEARISH_TREND", min(0.95, 0.55 + current_adx / 100)
    elif current_adx >= 15 and direction_score >= 2:
        regime, confidence = "WEAK_BULLISH_TREND", 0.6
    elif current_adx >= 15 and direction_score <= -2:
        regime, confidence = "WEAK_BEARISH_TREND", 0.6
    elif current_adx < 15 and volatility_percentile >= 0.8:
        regime, confidence = "HIGH_VOLATILITY", 0.6
    elif current_adx < 15 and volatility_percentile <= 0.2:
        regime, confidence = "LOW_VOLATILITY", 0.6
    elif current_adx < 20:
        regime, confidence = "SIDEWAYS", 0.6

    btc_condition = None
    if btc_frame is not None and len(btc_frame) >= 50:
        btc_close = btc_frame["close"]
        btc_ema20 = ema(btc_close, 20).iloc[-1]
        btc_ema50 = ema(btc_close, 50).iloc[-1]
        btc_condition = "BULLISH" if btc_ema20 > btc_ema50 else "BEARISH"
        if regime.endswith("BULLISH_TREND") and btc_condition == "BEARISH":
            confidence = max(0.35, confidence - 0.15)
        elif regime.endswith("BEARISH_TREND") and btc_condition == "BULLISH":
            confidence = max(0.35, confidence - 0.15)
        elif (regime.endswith("BULLISH_TREND") and btc_condition == "BULLISH") or (
            regime.endswith("BEARISH_TREND") and btc_condition == "BEARISH"
        ):
            confidence = min(0.95, confidence + 0.05)

    features = {
        "close": current_close,
        "ema_20": ema_fast,
        "ema_50": ema_medium,
        "ema_200": ema_slow,
        "adx": current_adx,
        "rsi": current_rsi,
        "atr_percent": current_atr_percent,
        "relative_volume": current_rel_volume,
        "volatility_percentile": volatility_percentile,
        "direction_score": direction_score,
        "market_structure": structure["structure"].iloc[-1],
        "btc_condition": btc_condition,
        "oi_change_percent": oi_change_percent,
        "funding_rate": funding_rate,
        "data_quality_score": data_quality_score,
    }
    return RegimeResult(regime, round(confidence, 4), frame.index[-1].to_pydatetime(), features)
