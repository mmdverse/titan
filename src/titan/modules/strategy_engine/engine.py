from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import Contract, MarketTicker, Signal, StrategyAssignment, StrategyDefinition
from titan.exchange.toobit.client import INTERVAL_MS
from titan.modules.intelligence.regime import detect_regime
from titan.modules.market_data.collector import candles_to_frame, recent_candles
from titan.modules.market_data.validation import validate_candles
from titan.modules.notifications.telegram import notify_signal
from titan.modules.strategies.base import get_strategy


async def _latest_ticker(session: AsyncSession, contract_id: int) -> MarketTicker | None:
    return await session.scalar(
        select(MarketTicker)
        .where(MarketTicker.contract_id == contract_id)
        .order_by(MarketTicker.observed_at.desc())
        .limit(1)
    )


def _signal_signature(
    contract_id: int,
    strategy_id: int,
    timeframe: str,
    direction: str,
    bar_time: datetime,
) -> str:
    return f"{contract_id}:{strategy_id}:{timeframe}:{direction}:{bar_time.isoformat()}"


async def scan_assignment(
    session: AsyncSession,
    settings: Settings,
    assignment: StrategyAssignment,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(tz=UTC)
    contract = await session.get(Contract, assignment.contract_id)
    strategy_definition = await session.get(StrategyDefinition, assignment.strategy_id)
    if contract is None or strategy_definition is None:
        return {"status": "ERROR", "error": "ASSIGNMENT_DEPENDENCY_MISSING"}
    if assignment.status not in {"PAPER_TRADING", "PRODUCTION"}:
        return {"status": "SKIPPED", "reason": f"ASSIGNMENT_STAGE_{assignment.status}"}
    if strategy_definition.status == "RESEARCH" or (
        strategy_definition.name == "camac_public_adapter" and assignment.status == "PRODUCTION"
    ):
        return {"status": "SKIPPED", "reason": "STRATEGY_NOT_VALIDATED"}
    if not contract.is_crypto:
        return {
            "status": "SKIPPED",
            "reason": "NON_CRYPTO_CONTRACT_EXCLUDED",
            "asset_class": contract.asset_class,
        }
    if not contract.is_active or contract.trading_status.upper() not in {"ACTIVE", "TRADING", "ONLINE"}:
        return {"status": "SKIPPED", "reason": f"CONTRACT_{contract.trading_status}"}
    candles = await recent_candles(session, contract.id, assignment.timeframe, limit=500, closed_only=True)
    quality = validate_candles(candles, assignment.timeframe, now=now)
    if quality.score < 95:
        return {
            "status": "REJECTED",
            "reason": "DATA_QUALITY_REJECTED",
            "quality": quality.as_dict(),
        }
    frame = candles_to_frame(quality.candles)
    if len(frame) < 220:
        return {"status": "REJECTED", "reason": "INSUFFICIENT_CLOSED_CANDLES"}
    # The decision bar is the penultimate closed bar; never feed the following
    # bar to regime detection or strategy feature preparation.
    signal_frame = frame.iloc[:-1]
    current_regime = detect_regime(signal_frame)
    if current_regime.regime == "UNCERTAIN" and current_regime.confidence == 0:
        return {"status": "REJECTED", "reason": "REGIME_UNAVAILABLE", "features": current_regime.features}
    strategy = get_strategy(strategy_definition.name, strategy_definition.parameters)
    prepared = strategy.prepare(signal_frame)
    signal_intent = strategy.generate(
        prepared,
        len(prepared) - 1,
        assignment.direction,
        {"symbol": contract.symbol, "timeframe": assignment.timeframe, "regime": current_regime.as_dict()},
    )
    if signal_intent is None:
        return {"status": "NO_SIGNAL", "regime": current_regime.regime}
    bar_time = frame.index[-1].to_pydatetime()
    if bar_time.tzinfo is None:
        bar_time = bar_time.replace(tzinfo=UTC)
    bar_close = bar_time + timedelta(milliseconds=INTERVAL_MS[assignment.timeframe])
    expiry = bar_close + timedelta(minutes=5)
    if now > expiry:
        return {"status": "REJECTED", "reason": "SIGNAL_EXPIRED", "bar_time": bar_time.isoformat()}
    signature = _signal_signature(
        contract.id,
        strategy_definition.id,
        assignment.timeframe,
        assignment.direction,
        bar_time,
    )
    existing = await session.scalar(select(Signal).where(Signal.dedupe_key == signature))
    if existing is not None:
        return {"status": "DUPLICATE", "signal_id": existing.id}
    reference_price = float(frame.iloc[-1]["open"])
    if signal_intent.reference_price:
        reference_price = float(signal_intent.reference_price)
    stop_distance = float(signal_intent.stop_distance)
    targets = [
        reference_price + stop_distance * target
        if assignment.direction == "LONG"
        else reference_price - stop_distance * target
        for target in signal_intent.target_r_multiples
    ]
    ticker = await _latest_ticker(session, contract.id)
    signal = Signal(
        contract_id=contract.id,
        strategy_id=strategy_definition.id,
        direction=assignment.direction,
        timeframe=assignment.timeframe,
        status="PENDING",
        entry_low=Decimal(str(reference_price)),
        entry_high=Decimal(str(reference_price)),
        stop_loss=Decimal(
            str(
                reference_price - stop_distance
                if assignment.direction == "LONG"
                else reference_price + stop_distance
            )
        ),
        tp1=Decimal(str(targets[0])),
        tp2=Decimal(str(targets[1])) if len(targets) > 1 else None,
        tp3=Decimal(str(targets[2])) if len(targets) > 2 else None,
        risk_reward=Decimal(str(max(signal_intent.target_r_multiples))),
        signal_score=Decimal(str(signal_intent.strength)),
        asset_score=Decimal(str(contract.asset_score or 0)),
        market_regime=current_regime.regime,
        confirmations={
            **signal_intent.reasons,
            "regime": current_regime.regime,
            "regime_confidence": current_regime.confidence,
            "assignment_stage": assignment.status,
            "futures_features": {
                "funding_available": ticker is not None and ticker.funding_rate is not None,
                "open_interest_available": ticker is not None and ticker.open_interest is not None,
            },
        },
        risk_details={
            "data_quality": {"score": quality.score, "status": quality.status},
            "stop_distance": stop_distance,
            "reference_price": reference_price,
        },
        invalidation_condition=signal_intent.invalidation,
        data_timestamp=bar_close,
        expires_at=expiry,
        dedupe_key=signature,
    )
    session.add(signal)
    await session.flush()
    await notify_signal(session, settings, signal, contract.symbol)
    return {
        "status": "NEW",
        "signal_id": signal.id,
        "symbol": contract.symbol,
        "strategy": strategy_definition.name,
        "direction": assignment.direction,
        "timeframe": assignment.timeframe,
        "strength": signal_intent.strength,
        "bar_time": bar_time.isoformat(),
        "bar_close": bar_close.isoformat(),
        "regime": current_regime.regime,
    }


async def run_strategy_scan(
    database,
    settings: Settings,
    *,
    symbols: list[str] | None = None,
    timeframe: str | None = None,
    stage: str | None = None,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    async with database.session() as session:
        conditions: list[Any] = [StrategyAssignment.status.in_(["PAPER_TRADING", "PRODUCTION"])]
        if stage is not None:
            conditions = [StrategyAssignment.status == stage]
        if timeframe is not None:
            conditions.append(StrategyAssignment.timeframe == timeframe)
        assignments = (
            await session.scalars(
                select(StrategyAssignment).where(*conditions).order_by(StrategyAssignment.score.desc())
            )
        ).all()
        for assignment in assignments:
            contract = await session.get(Contract, assignment.contract_id)
            if contract is None or (symbols and contract.symbol not in symbols):
                continue
            result = await scan_assignment(session, settings, assignment)
            results.append(result)
            await session.commit()
    summary: dict[str, int] = {}
    for result in results:
        summary[result["status"]] = summary.get(result["status"], 0) + 1
    return {"assignments_scanned": len(results), "summary": summary, "results": results}


__all__ = ["run_strategy_scan", "scan_assignment"]
