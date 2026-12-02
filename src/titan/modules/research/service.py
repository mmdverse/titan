from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import (
    BacktestRun,
    BacktestTrade,
    Contract,
    StrategyAssignment,
    StrategyDefinition,
    ValidationResult,
)
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient
from titan.modules.market_data.collector import candles_to_frame, recent_candles
from titan.modules.market_data.derivatives import funding_events, sync_funding_history
from titan.modules.market_data.validation import validate_candles
from titan.modules.research.backtest import BacktestConfig, BacktestReport
from titan.modules.research.validation import (
    fixed_walk_forward,
    grid_search_chronological,
    promotion_decision,
    robustness_check,
    selection_score,
)
from titan.modules.strategies.base import get_strategy, list_strategies, strategy_catalog

PARAMETER_GRIDS: dict[str, dict[str, list[Any]]] = {
    "trend_pullback": {"adx_minimum": [15, 20, 25], "stop_atr": [1.5, 2.0]},
    "donchian_breakout": {"volume_multiplier": [1.2, 1.5, 2.0], "stop_atr": [1.5, 2.0]},
    "rsi_mean_reversion": {"rsi_low": [20, 25, 30], "stop_atr": [1.0, 1.5]},
    "camac_public_adapter": {},
}
# Every additional family has at least two independently validated parameter versions.
for _name in (
    "trend_following",
    "momentum_macd",
    "zscore_mean_reversion",
    "range_breakout_volume",
    "breakout_pullback",
    "price_action_reversal",
    "market_structure_shift",
    "rsi_divergence",
    "volume_expansion",
    "order_flow_imbalance_proxy",
    "vwap_reclaim",
    "volatility_compression",
    "hybrid_confluence",
    "futures_liquidation_proxy",
):
    PARAMETER_GRIDS[_name] = {"stop_atr": [1.4, 2.2]}


async def ensure_strategy_definitions(session: AsyncSession) -> dict[str, StrategyDefinition]:
    result: dict[str, StrategyDefinition] = {}
    for metadata in list_strategies():
        definition = await session.scalar(
            select(StrategyDefinition).where(
                StrategyDefinition.name == metadata.name,
                StrategyDefinition.version == metadata.version,
            )
        )
        if definition is None:
            definition = StrategyDefinition(
                name=metadata.name,
                version=metadata.version,
                description=metadata.description,
                status="RESEARCH",
                parameters=metadata.default_parameters,
                compatible_regimes=list(metadata.compatible_regimes),
                source_reference=metadata.source_reference,
            )
            session.add(definition)
            await session.flush()
        else:
            definition.description = metadata.description
            definition.parameters = metadata.default_parameters
            definition.compatible_regimes = list(metadata.compatible_regimes)
            definition.source_reference = metadata.source_reference
        result[metadata.name] = definition
    return result


async def load_research_frame(
    session: AsyncSession,
    contract: Contract,
    timeframe: str,
    *,
    bars: int = 1500,
    now: datetime | None = None,
) -> tuple[Any, Any]:
    candles = await recent_candles(session, contract.id, timeframe, limit=bars, closed_only=True)
    validation = validate_candles(candles, timeframe, now=now)
    return candles_to_frame(validation.candles), validation


async def persist_backtest(
    session: AsyncSession,
    *,
    strategy: StrategyDefinition,
    contract: Contract,
    report: BacktestReport,
    direction: str,
    timeframe: str,
) -> BacktestRun:
    run = BacktestRun(
        strategy_id=strategy.id,
        contract_id=contract.id,
        direction=direction,
        timeframe=timeframe,
        finished_at=datetime.now(tz=UTC),
        data_start=report.data_start,
        data_end=report.data_end,
        parameters={"strategy": report.config, "assumptions": report.assumptions},
        metrics={key: value for key, value in report.as_dict().items() if key != "trades"},
        status=report.status,
        data_fingerprint=report.data_fingerprint,
        error=None,
    )
    session.add(run)
    await session.flush()
    for trade in report.trades:
        session.add(
            BacktestTrade(
                run_id=run.id,
                direction=trade.direction,
                entry_time=trade.entry_time,
                exit_time=trade.exit_time,
                entry_price=Decimal(str(trade.entry_price)),
                exit_price=Decimal(str(trade.exit_price)),
                quantity=Decimal(str(trade.quantity)),
                leverage=Decimal(str(trade.leverage)),
                gross_pnl=Decimal(str(trade.gross_pnl)),
                fees=Decimal(str(trade.fees)),
                slippage_cost=Decimal(str(trade.slippage_cost)),
                funding_cost=Decimal(str(trade.funding_cost)),
                net_pnl=Decimal(str(trade.net_pnl)),
                exit_reason=trade.exit_reason,
                details={**trade.details, "r_multiple": trade.r_multiple, "holding_bars": trade.holding_bars},
            )
        )
    return run


def persist_validation(
    session: AsyncSession,
    *,
    strategy: StrategyDefinition,
    contract: Contract,
    method: str,
    passed: bool,
    metrics: dict[str, Any],
    reason: str,
    status: str | None = None,
) -> ValidationResult:
    result = ValidationResult(
        strategy_id=strategy.id,
        contract_id=contract.id,
        method=method,
        status=status or ("PASSED" if passed else "FAILED"),
        passed=passed,
        metrics=metrics,
        reason=reason,
    )
    session.add(result)
    return result


def _stage_rank(stage: str) -> int:
    return {
        "RESEARCH": 0,
        "TESTING": 1,
        "CANDIDATE": 2,
        "PAPER_TRADING": 3,
        "PRODUCTION": 4,
        "WARNING": 1,
        "SUSPENDED": 0,
        "RETIRED": 0,
    }.get(stage, 0)


async def upsert_assignment(
    session: AsyncSession,
    *,
    contract: Contract,
    strategy: StrategyDefinition,
    direction: str,
    timeframe: str,
    status: str,
    score: float | None,
    metrics: dict[str, Any],
    reason: str,
) -> StrategyAssignment:
    assignment = await session.scalar(
        select(StrategyAssignment).where(
            StrategyAssignment.contract_id == contract.id,
            StrategyAssignment.strategy_id == strategy.id,
            StrategyAssignment.direction == direction,
            StrategyAssignment.timeframe == timeframe,
        )
    )
    if assignment is None:
        assignment = StrategyAssignment(
            contract_id=contract.id,
            strategy_id=strategy.id,
            direction=direction,
            timeframe=timeframe,
            status=status,
            score=Decimal(str(score)) if score is not None else None,
            validation_metrics=metrics,
            reason=reason,
        )
        session.add(assignment)
    else:
        assignment.status = status
        assignment.score = Decimal(str(score)) if score is not None else None
        assignment.validation_metrics = metrics
        assignment.reason = reason
    await session.flush()
    return assignment


async def run_strategy_research(
    database: Database,
    client: ToobitPublicClient,
    *,
    symbols: list[str],
    timeframes: tuple[str, ...] = ("1h", "4h"),
    directions: tuple[str, ...] = ("LONG", "SHORT"),
    strategy_names: list[str] | None = None,
    bars: int = 1500,
    config: BacktestConfig | None = None,
    use_parameter_grid: bool = True,
) -> dict[str, Any]:
    """Run a bounded research batch and persist all trials, OOS evidence, and assignments.

    This function never marks a strategy PRODUCTION. It can only reach PAPER_TRADING after
    independent OOS and robustness checks; production requires later paper evidence and approval.
    """
    config = config or BacktestConfig()
    selected_strategies = [
        metadata
        for metadata in list_strategies()
        if strategy_names is None or metadata.name in strategy_names
    ]
    scope_results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for symbol in symbols:
        async with database.session() as session:
            contract = await session.scalar(select(Contract).where(Contract.symbol == symbol))
            if contract is None:
                errors.append({"symbol": symbol, "error": "NOT_FOUND"})
                continue
            if not contract.is_active or not contract.is_crypto:
                errors.append(
                    {
                        "symbol": symbol,
                        "error": "EXCLUDED_NON_CRYPTO_OR_INACTIVE",
                        "asset_class": contract.asset_class,
                        "reason": contract.exclusion_reason,
                    }
                )
                continue
            await sync_funding_history(session, client, contract)
            definitions = await ensure_strategy_definitions(session)
            for timeframe in timeframes:
                frame, data_quality = await load_research_frame(session, contract, timeframe, bars=bars)
                if len(frame) < 500:
                    errors.append(
                        {
                            "symbol": symbol,
                            "timeframe": timeframe,
                            "error": "INSUFFICIENT_CLOSED_CANDLES",
                            "bars": len(frame),
                        }
                    )
                    continue
                if data_quality.score < 95:
                    errors.append(
                        {
                            "symbol": symbol,
                            "timeframe": timeframe,
                            "error": "DATA_QUALITY_BELOW_RESEARCH_THRESHOLD",
                            "score": data_quality.score,
                            "status": data_quality.status,
                        }
                    )
                    continue
                funding = await funding_events(
                    session,
                    contract.id,
                    start=frame.index[0].to_pydatetime(),
                    end=frame.index[-1].to_pydatetime(),
                )
                for metadata in selected_strategies:
                    definition = definitions[metadata.name]
                    for direction in directions:
                        try:
                            grid = PARAMETER_GRIDS.get(metadata.name, {}) if use_parameter_grid else {}
                            selection = grid_search_chronological(
                                frame,
                                metadata.name,
                                direction=direction,
                                timeframe=timeframe,
                                parameter_grid=grid,
                                config=config,
                                funding_events=funding,
                            )
                            if selection.out_of_sample_report is None:
                                reason = "No parameter set met train/validation sample and quality thresholds"
                                await upsert_assignment(
                                    session,
                                    contract=contract,
                                    strategy=definition,
                                    direction=direction,
                                    timeframe=timeframe,
                                    status="RESEARCH",
                                    score=None,
                                    metrics={
                                        "trials": selection.trials,
                                        "data_quality": data_quality.as_dict(),
                                    },
                                    reason=reason,
                                )
                                scope_results.append(
                                    {
                                        "symbol": symbol,
                                        "timeframe": timeframe,
                                        "direction": direction,
                                        "strategy": metadata.name,
                                        "status": "RESEARCH",
                                        "reason": reason,
                                    }
                                )
                                continue
                            validation_report = selection.validation_report
                            oos_report = selection.out_of_sample_report
                            assert validation_report is not None
                            validation_frame = frame.iloc[int(len(frame) * 0.6) : int(len(frame) * 0.8)]
                            robustness = robustness_check(
                                validation_frame,
                                metadata.name,
                                selection.best_parameters,
                                direction=direction,
                                timeframe=timeframe,
                                config=config,
                                funding_events=funding,
                            )
                            if len(frame) >= 1200:
                                walk_forward = fixed_walk_forward(
                                    frame,
                                    get_strategy(metadata.name, selection.best_parameters),
                                    direction=direction,
                                    timeframe=timeframe,
                                    config=config,
                                    funding_events=funding,
                                    train_bars=600,
                                    validation_bars=300,
                                    test_bars=300,
                                )
                            else:
                                walk_forward = {
                                    "pass": False,
                                    "skipped": True,
                                    "reason": "Insufficient bars for 600/300/300 walk-forward",
                                    "positive_test_windows": 0,
                                    "total_windows": 0,
                                    "windows": [],
                                }
                            stage, reason = promotion_decision(
                                validation=validation_report.metrics,
                                out_of_sample=oos_report.metrics,
                                robustness=robustness,
                            )
                            if metadata.research_only:
                                stage = "RESEARCH"
                                reason = (
                                    "Research-only adapter; independent validation is required "
                                    "before promotion"
                                )
                            await persist_backtest(
                                session,
                                strategy=definition,
                                contract=contract,
                                report=oos_report,
                                direction=direction,
                                timeframe=timeframe,
                            )
                            for method, report, passed in (
                                ("TRAIN", selection.train_report, True),
                                ("VALIDATION", validation_report, True),
                                (
                                    "OUT_OF_SAMPLE",
                                    oos_report,
                                    (oos_report.metrics.get("net_pnl") or 0) > 0,
                                ),
                            ):
                                if report is not None:
                                    persist_validation(
                                        session,
                                        strategy=definition,
                                        contract=contract,
                                        method=method,
                                        passed=passed,
                                        metrics=report.metrics,
                                        reason=f"{method.title()} chronological segment",
                                    )
                            persist_validation(
                                session,
                                strategy=definition,
                                contract=contract,
                                method="WALK_FORWARD",
                                passed=walk_forward["pass"],
                                metrics=walk_forward,
                                reason="Fixed-parameter rolling test windows",
                            )
                            persist_validation(
                                session,
                                strategy=definition,
                                contract=contract,
                                method="ROBUSTNESS",
                                passed=robustness["pass"],
                                metrics=robustness,
                                reason="Parameter perturbation and doubled costs on validation segment",
                            )
                            score = selection_score(validation_report.metrics)
                            if stage in {"PAPER_TRADING", "PRODUCTION"} and not metadata.research_only:
                                definition.status = stage
                            await upsert_assignment(
                                session,
                                contract=contract,
                                strategy=definition,
                                direction=direction,
                                timeframe=timeframe,
                                status=stage,
                                score=score,
                                metrics={
                                    "parameters": selection.best_parameters,
                                    "train": selection.train_report.metrics
                                    if selection.train_report
                                    else None,
                                    "validation": validation_report.metrics,
                                    "out_of_sample": oos_report.metrics,
                                    "walk_forward": {
                                        "pass": walk_forward["pass"],
                                        "positive_test_windows": walk_forward["positive_test_windows"],
                                        "total_windows": walk_forward["total_windows"],
                                    },
                                    "robustness": {
                                        "pass": robustness["pass"],
                                        "positive_variants": robustness["positive_variants"],
                                        "evaluated_variants": robustness["evaluated_variants"],
                                    },
                                    "trials": len(selection.trials),
                                    "data_quality": {
                                        "score": data_quality.score,
                                        "status": data_quality.status,
                                    },
                                    "funding_source": oos_report.funding_source,
                                },
                                reason=reason,
                            )
                            scope_results.append(
                                {
                                    "symbol": symbol,
                                    "timeframe": timeframe,
                                    "direction": direction,
                                    "strategy": metadata.name,
                                    "status": stage,
                                    "score": score,
                                    "parameters": selection.best_parameters,
                                    "validation": validation_report.metrics,
                                    "out_of_sample": oos_report.metrics,
                                    "walk_forward_pass": walk_forward["pass"],
                                    "robustness_pass": robustness["pass"],
                                    "trials": len(selection.trials),
                                    "reason": reason,
                                }
                            )
                        except ValueError as exc:
                            errors.append(
                                {
                                    "symbol": symbol,
                                    "timeframe": timeframe,
                                    "direction": direction,
                                    "strategy": metadata.name,
                                    "error": str(exc),
                                }
                            )
    # Keep exactly one selected strategy per asset/direction/timeframe. Other strategies remain
    # visible as research evidence but cannot produce signals for this scope.
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for result in scope_results:
        grouped.setdefault((result["symbol"], result["direction"], result["timeframe"]), []).append(result)
    selected: list[dict[str, Any]] = []
    for key, values in grouped.items():
        promoted = [value for value in values if _stage_rank(value["status"]) >= _stage_rank("PAPER_TRADING")]
        if not promoted:
            # No strategy has earned selection for this scope. Preserve all research evidence.
            continue
        promoted.sort(key=lambda item: (_stage_rank(item["status"]), item.get("score") or -1e9), reverse=True)
        winner = promoted[0]
        selected.append(winner)
        async with database.session() as session:
            contract = await session.scalar(select(Contract).where(Contract.symbol == key[0]))
            if contract is None:
                continue
            definitions = await ensure_strategy_definitions(session)
            for value in values:
                if value is winner:
                    continue
                existing = await session.scalar(
                    select(StrategyAssignment).where(
                        StrategyAssignment.contract_id == contract.id,
                        StrategyAssignment.strategy_id == definitions[value["strategy"]].id,
                        StrategyAssignment.direction == key[1],
                        StrategyAssignment.timeframe == key[2],
                    )
                )
                previous_metrics = existing.validation_metrics if existing is not None else {}
                await upsert_assignment(
                    session,
                    contract=contract,
                    strategy=definitions[value["strategy"]],
                    direction=key[1],
                    timeframe=key[2],
                    status="RESEARCH",
                    score=value.get("score"),
                    metrics={
                        **previous_metrics,
                        "not_selected": True,
                        "previous_status": value["status"],
                    },
                    reason=f"Not selected for this scope; {winner['strategy']} ranked higher",
                )
    return {
        "catalog": strategy_catalog(),
        "scopes_evaluated": len(scope_results),
        "selected": selected,
        "results": scope_results,
        "errors": errors,
    }


__all__ = [
    "PARAMETER_GRIDS",
    "ensure_strategy_definitions",
    "load_research_frame",
    "persist_backtest",
    "persist_validation",
    "run_strategy_research",
    "upsert_assignment",
]
