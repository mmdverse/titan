from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import Contract, MarketRegime
from titan.modules.intelligence.indicators import adx, atr, ema, rsi, true_range
from titan.modules.intelligence.regime import REGIMES, RegimeResult, detect_regime
from titan.modules.market_data.collector import candles_to_frame, recent_candles
from titan.modules.market_data.validation import validate_candles


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if np.isfinite(result) else None


def timeframe_bias(frame: pd.DataFrame) -> dict[str, Any]:
    """Return a compact closed-candle trend snapshot for one timeframe."""
    if len(frame) < 50:
        return {"available": False, "reason": "INSUFFICIENT_BARS", "bars": len(frame)}
    close = frame["close"]
    ema20 = ema(close, 20)
    ema50 = ema(close, 50)
    ema200 = ema(close, 200)
    rsi14 = rsi(close, 14)
    tr = true_range(frame)
    atr14 = atr(frame, 14, _tr=tr)
    adx14 = adx(frame, 14, _tr=tr)
    current_close = float(close.iloc[-1])
    current_ema20 = float(ema20.iloc[-1])
    current_ema50 = float(ema50.iloc[-1])
    current_ema200 = float(ema200.iloc[-1]) if np.isfinite(ema200.iloc[-1]) else None
    score = 0.0
    score += 0.25 if current_close > current_ema20 else -0.25
    score += 0.25 if current_ema20 > current_ema50 else -0.25
    if current_ema200 is not None:
        score += 0.2 if current_ema50 > current_ema200 else -0.2
    current_rsi = _number(rsi14.iloc[-1])
    if current_rsi is not None:
        score += max(-0.15, min(0.15, (current_rsi - 50) / 100))
    current_adx = _number(adx14["adx"].iloc[-1])
    return {
        "available": True,
        "bars": len(frame),
        "observed_at": frame.index[-1].isoformat(),
        "close": current_close,
        "ema_20": current_ema20,
        "ema_50": current_ema50,
        "ema_200": current_ema200,
        "rsi_14": current_rsi,
        "adx_14": current_adx,
        "atr_percent": float(atr14.iloc[-1] / close.iloc[-1] * 100),
        "bias_score": round(max(-1.0, min(1.0, score)), 4),
        "bias": "BULLISH" if score > 0.15 else "BEARISH" if score < -0.15 else "NEUTRAL",
    }


def multi_timeframe_context(
    frames: dict[str, pd.DataFrame], *, bias_cache: dict[int, dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Combine available timeframes without inventing missing higher-timeframe context.

    ``bias_cache`` lets a caller scanning multiple lower timeframes reuse each frame's
    immutable closed-bar ``timeframe_bias`` snapshot instead of recomputing indicators
    on overlapping higher-timeframe subsets (36 -> 8 evaluations per contract).
    """
    weights = {"1d": 0.35, "4h": 0.30, "1h": 0.20, "15m": 0.10, "5m": 0.05}
    if bias_cache is None:
        snapshots = {timeframe: timeframe_bias(frame) for timeframe, frame in frames.items()}
    else:
        snapshots = {}
        for timeframe, frame in frames.items():
            key = id(frame)
            snapshot = bias_cache.get(key)
            if snapshot is None:
                snapshot = timeframe_bias(frame)
                bias_cache[key] = snapshot
            snapshots[timeframe] = snapshot
    weighted_sum = 0.0
    available_weight = 0.0
    for timeframe, weight in weights.items():
        snapshot = snapshots.get(timeframe)
        if snapshot and snapshot.get("available"):
            weighted_sum += float(snapshot["bias_score"]) * weight
            available_weight += weight
    combined = weighted_sum / available_weight if available_weight else 0.0
    return {
        "available": available_weight > 0,
        "available_weight": round(available_weight, 4),
        "bias_score": round(combined, 4),
        "bias": "BULLISH" if combined > 0.15 else "BEARISH" if combined < -0.15 else "NEUTRAL",
        "timeframes": snapshots,
    }


def futures_features(
    *,
    open_interest: Decimal | None,
    previous_open_interest: Decimal | None,
    funding_rate: Decimal | None,
    funding_period: str | None,
    long_short_ratio: Decimal | None,
    bid_depth_notional: Decimal | None,
    ask_depth_notional: Decimal | None,
) -> dict[str, Any]:
    """Describe derivatives features with explicit availability and units.

    A missing exchange value stays unavailable. In particular, TITAN does not substitute a
    zero funding rate or infer long/short positioning from price action.
    """
    oi = _number(open_interest)
    previous_oi = _number(previous_open_interest)
    oi_change = None
    if oi is not None and previous_oi is not None and previous_oi > 0:
        oi_change = (oi - previous_oi) / previous_oi * 100
    bid_depth = _number(bid_depth_notional)
    ask_depth = _number(ask_depth_notional)
    imbalance = None
    if bid_depth is not None and ask_depth is not None and bid_depth + ask_depth > 0:
        imbalance = (bid_depth - ask_depth) / (bid_depth + ask_depth)
    return {
        "open_interest": {
            "available": oi is not None,
            "value": oi,
            "unit": "base_asset_units",
            "change_percent": oi_change,
        },
        "funding": {
            "available": funding_rate is not None,
            "rate": _number(funding_rate),
            "period": funding_period,
        },
        "long_short_ratio": {
            "available": long_short_ratio is not None,
            "value": _number(long_short_ratio),
            "source": "toobit_global_account_ratio",
        },
        "order_book": {
            "available": bid_depth is not None and ask_depth is not None,
            "bid_depth_notional": bid_depth,
            "ask_depth_notional": ask_depth,
            "imbalance": imbalance,
            "unit": "USDT",
        },
    }


async def analyze_contract_intelligence(
    session: AsyncSession,
    contract: Contract,
    *,
    timeframes: tuple[str, ...] = ("15m", "1h", "4h", "1d"),
    now: datetime | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    from titan.modules.market_data.queries import is_hourly_anchor, latest_states_by_key

    now = now or datetime.now(tz=UTC)
    anchor = not persist or is_hourly_anchor(now)
    previous_regimes: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    if persist and not anchor:
        previous_regimes = await latest_states_by_key(
            session,
            model=MarketRegime,
            key_columns=(MarketRegime.contract_id, MarketRegime.timeframe),
            value_columns=(MarketRegime.regime, MarketRegime.features),
            contract_ids=[contract.id],
        )
    frames: dict[str, pd.DataFrame] = {}
    regimes: dict[str, Any] = {}
    quality: dict[str, Any] = {}
    for timeframe in timeframes:
        candles = await recent_candles(session, contract.id, timeframe, limit=1500, closed_only=True)
        validation = validate_candles(candles, timeframe, now=now)
        frame = candles_to_frame(validation.candles)
        if frame.empty:
            regimes[timeframe] = RegimeResult(
                "UNCERTAIN", 0.0, now, {"reason": "NO_CLOSED_CANDLES"}
            ).as_dict()
            quality[timeframe] = validation.as_dict()
            continue
        frames[timeframe] = frame
        quality[timeframe] = {
            key: value for key, value in validation.as_dict().items() if key not in {"issues", "candles"}
        }
        result = detect_regime(frame, data_quality_score=validation.score)
        regimes[timeframe] = result.as_dict()
        if persist and not anchor:
            prior = previous_regimes.get((contract.id, timeframe))
            if (
                prior is not None
                and prior[0] == result.regime
                and (prior[1] or {}).get("data_quality_status") == validation.status
            ):
                continue
        if persist:
            session.add(
                MarketRegime(
                    contract_id=contract.id,
                    timeframe=timeframe,
                    observed_at=result.observed_at,
                    regime=result.regime,
                    confidence=Decimal(str(result.confidence)),
                    features={**result.features, "data_quality_status": validation.status},
                )
            )
    await session.flush()
    return {
        "symbol": contract.symbol,
        "observed_at": now,
        "regimes": regimes,
        "quality": quality,
        "multi_timeframe": multi_timeframe_context(frames),
    }


async def analyze_core_intelligence(
    session: AsyncSession,
    *,
    timeframes: tuple[str, ...] = ("15m", "1h", "4h", "1d"),
    now: datetime | None = None,
) -> dict[str, Any]:
    contracts = (
        await session.scalars(select(Contract).where(Contract.tier == "CORE", Contract.is_active.is_(True)))
    ).all()
    reports = [
        await analyze_contract_intelligence(session, contract, timeframes=timeframes, now=now)
        for contract in contracts
    ]
    return {
        "contracts": len(contracts),
        "timeframes": list(timeframes),
        "reports": reports,
    }


__all__ = [
    "REGIMES",
    "analyze_contract_intelligence",
    "analyze_core_intelligence",
    "futures_features",
    "multi_timeframe_context",
    "timeframe_bias",
]
