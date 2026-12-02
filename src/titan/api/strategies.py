from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select

from titan.api.deps import get_database
from titan.db.models import (
    BacktestRun,
    Contract,
    MarketRegime,
    PaperAccount,
    PaperTrade,
    PortfolioRiskSnapshot,
    Signal,
    StrategyAssignment,
    StrategyDefinition,
    ValidationResult,
)
from titan.db.session import Database
from titan.modules.strategies.base import strategy_catalog

router = APIRouter(tags=["strategies"])


def _json(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _assignment(row: StrategyAssignment, contract: Contract, strategy: StrategyDefinition) -> dict[str, Any]:
    return {
        "id": row.id,
        "symbol": contract.symbol,
        "strategy": strategy.name,
        "version": strategy.version,
        "direction": row.direction,
        "timeframe": row.timeframe,
        "status": row.status,
        "score": _json(row.score),
        "reason": row.reason,
        "metrics": row.validation_metrics,
        "updated_at": _json(row.updated_at),
    }


@router.get("/strategies")
async def strategies(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        definitions = (await session.scalars(select(StrategyDefinition))).all()
    return {
        "catalog": strategy_catalog(),
        "registered": [
            {
                "id": item.id,
                "name": item.name,
                "version": item.version,
                "status": item.status,
                "parameters": item.parameters,
                "compatible_regimes": item.compatible_regimes,
                "source_reference": item.source_reference,
            }
            for item in definitions
        ],
    }


@router.get("/strategies/assignments")
async def assignments(
    symbol: str | None = None,
    status: str | None = None,
    timeframe: str | None = None,
    limit: int = Query(200, ge=1, le=1000),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    conditions = []
    if status:
        conditions.append(StrategyAssignment.status == status)
    if timeframe:
        conditions.append(StrategyAssignment.timeframe == timeframe)
    async with database.session() as session:
        rows = (
            await session.execute(
                select(StrategyAssignment, Contract, StrategyDefinition)
                .join(Contract, Contract.id == StrategyAssignment.contract_id)
                .join(StrategyDefinition, StrategyDefinition.id == StrategyAssignment.strategy_id)
                .where(*conditions)
                .order_by(StrategyAssignment.score.desc().nullslast())
                .limit(limit)
            )
        ).all()
    values = [
        _assignment(assignment, contract, strategy)
        for assignment, contract, strategy in rows
        if symbol is None or contract.symbol == symbol.upper()
    ]
    return {"count": len(values), "assignments": values}


@router.get("/signals")
async def signals(
    status: str | None = None,
    symbol: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    conditions = []
    if status:
        conditions.append(Signal.status == status)
    async with database.session() as session:
        rows = (
            await session.execute(
                select(Signal, Contract, StrategyDefinition)
                .join(Contract, Contract.id == Signal.contract_id)
                .join(StrategyDefinition, StrategyDefinition.id == Signal.strategy_id)
                .where(*conditions)
                .order_by(Signal.created_at.desc())
                .limit(limit)
            )
        ).all()
    values = []
    for signal, contract, strategy in rows:
        if symbol is not None and contract.symbol != symbol.upper():
            continue
        values.append(
            {
                "id": signal.id,
                "symbol": contract.symbol,
                "strategy": strategy.name,
                "direction": signal.direction,
                "timeframe": signal.timeframe,
                "status": signal.status,
                "entry_low": _json(signal.entry_low),
                "entry_high": _json(signal.entry_high),
                "stop_loss": _json(signal.stop_loss),
                "tp1": _json(signal.tp1),
                "tp2": _json(signal.tp2),
                "tp3": _json(signal.tp3),
                "risk_reward": _json(signal.risk_reward),
                "signal_score": _json(signal.signal_score),
                "asset_score": _json(signal.asset_score),
                "market_regime": signal.market_regime,
                "confirmations": signal.confirmations,
                "risk_details": signal.risk_details,
                "invalidation_condition": signal.invalidation_condition,
                "data_timestamp": _json(signal.data_timestamp),
                "expires_at": _json(signal.expires_at),
                "created_at": _json(signal.created_at),
                "closed_at": _json(signal.closed_at),
            }
        )
    return {"count": len(values), "signals": values}


@router.get("/backtests")
async def backtests(
    symbol: str | None = None,
    strategy: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    async with database.session() as session:
        rows = (
            await session.execute(
                select(BacktestRun, Contract, StrategyDefinition)
                .join(Contract, Contract.id == BacktestRun.contract_id)
                .join(StrategyDefinition, StrategyDefinition.id == BacktestRun.strategy_id)
                .order_by(BacktestRun.started_at.desc())
                .limit(limit)
            )
        ).all()
    values = []
    for run, contract, definition in rows:
        if symbol is not None and contract.symbol != symbol.upper():
            continue
        if strategy is not None and definition.name != strategy:
            continue
        values.append(
            {
                "id": run.id,
                "symbol": contract.symbol,
                "strategy": definition.name,
                "direction": run.direction,
                "timeframe": run.timeframe,
                "status": run.status,
                "data_start": _json(run.data_start),
                "data_end": _json(run.data_end),
                "metrics": run.metrics,
                "parameters": run.parameters,
                "data_fingerprint": run.data_fingerprint,
            }
        )
    return {"count": len(values), "backtests": values}


@router.get("/validation")
async def validation(
    symbol: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    async with database.session() as session:
        rows = (
            await session.execute(
                select(ValidationResult, Contract, StrategyDefinition)
                .join(Contract, Contract.id == ValidationResult.contract_id)
                .join(StrategyDefinition, StrategyDefinition.id == ValidationResult.strategy_id)
                .order_by(ValidationResult.created_at.desc())
                .limit(limit)
            )
        ).all()
    values = [
        {
            "id": result.id,
            "symbol": contract.symbol,
            "strategy": strategy.name,
            "method": result.method,
            "status": result.status,
            "passed": result.passed,
            "metrics": result.metrics,
            "reason": result.reason,
            "created_at": _json(result.created_at),
        }
        for result, contract, strategy in rows
        if symbol is None or contract.symbol == symbol.upper()
    ]
    return {"count": len(values), "validation": values}


@router.get("/paper/account")
async def paper_account(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        account = await session.scalar(select(PaperAccount).where(PaperAccount.name == "default"))
        if account is None:
            raise HTTPException(status_code=404, detail="Paper account has not been initialized")
        open_trades = (
            await session.scalars(
                select(PaperTrade).where(PaperTrade.account_id == account.id, PaperTrade.status == "OPEN")
            )
        ).all()
        closed_count = await session.scalar(
            select(func.count())
            .select_from(PaperTrade)
            .where(PaperTrade.account_id == account.id, PaperTrade.status == "CLOSED")
        )
    return {
        "name": account.name,
        "currency": account.currency,
        "starting_balance": _json(account.starting_balance),
        "balance": _json(account.balance),
        "equity": _json(account.equity),
        "realized_pnl": _json(account.realized_pnl),
        "max_drawdown": _json(account.max_drawdown),
        "open_positions": len(open_trades),
        "closed_trades": closed_count,
    }


@router.get("/paper/trades")
async def paper_trades(
    status: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    conditions = []
    if status:
        conditions.append(PaperTrade.status == status)
    async with database.session() as session:
        rows = (
            await session.execute(
                select(PaperTrade, Contract)
                .join(Contract, Contract.id == PaperTrade.contract_id)
                .where(*conditions)
                .order_by(PaperTrade.entry_time.desc())
                .limit(limit)
            )
        ).all()
    return {
        "count": len(rows),
        "trades": [
            {
                "id": trade.id,
                "symbol": contract.symbol,
                "direction": trade.direction,
                "status": trade.status,
                "entry_time": _json(trade.entry_time),
                "exit_time": _json(trade.exit_time),
                "entry_price": _json(trade.entry_price),
                "exit_price": _json(trade.exit_price),
                "quantity": _json(trade.quantity),
                "leverage": _json(trade.leverage),
                "stop_loss": _json(trade.stop_loss),
                "take_profits": trade.take_profits,
                "fees": _json(trade.fees),
                "funding_cost": _json(trade.funding_cost),
                "net_pnl": _json(trade.net_pnl),
                "details": trade.details,
            }
            for trade, contract in rows
        ],
    }


@router.get("/risk/snapshot")
async def risk_snapshot(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        row = await session.scalar(
            select(PortfolioRiskSnapshot).order_by(PortfolioRiskSnapshot.observed_at.desc()).limit(1)
        )
    if row is None:
        raise HTTPException(status_code=404, detail="No portfolio risk snapshot available")
    return {
        "observed_at": _json(row.observed_at),
        "active_signals": row.active_signals,
        "gross_exposure": _json(row.gross_exposure),
        "net_exposure": _json(row.net_exposure),
        "aggregate_risk": _json(row.aggregate_risk),
        "daily_pnl": _json(row.daily_pnl),
        "weekly_pnl": _json(row.weekly_pnl),
        "max_drawdown": _json(row.max_drawdown),
        "details": row.details,
    }


@router.get("/dashboard")
async def dashboard(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        core_count = await session.scalar(
            select(func.count()).select_from(Contract).where(Contract.tier == "CORE")
        )
        watchlist_count = await session.scalar(
            select(func.count()).select_from(Contract).where(Contract.tier == "WATCHLIST")
        )
        active_signals = await session.scalar(
            select(func.count()).select_from(Signal).where(Signal.status.in_(["NEW", "PENDING", "ACTIVE"]))
        )
        open_trades = await session.scalar(
            select(func.count()).select_from(PaperTrade).where(PaperTrade.status == "OPEN")
        )
        account = await session.scalar(select(PaperAccount).where(PaperAccount.name == "default"))
        latest_regimes = (
            await session.scalars(select(MarketRegime).order_by(MarketRegime.observed_at.desc()).limit(20))
        ).all()
    return {
        "core_assets": core_count,
        "watchlist_assets": watchlist_count,
        "active_signals": active_signals,
        "open_paper_trades": open_trades,
        "paper_equity": _json(account.equity) if account else None,
        "paper_realized_pnl": _json(account.realized_pnl) if account else None,
        "latest_regimes": [
            {
                "contract_id": row.contract_id,
                "timeframe": row.timeframe,
                "regime": row.regime,
                "confidence": _json(row.confidence),
                "observed_at": _json(row.observed_at),
            }
            for row in latest_regimes
        ],
        "generated_at": datetime.now(tz=UTC).isoformat(),
    }


__all__ = ["router"]
