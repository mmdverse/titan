import numpy as np
import pandas as pd
import pytest

from titan.modules.intelligence.indicators import (
    add_standard_indicators,
    adx,
    atr,
    bollinger_bands,
    breakout_breakdown,
    confirmed_pivots,
    divergences,
    ema,
    macd,
    obv,
    relative_volume,
    rsi,
    sma,
    stochastic_rsi,
    supertrend,
    true_range,
    volume_profile,
    vwap,
)


def frame(rows: int = 300) -> pd.DataFrame:
    index = pd.date_range("2025-01-01", periods=rows, freq="h", tz="UTC")
    trend = np.linspace(100, 180, rows)
    cycle = np.sin(np.arange(rows) / 6) * 3
    close = trend + cycle
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) + 1.5
    low = np.minimum(open_, close) - 1.5
    volume = 1000 + (np.arange(rows) % 17) * 30
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=index,
    )


def test_sma_and_ema_have_explicit_warmup() -> None:
    series = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
    assert sma(series, 3).tolist()[2:] == [2.0, 3.0, 4.0]
    assert sma(series, 3).isna().sum() == 2
    ema_values = ema(series, 3)
    assert ema_values.iloc[:2].isna().all()
    assert ema_values.iloc[-1] == pytest.approx(4.0625)


def test_rsi_extremes_and_warmup() -> None:
    rising = pd.Series(np.arange(1, 40, dtype=float))
    falling = pd.Series(np.arange(40, 1, -1, dtype=float))
    assert rsi(rising, 14).iloc[-1] == 100
    assert rsi(falling, 14).iloc[-1] == 0
    assert rsi(rising, 14).iloc[:14].isna().all()


def test_macd_stochastic_adx_and_volatility_outputs() -> None:
    data = frame()
    macd_frame = macd(data["close"])
    stoch = stochastic_rsi(data["close"])
    adx_frame = adx(data)
    bands = bollinger_bands(data["close"])
    assert {"macd", "macd_signal", "macd_histogram"} <= set(macd_frame)
    assert stoch["stoch_rsi_k"].dropna().between(0, 100).all()
    assert adx_frame["adx"].dropna().between(0, 100).all()
    assert (bands["bb_upper"].dropna() >= bands["bb_middle"].dropna()).all()
    assert (bands["bb_middle"].dropna() >= bands["bb_lower"].dropna()).all()


def test_supertrend_direction_and_atr() -> None:
    data = frame()
    result = supertrend(data)
    assert set(result["supertrend_direction"].dropna().unique()) <= {-1, 0, 1}
    assert result["supertrend"].notna().sum() > 200
    ranges = true_range(data)
    assert (ranges >= data["high"] - data["low"]).all()
    assert atr(data).dropna().gt(0).all()


def test_volume_indicators_and_profile() -> None:
    data = frame()
    assert relative_volume(data["volume"]).iloc[-1] == pytest.approx(
        data["volume"].iloc[-1] / data["volume"].iloc[-20:].mean()
    )
    expected_obv = (np.sign(data["close"].diff()).fillna(0) * data["volume"]).cumsum()
    pd.testing.assert_series_equal(obv(data["close"], data["volume"]), expected_obv.rename("obv"))
    assert vwap(data).notna().all()
    profile = volume_profile(data, bins=10)
    assert len(profile) == 10
    assert profile["volume"].sum() == pytest.approx(data["volume"].sum())


def test_breakout_uses_only_prior_bars() -> None:
    data = frame()
    result = breakout_breakdown(data, lookback=20)
    position = 100
    expected = data["high"].iloc[position - 20 : position].max()
    assert result["resistance"].iloc[position] == expected


def test_pivot_is_emitted_at_confirmation_not_origin() -> None:
    index = pd.date_range("2026-01-01", periods=15, freq="h", tz="UTC")
    high = [10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 20, 10, 10, 10, 10]
    low = [5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 1]
    data = pd.DataFrame({"high": high, "low": low}, index=index)
    pivots = confirmed_pivots(data, left=2, right=3)
    assert pd.isna(pivots["swing_high"].iloc[10])
    assert pd.isna(pivots["swing_high"].iloc[12])
    assert pivots["swing_high"].iloc[13] == 20
    assert pivots["swing_high_origin"].iloc[13] == index[10]
    assert pivots["swing_low"].iloc[:13].isna().all()


def test_divergence_output_has_no_signal_before_confirmation_window() -> None:
    data = frame(100)
    oscillator = rsi(data["close"]).bfill()
    result = divergences(data, oscillator, left=3, right=3)
    assert not result.iloc[:6].any().any()
    assert list(result.columns) == ["regular_bullish", "regular_bearish", "hidden_bullish", "hidden_bearish"]


def test_indicator_values_do_not_change_when_future_bars_are_appended() -> None:
    data = frame()
    baseline = add_standard_indicators(data.iloc[:220])
    extended = add_standard_indicators(data)
    columns = ["ema_20", "rsi_14", "atr_14", "macd", "bb_upper", "obv", "vwap"]
    for column in columns:
        pd.testing.assert_series_equal(
            baseline[column].iloc[-20:], extended[column].iloc[200:220], check_names=False
        )


def test_standard_indicator_bundle_is_composable() -> None:
    result = add_standard_indicators(frame())
    expected = {
        "ema_9",
        "ema_20",
        "ema_50",
        "ema_100",
        "ema_200",
        "rsi_14",
        "macd",
        "stoch_rsi_k",
        "cci_20",
        "adx",
        "supertrend",
        "atr_14",
        "bb_upper",
        "kc_upper",
        "relative_volume_20",
        "obv",
        "vwap",
        "structure",
        "regular_bullish",
        "breakout",
        "bullish_engulfing",
    }
    assert expected <= set(result.columns)
    assert len(result) == 300
