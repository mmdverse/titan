from typing import Any, ClassVar

import pandas as pd

from titan.modules.intelligence.indicators import adx, atr, bollinger_bands, ema, rsi, sma
from titan.modules.strategies.base import SignalIntent, Strategy, StrategyMetadata, register_strategy


@register_strategy
class TrendPullback(Strategy):
    metadata: ClassVar[StrategyMetadata] = StrategyMetadata(
        name="trend_pullback",
        version="1.0.0",
        description="EMA-aligned trend pullback with momentum and volatility confirmation.",
        compatible_regimes=(
            "STRONG_BULLISH_TREND",
            "WEAK_BULLISH_TREND",
            "STRONG_BEARISH_TREND",
            "WEAK_BEARISH_TREND",
        ),
        default_parameters={
            "fast": 20,
            "medium": 50,
            "slow": 200,
            "rsi_length": 14,
            "adx_length": 14,
            "adx_minimum": 20,
            "atr_length": 14,
            "stop_atr": 1.5,
            "targets_r": (1.0, 2.0, 3.0),
        },
    )

    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame:
        result = frame.copy()
        p = self.parameters
        result["ema_fast"] = ema(result["close"], int(p["fast"]))
        result["ema_medium"] = ema(result["close"], int(p["medium"]))
        result["ema_slow"] = ema(result["close"], int(p["slow"]))
        result["rsi"] = rsi(result["close"], int(p["rsi_length"]))
        result["atr"] = atr(result, int(p["atr_length"]))
        result = result.join(adx(result, int(p["adx_length"])))
        result["volume_sma"] = sma(result["volume"], 20)
        return result

    def generate(
        self,
        frame: pd.DataFrame,
        index: int,
        direction: str,
        context: dict[str, Any] | None = None,
    ) -> SignalIntent | None:
        if index < 2:
            return None
        row = frame.iloc[index]
        previous = frame.iloc[index - 1]
        required = ("ema_fast", "ema_medium", "ema_slow", "rsi", "atr", "adx")
        if any(pd.isna(row[column]) for column in required) or row["atr"] <= 0:
            return None
        p = self.parameters
        if direction == "LONG":
            aligned = row["ema_fast"] > row["ema_medium"] > row["ema_slow"]
            pullback = previous["low"] <= previous["ema_fast"] * 1.002 and row["close"] > row["ema_fast"]
            momentum = 45 <= row["rsi"] <= 68 and row["close"] > row["open"]
            if not (aligned and pullback and momentum and row["adx"] >= p["adx_minimum"]):
                return None
            strength = min(1.0, 0.45 + row["adx"] / 100 + (row["rsi"] - 45) / 100)
        elif direction == "SHORT":
            aligned = row["ema_fast"] < row["ema_medium"] < row["ema_slow"]
            pullback = previous["high"] >= previous["ema_fast"] * 0.998 and row["close"] < row["ema_fast"]
            momentum = 32 <= row["rsi"] <= 55 and row["close"] < row["open"]
            if not (aligned and pullback and momentum and row["adx"] >= p["adx_minimum"]):
                return None
            strength = min(1.0, 0.45 + row["adx"] / 100 + (55 - row["rsi"]) / 100)
        else:
            return None
        return SignalIntent(
            direction=direction,
            strength=round(float(strength), 4),
            reference_price=float(row["close"]),
            stop_distance=float(row["atr"] * p["stop_atr"]),
            target_r_multiples=tuple(float(value) for value in p["targets_r"]),
            invalidation="Close beyond the ATR stop or loss of EMA alignment.",
            reasons={
                "ema_fast": float(row["ema_fast"]),
                "ema_medium": float(row["ema_medium"]),
                "ema_slow": float(row["ema_slow"]),
                "rsi": float(row["rsi"]),
                "adx": float(row["adx"]),
                "atr": float(row["atr"]),
            },
        )


@register_strategy
class DonchianBreakout(Strategy):
    metadata: ClassVar[StrategyMetadata] = StrategyMetadata(
        name="donchian_breakout",
        version="1.0.0",
        description="Prior-channel breakout/breakdown with relative-volume confirmation.",
        compatible_regimes=("BREAKOUT", "BREAKDOWN", "STRONG_BULLISH_TREND", "STRONG_BEARISH_TREND"),
        default_parameters={
            "channel": 20,
            "volume_length": 20,
            "volume_multiplier": 1.5,
            "atr_length": 14,
            "stop_atr": 2.0,
            "targets_r": (1.5, 2.5, 4.0),
        },
    )

    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame:
        result = frame.copy()
        p = self.parameters
        channel = int(p["channel"])
        result["channel_high"] = result["high"].shift(1).rolling(channel, min_periods=channel).max()
        result["channel_low"] = result["low"].shift(1).rolling(channel, min_periods=channel).min()
        result["volume_average"] = sma(result["volume"], int(p["volume_length"]))
        result["atr"] = atr(result, int(p["atr_length"]))
        return result

    def generate(
        self,
        frame: pd.DataFrame,
        index: int,
        direction: str,
        context: dict[str, Any] | None = None,
    ) -> SignalIntent | None:
        row = frame.iloc[index]
        if any(pd.isna(row[column]) for column in ("channel_high", "channel_low", "volume_average", "atr")):
            return None
        if row["atr"] <= 0 or row["volume_average"] <= 0:
            return None
        p = self.parameters
        volume_confirmed = row["volume"] >= row["volume_average"] * p["volume_multiplier"]
        if direction == "LONG" and row["close"] > row["channel_high"] and volume_confirmed:
            strength = min(1.0, 0.5 + (row["volume"] / row["volume_average"] - 1) / 4)
        elif direction == "SHORT" and row["close"] < row["channel_low"] and volume_confirmed:
            strength = min(1.0, 0.5 + (row["volume"] / row["volume_average"] - 1) / 4)
        else:
            return None
        return SignalIntent(
            direction=direction,
            strength=round(float(strength), 4),
            reference_price=float(row["close"]),
            stop_distance=float(row["atr"] * p["stop_atr"]),
            target_r_multiples=tuple(float(value) for value in p["targets_r"]),
            invalidation="Failed breakout/breakdown or ATR stop.",
            reasons={
                "channel_high": float(row["channel_high"]),
                "channel_low": float(row["channel_low"]),
                "relative_volume": float(row["volume"] / row["volume_average"]),
                "atr": float(row["atr"]),
            },
        )


@register_strategy
class RsiMeanReversion(Strategy):
    metadata: ClassVar[StrategyMetadata] = StrategyMetadata(
        name="rsi_mean_reversion",
        version="1.0.0",
        description="Range-only RSI/Bollinger rejection setup; disabled in strong trends.",
        compatible_regimes=("SIDEWAYS", "LOW_VOLATILITY", "REVERSAL_CANDIDATE"),
        default_parameters={
            "rsi_length": 14,
            "rsi_low": 25,
            "rsi_high": 75,
            "bollinger_length": 20,
            "bollinger_deviations": 2.0,
            "adx_maximum": 22,
            "atr_length": 14,
            "stop_atr": 1.2,
            "targets_r": (1.0, 1.8, 2.5),
        },
    )

    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame:
        result = frame.copy()
        p = self.parameters
        result["rsi"] = rsi(result["close"], int(p["rsi_length"]))
        result = result.join(
            bollinger_bands(result["close"], int(p["bollinger_length"]), float(p["bollinger_deviations"]))
        )
        result["atr"] = atr(result, int(p["atr_length"]))
        result = result.join(adx(result, 14))
        return result

    def generate(
        self,
        frame: pd.DataFrame,
        index: int,
        direction: str,
        context: dict[str, Any] | None = None,
    ) -> SignalIntent | None:
        if index < 1:
            return None
        row = frame.iloc[index]
        previous = frame.iloc[index - 1]
        if any(pd.isna(row[column]) for column in ("rsi", "bb_lower", "bb_upper", "adx", "atr")):
            return None
        if row["atr"] <= 0 or row["adx"] > self.parameters["adx_maximum"]:
            return None
        if direction == "LONG":
            valid = previous["close"] < previous["bb_lower"] and row["close"] > row["bb_lower"]
            valid = valid and row["rsi"] <= self.parameters["rsi_low"] and row["close"] > row["open"]
            strength = min(1.0, 0.5 + (self.parameters["rsi_low"] - row["rsi"]) / 30)
        elif direction == "SHORT":
            valid = previous["close"] > previous["bb_upper"] and row["close"] < row["bb_upper"]
            valid = valid and row["rsi"] >= self.parameters["rsi_high"] and row["close"] < row["open"]
            strength = min(1.0, 0.5 + (row["rsi"] - self.parameters["rsi_high"]) / 30)
        else:
            return None
        if not valid:
            return None
        return SignalIntent(
            direction=direction,
            strength=round(float(strength), 4),
            reference_price=float(row["close"]),
            stop_distance=float(row["atr"] * self.parameters["stop_atr"]),
            target_r_multiples=tuple(float(value) for value in self.parameters["targets_r"]),
            invalidation="Range expansion or ATR stop beyond the rejected extreme.",
            reasons={"rsi": float(row["rsi"]), "adx": float(row["adx"]), "atr": float(row["atr"])},
        )


__all__ = ["DonchianBreakout", "RsiMeanReversion", "TrendPullback"]
