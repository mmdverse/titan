import numpy as np
import pandas as pd

from titan.modules.intelligence.regime import REGIMES, detect_regime


def test_regime_is_explicitly_uncertain_with_insufficient_or_bad_data() -> None:
    index = pd.date_range("2026-01-01", periods=20, freq="h", tz="UTC")
    frame = pd.DataFrame({"open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 100}, index=index)
    assert detect_regime(frame).regime == "UNCERTAIN"
    long = pd.concat([frame] * 10)
    long.index = pd.date_range("2026-01-01", periods=200, freq="h", tz="UTC")
    assert detect_regime(long, data_quality_score=80).regime == "UNCERTAIN"


def test_strong_uptrend_is_detected_without_future_data() -> None:
    rows = 300
    index = pd.date_range("2025-01-01", periods=rows, freq="h", tz="UTC")
    close = np.linspace(100, 300, rows)
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    frame = pd.DataFrame(
        {
            "open": open_,
            "high": np.maximum(open_, close) + 1,
            "low": np.minimum(open_, close) - 1,
            "close": close,
            "volume": np.full(rows, 1000.0),
        },
        index=index,
    )
    result = detect_regime(frame)
    assert result.regime in REGIMES
    assert result.regime in {"STRONG_BULLISH_TREND", "WEAK_BULLISH_TREND", "BREAKOUT"}
    assert result.confidence > 0
    assert result.features["adx"] > 20
