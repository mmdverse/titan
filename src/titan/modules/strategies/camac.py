"""Independent adapter for the publicly visible Camac Pine source.

The translation preserves the source's three independent signal families (two SuperTrend
variants and Chandelier). It is a research adapter, not a claim about the author's private
future versions. Signals are evaluated on closed bars only.
"""

from typing import Any, ClassVar

import numpy as np
import pandas as pd

from titan.modules.intelligence.indicators import atr, rma, sma, true_range
from titan.modules.strategies.base import SignalIntent, Strategy, StrategyMetadata, register_strategy

SOURCE_URL = "https://www.tradingview.com/script/SqGF2R95-Camac/"


def _source(frame: pd.DataFrame, name: str) -> pd.Series:
    if name == "open":
        return frame["open"]
    if name == "high":
        return frame["high"]
    if name == "low":
        return frame["low"]
    if name == "close":
        return frame["close"]
    if name == "hl2":
        return (frame["high"] + frame["low"]) / 2
    if name == "hlc3":
        return (frame["high"] + frame["low"] + frame["close"]) / 3
    if name == "ohlc4":
        return (frame["open"] + frame["high"] + frame["low"] + frame["close"]) / 4
    raise ValueError(f"unsupported Camac source: {name}")


def _supertrend_variant(
    frame: pd.DataFrame,
    *,
    atr_period: int,
    source_up: str,
    source_down: str,
    multiplier: float,
    use_rma: bool,
) -> pd.DataFrame:
    tr = true_range(frame)
    volatility = rma(tr, atr_period) if use_rma else sma(tr, atr_period)
    up = _source(frame, source_up) - multiplier * volatility
    down = _source(frame, source_down) + multiplier * volatility
    up_values = up.to_numpy(dtype=float)
    down_values = down.to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    final_up = np.full(len(frame), np.nan)
    final_down = np.full(len(frame), np.nan)
    trend = np.ones(len(frame), dtype=int)
    for index in range(len(frame)):
        if index == 0 or not np.isfinite(volatility.iloc[index]):
            continue
        previous_up = final_up[index - 1]
        previous_down = final_down[index - 1]
        if not np.isfinite(previous_up):
            previous_up = up_values[index]
        if not np.isfinite(previous_down):
            previous_down = down_values[index]
        final_up[index] = (
            max(up_values[index], previous_up) if close[index - 1] > previous_up else up_values[index]
        )
        final_down[index] = (
            min(down_values[index], previous_down) if close[index - 1] < previous_down else down_values[index]
        )
        previous_trend = trend[index - 1]
        if previous_trend == -1 and close[index] > previous_down:
            trend[index] = 1
        elif previous_trend == 1 and close[index] < final_up[index]:
            trend[index] = -1
        else:
            trend[index] = previous_trend
    return pd.DataFrame(
        {"up": final_up, "down": final_down, "trend": trend},
        index=frame.index,
    )


def camac_signals(frame: pd.DataFrame) -> pd.DataFrame:
    st2 = _supertrend_variant(
        frame,
        atr_period=2,
        source_up="hlc3",
        source_down="hl2",
        multiplier=1.0,
        use_rma=True,
    )
    st3 = _supertrend_variant(
        frame,
        atr_period=3,
        source_up="hlc3",
        source_down="hlc3",
        multiplier=1.0,
        use_rma=True,
    )
    chandelier_atr = true_range(frame)  # length=1: RMA(TR, 1) == TR
    highest = frame["high"].rolling(1, min_periods=1).max()
    lowest = frame["low"].rolling(1, min_periods=1).min()
    long_stop = highest - 1.8 * chandelier_atr
    short_stop = lowest + 1.8 * chandelier_atr
    long_values = long_stop.to_numpy(dtype=float)
    short_values = short_stop.to_numpy(dtype=float)
    close = frame["close"].to_numpy(dtype=float)
    final_long = np.full(len(frame), np.nan)
    final_short = np.full(len(frame), np.nan)
    direction = np.ones(len(frame), dtype=int)
    for index in range(len(frame)):
        if index == 0:
            final_long[index] = long_values[index]
            final_short[index] = short_values[index]
            continue
        previous_long = final_long[index - 1]
        previous_short = final_short[index - 1]
        final_long[index] = (
            max(long_values[index], previous_long) if close[index - 1] > previous_long else long_values[index]
        )
        final_short[index] = (
            min(short_values[index], previous_short)
            if close[index - 1] < previous_short
            else short_values[index]
        )
        if close[index] > previous_short:
            direction[index] = 1
        elif close[index] < previous_long:
            direction[index] = -1
        else:
            direction[index] = direction[index - 1]
    st2_buy = (st2["trend"] == 1) & (st2["trend"].shift(1) == -1)
    st2_sell = (st2["trend"] == -1) & (st2["trend"].shift(1) == 1)
    st3_buy = (st3["trend"] == 1) & (st3["trend"].shift(1) == -1)
    st3_sell = (st3["trend"] == -1) & (st3["trend"].shift(1) == 1)
    direction_series = pd.Series(direction, index=frame.index)
    chandelier_buy = (direction_series == 1) & (direction_series.shift(1) == -1)
    chandelier_sell = (direction_series == -1) & (direction_series.shift(1) == 1)
    return pd.DataFrame(
        {
            "st2_trend": st2["trend"],
            "st3_trend": st3["trend"],
            "chandelier_direction": direction,
            "st2_buy": st2_buy,
            "st2_sell": st2_sell,
            "st3_buy": st3_buy,
            "st3_sell": st3_sell,
            "chandelier_buy": chandelier_buy,
            "chandelier_sell": chandelier_sell,
            "buy": st2_buy | st3_buy | chandelier_buy,
            "sell": st2_sell | st3_sell | chandelier_sell,
        },
        index=frame.index,
    )


@register_strategy
class CamacResearchAdapter(Strategy):
    metadata: ClassVar[StrategyMetadata] = StrategyMetadata(
        name="camac_public_adapter",
        version="1.0.0-public-source",
        description="Closed-bar adapter of the public Camac SuperTrend/Chandelier source; research-only.",
        compatible_regimes=(
            "STRONG_BULLISH_TREND",
            "WEAK_BULLISH_TREND",
            "STRONG_BEARISH_TREND",
            "WEAK_BEARISH_TREND",
            "REVERSAL_CANDIDATE",
        ),
        default_parameters={"atr_length": 14, "stop_atr": 2.0, "targets_r": (1.0, 2.0, 3.0)},
        source_reference=SOURCE_URL,
        research_only=True,
    )

    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame:
        result = frame.copy()
        signals = camac_signals(frame)
        for column in signals.columns:
            result[f"camac_{column}"] = signals[column]
        result["atr"] = atr(result, int(self.parameters["atr_length"]))
        return result

    def generate(
        self,
        frame: pd.DataFrame,
        index: int,
        direction: str,
        context: dict[str, Any] | None = None,
    ) -> SignalIntent | None:
        row = frame.iloc[index]
        if pd.isna(row["atr"]) or row["atr"] <= 0:
            return None
        if direction == "LONG" and bool(row["camac_buy"]):
            components = [name for name in ("st2", "st3", "chandelier") if bool(row[f"camac_{name}_buy"])]
        elif direction == "SHORT" and bool(row["camac_sell"]):
            components = [name for name in ("st2", "st3", "chandelier") if bool(row[f"camac_{name}_sell"])]
        else:
            return None
        return SignalIntent(
            direction=direction,
            strength=min(1.0, 0.5 + 0.15 * len(components)),
            reference_price=float(row["close"]),
            stop_distance=float(row["atr"] * self.parameters["stop_atr"]),
            target_r_multiples=tuple(float(value) for value in self.parameters["targets_r"]),
            invalidation="Opposing Camac signal or ATR stop.",
            reasons={"components": components, "source": SOURCE_URL, "closed_bar": True},
        )


__all__ = ["CamacResearchAdapter", "SOURCE_URL", "camac_signals"]
