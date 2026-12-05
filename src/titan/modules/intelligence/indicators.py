"""Deterministic technical indicators.

All functions consume closed, time-ordered candles. Rolling calculations only use current and
past observations. Confirmed pivots are emitted at their confirmation bar, never at the future
pivot's origin, so signal-time consumers cannot accidentally use lookahead information.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def _validate_length(length: int) -> None:
    if not isinstance(length, int) or length < 1:
        raise ValueError("length must be a positive integer")


def _require_columns(frame: pd.DataFrame, *columns: str) -> None:
    missing = set(columns) - set(frame.columns)
    if missing:
        raise ValueError(f"missing required columns: {sorted(missing)}")
    if not frame.index.is_monotonic_increasing or not frame.index.is_unique:
        raise ValueError("indicator input must have a unique, increasing time index")


def sma(series: pd.Series, length: int) -> pd.Series:
    _validate_length(length)
    return series.rolling(length, min_periods=length).mean().rename(f"sma_{length}")


def ema(series: pd.Series, length: int) -> pd.Series:
    _validate_length(length)
    return series.ewm(span=length, adjust=False, min_periods=length).mean().rename(f"ema_{length}")


def rma(series: pd.Series, length: int) -> pd.Series:
    _validate_length(length)
    return series.ewm(alpha=1 / length, adjust=False, min_periods=length).mean()


def rsi(close: pd.Series, length: int = 14) -> pd.Series:
    _validate_length(length)
    change = close.diff()
    gains = change.clip(lower=0)
    losses = -change.clip(upper=0)
    avg_gain = rma(gains, length)
    avg_loss = rma(losses, length)
    relative_strength = avg_gain / avg_loss.replace(0, np.nan)
    result = 100 - (100 / (1 + relative_strength))
    result = result.mask((avg_loss == 0) & (avg_gain > 0), 100.0)
    result = result.mask((avg_loss == 0) & (avg_gain == 0), 50.0)
    return result.rename(f"rsi_{length}")


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    if not 0 < fast < slow or signal < 1:
        raise ValueError("MACD requires 0 < fast < slow and signal >= 1")
    fast_ema = close.ewm(span=fast, adjust=False, min_periods=fast).mean()
    slow_ema = close.ewm(span=slow, adjust=False, min_periods=slow).mean()
    line = fast_ema - slow_ema
    signal_line = line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return pd.DataFrame({"macd": line, "macd_signal": signal_line, "macd_histogram": line - signal_line})


def stochastic_rsi(
    close: pd.Series,
    rsi_length: int = 14,
    stoch_length: int = 14,
    smooth_k: int = 3,
    smooth_d: int = 3,
) -> pd.DataFrame:
    momentum = rsi(close, rsi_length)
    lowest = momentum.rolling(stoch_length, min_periods=stoch_length).min()
    highest = momentum.rolling(stoch_length, min_periods=stoch_length).max()
    raw = (momentum - lowest) / (highest - lowest).replace(0, np.nan) * 100
    k = raw.rolling(smooth_k, min_periods=smooth_k).mean()
    d = k.rolling(smooth_d, min_periods=smooth_d).mean()
    return pd.DataFrame({"stoch_rsi_k": k, "stoch_rsi_d": d})


def roc(close: pd.Series, length: int = 12) -> pd.Series:
    _validate_length(length)
    return (close / close.shift(length) - 1).mul(100).rename(f"roc_{length}")


def true_range(frame: pd.DataFrame) -> pd.Series:
    _require_columns(frame, "high", "low", "close")
    # np.fmax matches DataFrame.max(axis=1, skipna=True): at bar 0, prev_close is NaN so
    # fmax(high - low, NaN) == high - low. Avoids pd.concat(axis=1) + 4 temporary Series
    # on every ATR/ADX call (hot path in short-term scanning).
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    previous_close = np.empty_like(close)
    previous_close[0] = np.nan
    previous_close[1:] = close[:-1]
    values = np.fmax(high - low, np.fmax(np.abs(high - previous_close), np.abs(low - previous_close)))
    return pd.Series(values, index=frame.index, name="true_range")


def atr(frame: pd.DataFrame, length: int = 14, *, _tr: pd.Series | None = None) -> pd.Series:
    return rma(true_range(frame) if _tr is None else _tr, length).rename(f"atr_{length}")


def cci(frame: pd.DataFrame, length: int = 20) -> pd.Series:
    _require_columns(frame, "high", "low", "close")
    typical = (frame["high"] + frame["low"] + frame["close"]) / 3
    average = typical.rolling(length, min_periods=length).mean()
    mean_deviation = typical.rolling(length, min_periods=length).apply(
        lambda values: np.mean(np.abs(values - np.mean(values))), raw=True
    )
    return ((typical - average) / (0.015 * mean_deviation.replace(0, np.nan))).rename(f"cci_{length}")


def williams_r(frame: pd.DataFrame, length: int = 14) -> pd.Series:
    _require_columns(frame, "high", "low", "close")
    highest = frame["high"].rolling(length, min_periods=length).max()
    lowest = frame["low"].rolling(length, min_periods=length).min()
    return (-100 * (highest - frame["close"]) / (highest - lowest).replace(0, np.nan)).rename("williams_r")


def adx(frame: pd.DataFrame, length: int = 14, *, _tr: pd.Series | None = None) -> pd.DataFrame:
    _require_columns(frame, "high", "low", "close")
    up_move = frame["high"].diff()
    down_move = -frame["low"].diff()
    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=frame.index)
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=frame.index)
    true_range_rma = rma(true_range(frame) if _tr is None else _tr, length).replace(0, np.nan)
    plus_di = 100 * rma(plus_dm, length) / true_range_rma
    minus_di = 100 * rma(minus_dm, length) / true_range_rma
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return pd.DataFrame({"adx": rma(dx, length), "plus_di": plus_di, "minus_di": minus_di})


def supertrend(frame: pd.DataFrame, length: int = 10, multiplier: float = 3.0) -> pd.DataFrame:
    _require_columns(frame, "high", "low", "close")
    if multiplier <= 0:
        raise ValueError("multiplier must be positive")
    volatility = atr(frame, length)
    median_price = (frame["high"] + frame["low"]) / 2
    basic_upper = median_price + multiplier * volatility
    basic_lower = median_price - multiplier * volatility
    final_upper = pd.Series(np.nan, index=frame.index, dtype=float)
    final_lower = pd.Series(np.nan, index=frame.index, dtype=float)
    direction = pd.Series(0, index=frame.index, dtype=int)
    line = pd.Series(np.nan, index=frame.index, dtype=float)

    for position in range(len(frame)):
        if position == 0 or pd.isna(volatility.iloc[position]):
            continue
        previous = position - 1
        prev_upper = final_upper.iloc[previous]
        prev_lower = final_lower.iloc[previous]
        close = frame["close"].iloc[position]
        prev_close = frame["close"].iloc[previous]
        final_upper.iloc[position] = (
            basic_upper.iloc[position]
            if pd.isna(prev_upper) or basic_upper.iloc[position] < prev_upper or prev_close > prev_upper
            else prev_upper
        )
        final_lower.iloc[position] = (
            basic_lower.iloc[position]
            if pd.isna(prev_lower) or basic_lower.iloc[position] > prev_lower or prev_close < prev_lower
            else prev_lower
        )
        previous_direction = direction.iloc[previous] or 1
        previous_upper = final_upper.iloc[previous]
        previous_lower = final_lower.iloc[previous]
        if not pd.isna(previous_upper) and close > previous_upper:
            current_direction = 1
        elif not pd.isna(previous_lower) and close < previous_lower:
            current_direction = -1
        else:
            current_direction = previous_direction
        direction.iloc[position] = current_direction
        line.iloc[position] = (
            final_lower.iloc[position] if current_direction == 1 else final_upper.iloc[position]
        )

    return pd.DataFrame(
        {
            "supertrend": line,
            "supertrend_direction": direction,
            "supertrend_upper": final_upper,
            "supertrend_lower": final_lower,
        }
    )


def bollinger_bands(close: pd.Series, length: int = 20, deviations: float = 2.0) -> pd.DataFrame:
    middle = close.rolling(length, min_periods=length).mean()
    standard_deviation = close.rolling(length, min_periods=length).std(ddof=0)
    upper = middle + deviations * standard_deviation
    lower = middle - deviations * standard_deviation
    return pd.DataFrame(
        {
            "bb_middle": middle,
            "bb_upper": upper,
            "bb_lower": lower,
            "bb_width": (upper - lower) / middle.replace(0, np.nan),
            "bb_percent_b": (close - lower) / (upper - lower).replace(0, np.nan),
        }
    )


def keltner_channels(
    frame: pd.DataFrame, length: int = 20, atr_length: int = 10, multiplier: float = 2.0
) -> pd.DataFrame:
    middle = ema(frame["close"], length)
    volatility = atr(frame, atr_length)
    return pd.DataFrame(
        {
            "kc_middle": middle,
            "kc_upper": middle + multiplier * volatility,
            "kc_lower": middle - multiplier * volatility,
        }
    )


def historical_volatility(close: pd.Series, length: int = 20, periods_per_year: int = 365) -> pd.Series:
    log_returns = np.log(close / close.shift(1))
    return (
        log_returns.rolling(length, min_periods=length)
        .std(ddof=1)
        .mul(np.sqrt(periods_per_year))
        .rename("hv")
    )


def volume_sma(volume: pd.Series, length: int = 20) -> pd.Series:
    return sma(volume, length).rename(f"volume_sma_{length}")


def relative_volume(volume: pd.Series, length: int = 20) -> pd.Series:
    average = volume.rolling(length, min_periods=length).mean()
    return (volume / average.replace(0, np.nan)).rename(f"relative_volume_{length}")


def obv(close: pd.Series, volume: pd.Series) -> pd.Series:
    direction = np.sign(close.diff()).fillna(0)
    return (direction * volume).cumsum().rename("obv")


def vwap(frame: pd.DataFrame) -> pd.Series:
    """UTC-session VWAP; a new session starts at 00:00 UTC each day."""
    _require_columns(frame, "high", "low", "close", "volume")
    if not isinstance(frame.index, pd.DatetimeIndex):
        raise ValueError("VWAP requires a DatetimeIndex")
    typical = (frame["high"] + frame["low"] + frame["close"]) / 3
    session = frame.index.floor("D")
    cumulative_pv = (typical * frame["volume"]).groupby(session).cumsum()
    cumulative_volume = frame["volume"].groupby(session).cumsum()
    return (cumulative_pv / cumulative_volume.replace(0, np.nan)).rename("vwap")


def volume_profile(frame: pd.DataFrame, bins: int = 20) -> pd.DataFrame:
    """Approximate volume-at-price using each candle's typical price (explicitly not tick-level)."""
    _require_columns(frame, "high", "low", "close", "volume")
    if bins < 1:
        raise ValueError("bins must be positive")
    typical = (frame["high"] + frame["low"] + frame["close"]) / 3
    if typical.empty:
        return pd.DataFrame(columns=["price_low", "price_high", "volume"])
    categories = pd.cut(typical, bins=bins)
    grouped = frame.groupby(categories, observed=False)["volume"].sum()
    result = grouped.reset_index(name="volume")
    interval_column = result.columns[0]
    result["price_low"] = result[interval_column].apply(
        lambda interval: float(interval.left) if pd.notna(interval) else np.nan
    )
    result["price_high"] = result[interval_column].apply(
        lambda interval: float(interval.right) if pd.notna(interval) else np.nan
    )
    return result[["price_low", "price_high", "volume"]]


def confirmed_pivots(frame: pd.DataFrame, left: int = 3, right: int = 3) -> pd.DataFrame:
    """Emit swing pivots at bar i+right after seeing `right` confirmation bars.

    The pivot originated at bar i, but is only visible from i+right onward. This is the
    critical distinction that prevents pivot lookahead in backtests.
    """
    _require_columns(frame, "high", "low")
    if left < 1 or right < 1:
        raise ValueError("left and right must be positive")
    highs = frame["high"].to_numpy()
    lows = frame["low"].to_numpy()
    result = pd.DataFrame(
        {
            "swing_high": np.nan,
            "swing_low": np.nan,
            "swing_high_origin": pd.Series(pd.NaT, index=frame.index, dtype="datetime64[ns, UTC]"),
            "swing_low_origin": pd.Series(pd.NaT, index=frame.index, dtype="datetime64[ns, UTC]"),
        },
        index=frame.index,
    )
    for origin in range(left, len(frame) - right):
        confirmation = origin + right
        high_window = highs[origin - left : origin + right + 1]
        low_window = lows[origin - left : origin + right + 1]
        if highs[origin] == np.max(high_window) and np.argmax(high_window) == left:
            result.iloc[confirmation, result.columns.get_loc("swing_high")] = highs[origin]
            result.iloc[confirmation, result.columns.get_loc("swing_high_origin")] = frame.index[origin]
        if lows[origin] == np.min(low_window) and np.argmin(low_window) == left:
            result.iloc[confirmation, result.columns.get_loc("swing_low")] = lows[origin]
            result.iloc[confirmation, result.columns.get_loc("swing_low_origin")] = frame.index[origin]
    return result


def market_structure(frame: pd.DataFrame, left: int = 3, right: int = 3) -> pd.DataFrame:
    pivots = confirmed_pivots(frame, left, right)
    high_events = pivots["swing_high"].dropna()
    low_events = pivots["swing_low"].dropna()
    result = pd.DataFrame(
        {
            "higher_high": False,
            "lower_high": False,
            "higher_low": False,
            "lower_low": False,
            "structure": "UNKNOWN",
        },
        index=frame.index,
    )
    last_highs: list[float] = []
    last_lows: list[float] = []
    for timestamp in frame.index:
        if timestamp in high_events.index:
            value = float(high_events.loc[timestamp])
            if last_highs:
                result.loc[timestamp, "higher_high"] = value > last_highs[-1]
                result.loc[timestamp, "lower_high"] = value < last_highs[-1]
            last_highs.append(value)
        if timestamp in low_events.index:
            value = float(low_events.loc[timestamp])
            if last_lows:
                result.loc[timestamp, "higher_low"] = value > last_lows[-1]
                result.loc[timestamp, "lower_low"] = value < last_lows[-1]
            last_lows.append(value)
        if len(last_highs) >= 2 and len(last_lows) >= 2:
            if last_highs[-1] > last_highs[-2] and last_lows[-1] > last_lows[-2]:
                result.loc[timestamp, "structure"] = "BULLISH"
            elif last_highs[-1] < last_highs[-2] and last_lows[-1] < last_lows[-2]:
                result.loc[timestamp, "structure"] = "BEARISH"
            else:
                result.loc[timestamp, "structure"] = "RANGE"
    return result


def breakout_breakdown(frame: pd.DataFrame, lookback: int = 20) -> pd.DataFrame:
    _require_columns(frame, "high", "low", "close")
    resistance = frame["high"].shift(1).rolling(lookback, min_periods=lookback).max()
    support = frame["low"].shift(1).rolling(lookback, min_periods=lookback).min()
    return pd.DataFrame(
        {
            "breakout": frame["close"] > resistance,
            "breakdown": frame["close"] < support,
            "resistance": resistance,
            "support": support,
        }
    )


def divergences(
    frame: pd.DataFrame,
    oscillator: pd.Series,
    *,
    left: int = 3,
    right: int = 3,
) -> pd.DataFrame:
    """Pivot divergences emitted only when both price and oscillator pivots are confirmed."""
    _require_columns(frame, "high", "low")
    if len(oscillator) != len(frame) or not oscillator.index.equals(frame.index):
        raise ValueError("oscillator must have the same index as frame")
    pivots = confirmed_pivots(frame, left, right)
    result = pd.DataFrame(
        {
            "regular_bullish": False,
            "regular_bearish": False,
            "hidden_bullish": False,
            "hidden_bearish": False,
        },
        index=frame.index,
    )
    low_pivots: list[tuple[float, float]] = []
    high_pivots: list[tuple[float, float]] = []
    for timestamp in frame.index:
        low_origin = pivots.at[timestamp, "swing_low_origin"]
        if pd.notna(low_origin):
            price_value = float(pivots.at[timestamp, "swing_low"])
            oscillator_value = float(oscillator.loc[low_origin])
            if np.isfinite(oscillator_value):
                low_pivots.append((price_value, oscillator_value))
                if len(low_pivots) >= 2:
                    previous, current = low_pivots[-2:]
                    result.loc[timestamp, "regular_bullish"] = (
                        current[0] < previous[0] and current[1] > previous[1]
                    )
                    result.loc[timestamp, "hidden_bullish"] = (
                        current[0] > previous[0] and current[1] < previous[1]
                    )
        high_origin = pivots.at[timestamp, "swing_high_origin"]
        if pd.notna(high_origin):
            price_value = float(pivots.at[timestamp, "swing_high"])
            oscillator_value = float(oscillator.loc[high_origin])
            if np.isfinite(oscillator_value):
                high_pivots.append((price_value, oscillator_value))
                if len(high_pivots) >= 2:
                    previous, current = high_pivots[-2:]
                    result.loc[timestamp, "regular_bearish"] = (
                        current[0] > previous[0] and current[1] < previous[1]
                    )
                    result.loc[timestamp, "hidden_bearish"] = (
                        current[0] < previous[0] and current[1] > previous[1]
                    )
    return result


def candlestick_patterns(frame: pd.DataFrame) -> pd.DataFrame:
    _require_columns(frame, "open", "high", "low", "close")
    body = (frame["close"] - frame["open"]).abs()
    candle_range = (frame["high"] - frame["low"]).replace(0, np.nan)
    upper_shadow = frame["high"] - frame[["open", "close"]].max(axis=1)
    lower_shadow = frame[["open", "close"]].min(axis=1) - frame["low"]
    previous_open = frame["open"].shift(1)
    previous_close = frame["close"].shift(1)
    return pd.DataFrame(
        {
            "doji": body / candle_range <= 0.1,
            "hammer": (lower_shadow >= body * 2) & (upper_shadow <= body),
            "shooting_star": (upper_shadow >= body * 2) & (lower_shadow <= body),
            "bullish_engulfing": (previous_close < previous_open)
            & (frame["close"] > frame["open"])
            & (frame["close"] >= previous_open)
            & (frame["open"] <= previous_close),
            "bearish_engulfing": (previous_close > previous_open)
            & (frame["close"] < frame["open"])
            & (frame["close"] <= previous_open)
            & (frame["open"] >= previous_close),
        }
    )


def add_standard_indicators(frame: pd.DataFrame) -> pd.DataFrame:
    _require_columns(frame, "open", "high", "low", "close", "volume")
    result = frame.copy()
    for length in (9, 20, 50, 100, 200):
        result[f"ema_{length}"] = ema(result["close"], length)
    result["sma_20"] = sma(result["close"], 20)
    result["rsi_14"] = rsi(result["close"], 14)
    result = result.join(macd(result["close"]))
    result = result.join(stochastic_rsi(result["close"]))
    result["roc_12"] = roc(result["close"], 12)
    result["cci_20"] = cci(result, 20)
    result["williams_r_14"] = williams_r(result, 14)
    result = result.join(adx(result, 14))
    result = result.join(supertrend(result, 10, 3.0))
    result["atr_14"] = atr(result, 14)
    result["atr_percent"] = result["atr_14"] / result["close"] * 100
    result = result.join(bollinger_bands(result["close"]))
    result = result.join(keltner_channels(result))
    result["historical_volatility_20"] = historical_volatility(result["close"])
    result["volume_sma_20"] = volume_sma(result["volume"])
    result["relative_volume_20"] = relative_volume(result["volume"])
    result["obv"] = obv(result["close"], result["volume"])
    result["vwap"] = vwap(result)
    result = result.join(breakout_breakdown(result))
    result = result.join(candlestick_patterns(result))
    result = result.join(market_structure(result))
    result = result.join(divergences(result, result["rsi_14"]))
    return result
