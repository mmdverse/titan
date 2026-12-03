"""Causal strategy-family research implementations.

Each family is independently evaluated for LONG and SHORT and must pass the same event-driven
chronological validation as the original strategies.  OHLCV proxies (order flow and futures
liquidations) are explicitly labelled and cannot be promoted without independent data.
"""

from __future__ import annotations

from typing import Any, ClassVar

import numpy as np
import pandas as pd

from titan.modules.intelligence.indicators import (
    adx,
    atr,
    bollinger_bands,
    confirmed_pivots,
    divergences,
    ema,
    macd,
    obv,
    relative_volume,
    rsi,
    sma,
)
from titan.modules.strategies.base import SignalIntent, Strategy, StrategyMetadata, register_strategy


def _common(frame: pd.DataFrame) -> pd.DataFrame:
    result = frame.copy()
    for length in (9, 20, 50, 200):
        result[f"ema_{length}"] = ema(result["close"], length)
    result["rsi"] = rsi(result["close"], 14)
    result["atr"] = atr(result, 14)
    result = result.join(adx(result, 14))
    result = result.join(macd(result["close"]))
    result = result.join(bollinger_bands(result["close"], 20, 2.0))
    result["volume_sma"] = sma(result["volume"], 20)
    result["relative_volume"] = relative_volume(result["volume"], 20)
    result["obv"] = obv(result["close"], result["volume"])
    typical = (result["high"] + result["low"] + result["close"]) / 3
    result["rolling_vwap"] = (typical * result["volume"]).rolling(20, min_periods=20).sum() / result[
        "volume"
    ].rolling(20, min_periods=20).sum().replace(0, np.nan)
    result["prior_high_20"] = result["high"].shift(1).rolling(20, min_periods=20).max()
    result["prior_low_20"] = result["low"].shift(1).rolling(20, min_periods=20).min()
    result["prior_high_12"] = result["high"].shift(1).rolling(12, min_periods=12).max()
    result["prior_low_12"] = result["low"].shift(1).rolling(12, min_periods=12).min()
    candle_range = (result["high"] - result["low"]).replace(0, np.nan)
    result["close_location"] = (result["close"] - result["low"]) / candle_range
    result["body"] = (result["close"] - result["open"]).abs()
    result["lower_wick"] = result[["open", "close"]].min(axis=1) - result["low"]
    result["upper_wick"] = result["high"] - result[["open", "close"]].max(axis=1)
    result["bandwidth"] = (result["bb_upper"] - result["bb_lower"]) / result["bb_middle"].replace(0, np.nan)
    result["bandwidth_min"] = result["bandwidth"].rolling(50, min_periods=50).min()
    result["breakout_up"] = result["close"] > result["prior_high_20"]
    result["breakout_down"] = result["close"] < result["prior_low_20"]
    result["recent_breakout_up"] = result["breakout_up"].shift(1).rolling(5, min_periods=1).max()
    result["recent_breakout_down"] = result["breakout_down"].shift(1).rolling(5, min_periods=1).max()
    return result


class FamilyStrategy(Strategy):
    family: ClassVar[str] = ""

    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame:
        result = _common(frame)
        if self.family == "market_structure":
            pivots = confirmed_pivots(result, 3, 3)
            result["confirmed_swing_high"] = pivots["swing_high"].ffill()
            result["confirmed_swing_low"] = pivots["swing_low"].ffill()
            highs = pivots["swing_high"]
            lows = pivots["swing_low"]
            result["higher_low"] = lows.notna() & (lows > lows.ffill().shift(1))
            result["lower_high"] = highs.notna() & (highs < highs.ffill().shift(1))
        elif self.family == "divergence":
            divergence = divergences(result, result["rsi"], left=3, right=3)
            for column in divergence.columns:
                result[column] = divergence[column]
        elif self.family == "order_flow_proxy":
            signed_volume = result["volume"] * (result["close_location"] * 2 - 1)
            result["delta_proxy"] = signed_volume.rolling(5, min_periods=5).sum()
            result["volume_5"] = result["volume"].rolling(5, min_periods=5).sum()
            result["imbalance_proxy"] = result["delta_proxy"] / result["volume_5"].replace(0, np.nan)
        elif self.family in {"taker_flow_momentum", "sweep_reclaim_taker_flow"}:
            taker_buy = result.get("taker_buy_base_volume")
            if taker_buy is None:
                result["taker_delta"] = np.nan
            else:
                result["taker_delta"] = 2 * taker_buy - result["volume"]
            result["taker_imbalance_5"] = result["taker_delta"].rolling(5, min_periods=5).sum() / result[
                "volume"
            ].rolling(5, min_periods=5).sum().replace(0, np.nan)
        return result

    def generate(
        self,
        frame: pd.DataFrame,
        index: int,
        direction: str,
        context: dict[str, Any] | None = None,
    ) -> SignalIntent | None:
        if index < 210 or direction not in {"LONG", "SHORT"}:
            return None
        row = frame.iloc[index]
        previous = frame.iloc[index - 1]
        required = ("atr", "rsi", "ema_20", "ema_50", "ema_200", "relative_volume", "rolling_vwap")
        if any(pd.isna(row[column]) for column in required) or row["atr"] <= 0:
            return None
        long = direction == "LONG"
        family = self.family
        valid = False
        strength = 0.5
        reasons: dict[str, Any] = {"family": family}
        if family == "trend_following":
            valid = (
                row["ema_20"] > row["ema_50"] > row["ema_200"]
                and row["close"] > row["prior_high_12"]
                and row["adx"] >= 20
                if long
                else row["ema_20"] < row["ema_50"] < row["ema_200"]
                and row["close"] < row["prior_low_12"]
                and row["adx"] >= 20
            )
            strength = 0.5 + min(float(row["adx"]), 50) / 100
            reasons.update(adx=float(row["adx"]), ema_20=float(row["ema_20"]))
        elif family == "momentum":
            valid = (
                row["macd_histogram"] > 0 and previous["macd_histogram"] <= 0 and 50 < row["rsi"] < 72
                if long
                else row["macd_histogram"] < 0 and previous["macd_histogram"] >= 0 and 28 < row["rsi"] < 50
            )
            strength = 0.55 + min(abs(float(row["macd_histogram"])) / float(row["close"]) * 100, 0.3)
            reasons.update(macd_histogram=float(row["macd_histogram"]), rsi=float(row["rsi"]))
        elif family == "mean_reversion_zscore":
            mean = float(row["bb_middle"])
            deviation = float(row["close"] - mean)
            zscore = deviation / max(float(row["bb_upper"] - mean), 1e-12) * 2
            valid = (
                zscore < -1.8 and row["close"] > row["open"] and row["adx"] < 25
                if long
                else zscore > 1.8 and row["close"] < row["open"] and row["adx"] < 25
            )
            strength = 0.5 + min(abs(zscore) / 6, 0.35)
            reasons.update(zscore=zscore, adx=float(row["adx"]))
        elif family == "range_breakout":
            valid = (
                row["close"] > row["prior_high_12"] and row["relative_volume"] >= 1.3
                if long
                else row["close"] < row["prior_low_12"] and row["relative_volume"] >= 1.3
            )
            strength = 0.5 + min(float(row["relative_volume"]) / 8, 0.35)
            reasons.update(relative_volume=float(row["relative_volume"]))
        elif family == "breakout_pullback":
            valid = (
                bool(row["recent_breakout_up"])
                and row["low"] <= row["prior_high_20"] * 1.002
                and row["close"] > row["prior_high_20"]
                and row["close"] > row["open"]
                if long
                else bool(row["recent_breakout_down"])
                and row["high"] >= row["prior_low_20"] * 0.998
                and row["close"] < row["prior_low_20"]
                and row["close"] < row["open"]
            )
            strength = 0.62
            reasons.update(retest_level=float(row["prior_high_20"] if long else row["prior_low_20"]))
        elif family == "price_action":
            bullish = row["lower_wick"] >= row["body"] * 2 and row["close_location"] >= 0.65
            bearish = row["upper_wick"] >= row["body"] * 2 and row["close_location"] <= 0.35
            valid = (
                (
                    bullish
                    or (
                        row["close"] > row["open"]
                        and previous["close"] < previous["open"]
                        and row["close"] >= previous["open"]
                    )
                )
                and row["low"] <= row["prior_low_20"] * 1.01
                if long
                else (
                    bearish
                    or (
                        row["close"] < row["open"]
                        and previous["close"] > previous["open"]
                        and row["close"] <= previous["open"]
                    )
                )
                and row["high"] >= row["prior_high_20"] * 0.99
            )
            strength = 0.58
            reasons.update(close_location=float(row["close_location"]))
        elif family == "market_structure":
            valid = (
                bool(row["higher_low"])
                and row["close"] > row["ema_20"]
                and row["close"] > row["confirmed_swing_high"]
                if long
                else bool(row["lower_high"])
                and row["close"] < row["ema_20"]
                and row["close"] < row["confirmed_swing_low"]
            )
            strength = 0.64
            reasons.update(
                confirmed_swing_high=float(row["confirmed_swing_high"]),
                confirmed_swing_low=float(row["confirmed_swing_low"]),
            )
        elif family == "divergence":
            valid = (
                bool(row["regular_bullish"] or row["hidden_bullish"])
                if long
                else bool(row["regular_bearish"] or row["hidden_bearish"])
            )
            strength = 0.6
            reasons.update(rsi=float(row["rsi"]))
        elif family == "volume_expansion":
            obv_rising = row["obv"] > frame["obv"].iloc[index - 5]
            valid = (
                row["relative_volume"] >= 1.8 and obv_rising and row["close"] > row["ema_20"]
                if long
                else row["relative_volume"] >= 1.8 and not obv_rising and row["close"] < row["ema_20"]
            )
            strength = 0.5 + min(float(row["relative_volume"]) / 10, 0.35)
            reasons.update(relative_volume=float(row["relative_volume"]), obv=float(row["obv"]))
        elif family == "order_flow_proxy":
            valid = (
                row["imbalance_proxy"] >= 0.25 and row["close"] > row["rolling_vwap"]
                if long
                else row["imbalance_proxy"] <= -0.25 and row["close"] < row["rolling_vwap"]
            )
            strength = 0.5 + min(abs(float(row["imbalance_proxy"])) / 2, 0.3)
            reasons.update(
                imbalance_proxy=float(row["imbalance_proxy"]),
                data_limitation="OHLCV close-location proxy; not trade-level order flow",
            )
        elif family == "taker_flow_momentum":
            imbalance = row["taker_imbalance_5"]
            if pd.isna(imbalance):
                return None
            htf_bias = row.get("htf_bias")
            if pd.isna(htf_bias):
                return None
            valid = (
                imbalance >= 0.15
                and row["close"] > row["ema_20"]
                and row["close"] > row["rolling_vwap"]
                and htf_bias == 1
                if long
                else imbalance <= -0.15
                and row["close"] < row["ema_20"]
                and row["close"] < row["rolling_vwap"]
                and htf_bias == -1
            )
            strength = 0.55 + min(abs(float(imbalance)), 0.35)
            reasons.update(
                taker_imbalance_5=float(imbalance),
                data_source="Toobit OHLCV taker_buy_base_volume",
                limitation="Aggregated bar delta; not depth, queue position, or per-trade footprint.",
            )
        elif family == "sweep_reclaim_taker_flow":
            imbalance = row["taker_imbalance_5"]
            htf_bias = row.get("htf_bias")
            if pd.isna(imbalance) or pd.isna(htf_bias):
                return None
            valid = (
                row["low"] < row["prior_low_20"]
                and row["close"] > row["prior_low_20"]
                and imbalance >= 0.15
                and row["relative_volume"] >= 1.3
                and htf_bias == 1
                if long
                else row["high"] > row["prior_high_20"]
                and row["close"] < row["prior_high_20"]
                and imbalance <= -0.15
                and row["relative_volume"] >= 1.3
                and htf_bias == -1
            )
            strength = 0.62
            reasons.update(
                swept_level=float(row["prior_low_20"] if long else row["prior_high_20"]),
                taker_imbalance_5=float(imbalance),
                relative_volume=float(row["relative_volume"]),
                rule="20-bar prior-extreme sweep/reclaim + closed-bar taker-flow confirmation",
                limitation="OHLCV sweep approximation; no queue, order-block, FVG, or liquidation feed.",
            )
        elif family == "vwap_reclaim":
            valid = (
                previous["close"] <= previous["rolling_vwap"]
                and row["close"] > row["rolling_vwap"]
                and row["rsi"] > 50
                if long
                else previous["close"] >= previous["rolling_vwap"]
                and row["close"] < row["rolling_vwap"]
                and row["rsi"] < 50
            )
            strength = 0.58
            reasons.update(vwap=float(row["rolling_vwap"]))
        elif family == "volatility_compression":
            # Compression must be established before the expansion bar.  Using the current
            # bar's minimum would make a genuine band break fail its own squeeze condition.
            compressed = (
                pd.notna(previous["bandwidth_min"])
                and previous["bandwidth"] <= previous["bandwidth_min"] * 1.05
            )
            valid = (
                compressed and row["close"] > row["bb_upper"] and row["relative_volume"] >= 1.2
                if long
                else compressed and row["close"] < row["bb_lower"] and row["relative_volume"] >= 1.2
            )
            strength = 0.62
            reasons.update(bandwidth=float(row["bandwidth"]))
        elif family == "hybrid_confluence":
            valid = (
                row["ema_20"] > row["ema_50"]
                and row["close"] > row["ema_20"]
                and previous["low"] <= previous["ema_20"]
                and 48 < row["rsi"] < 68
                and row["relative_volume"] >= 1.1
                if long
                else row["ema_20"] < row["ema_50"]
                and row["close"] < row["ema_20"]
                and previous["high"] >= previous["ema_20"]
                and 32 < row["rsi"] < 52
                and row["relative_volume"] >= 1.1
            )
            strength = 0.6 + min(float(row["relative_volume"]) / 15, 0.2)
            reasons.update(rsi=float(row["rsi"]), relative_volume=float(row["relative_volume"]))
        elif family == "futures_liquidation_proxy":
            valid = (
                row["low"] < row["prior_low_20"]
                and row["close"] > row["prior_low_20"]
                and row["lower_wick"] >= row["body"] * 2
                and row["relative_volume"] >= 1.8
                if long
                else row["high"] > row["prior_high_20"]
                and row["close"] < row["prior_high_20"]
                and row["upper_wick"] >= row["body"] * 2
                and row["relative_volume"] >= 1.8
            )
            strength = 0.63
            reasons.update(
                relative_volume=float(row["relative_volume"]),
                data_limitation="Liquidation/stop-sweep proxy from OHLCV; OI and trade flow not inferred",
            )
        else:
            return None
        if not valid:
            return None
        stop_distance = float(row["atr"] * self.parameters["stop_atr"])
        return SignalIntent(
            direction=direction,
            strength=round(min(1.0, strength), 4),
            reference_price=float(row["close"]),
            stop_distance=stop_distance,
            target_r_multiples=tuple(float(item) for item in self.parameters["targets_r"]),
            invalidation=f"{family} setup invalidated by ATR stop or failed confirmation.",
            reasons=reasons,
            valid_for_bars=1,
        )


def _register(name: str, family: str, description: str, *, research_only: bool = False) -> None:
    metadata = StrategyMetadata(
        name=name,
        version="1.0.0",
        description=description,
        compatible_regimes=(
            "STRONG_BULLISH_TREND",
            "WEAK_BULLISH_TREND",
            "STRONG_BEARISH_TREND",
            "WEAK_BEARISH_TREND",
            "SIDEWAYS",
            "BREAKOUT",
            "BREAKDOWN",
            "REVERSAL_CANDIDATE",
            "LOW_VOLATILITY",
            "HIGH_VOLATILITY",
        ),
        default_parameters={"stop_atr": 1.8, "targets_r": (1.0, 2.0, 3.0)},
        research_only=research_only,
    )
    cls = type(
        "".join(part.title() for part in name.split("_")),
        (FamilyStrategy,),
        {"metadata": metadata, "family": family},
    )
    register_strategy(cls)


_register("trend_following", "trend_following", "EMA-aligned 12-bar trend continuation with ADX.")
_register("momentum_macd", "momentum", "MACD zero-cross momentum with RSI guardrails.")
_register("zscore_mean_reversion", "mean_reversion_zscore", "Bollinger z-score range reversion.")
_register("range_breakout_volume", "range_breakout", "12-bar range breakout with relative volume.")
_register("breakout_pullback", "breakout_pullback", "Prior-channel breakout followed by causal retest.")
_register("price_action_reversal", "price_action", "Rejection/engulfing price action at range extremes.")
_register("market_structure_shift", "market_structure", "Confirmed swing-structure break.")
_register("rsi_divergence", "divergence", "Regular/hidden RSI divergence at confirmed pivots.")
_register("volume_expansion", "volume_expansion", "Relative-volume expansion with OBV confirmation.")
_register(
    "order_flow_imbalance_proxy",
    "order_flow_proxy",
    "Research-only OHLCV close-location order-flow proxy; not trade-level order flow.",
    research_only=True,
)
_register(
    "taker_flow_momentum",
    "taker_flow_momentum",
    "Five-bar exchange-reported taker delta with EMA/VWAP direction gates; no book-depth inference.",
)
_register(
    "sweep_reclaim_taker_flow",
    "sweep_reclaim_taker_flow",
    "Prior 20-bar extreme sweep/reclaim confirmed by five-bar taker delta and relative volume.",
)
_register("vwap_reclaim", "vwap_reclaim", "Rolling VWAP loss/reclaim with RSI confirmation.")
_register(
    "volatility_compression",
    "volatility_compression",
    "Bollinger bandwidth compression followed by directional expansion.",
)
_register("hybrid_confluence", "hybrid_confluence", "Trend, pullback, RSI and volume confluence.")
_register(
    "futures_liquidation_proxy",
    "futures_liquidation_proxy",
    "Research-only futures stop-sweep proxy; OI/funding/trade flow are not inferred.",
    research_only=True,
)


__all__ = ["FamilyStrategy"]
