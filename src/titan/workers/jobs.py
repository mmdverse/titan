import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select

from titan.core.config import Settings
from titan.db.models import (
    Contract,
    Exchange,
    FloorSettings,
    MarketCandle,
    MarketTicker,
    OrderBookSnapshot,
    SystemEvent,
)
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient
from titan.modules.assets.scoring import HardFilterConfig, ScoringWeights, refresh_asset_intelligence
from titan.modules.market_data.collector import sync_candles
from titan.modules.universe.market_snapshot import capture_market_snapshot
from titan.modules.universe.service import sync_universe


async def discover_universe(database: Database, client: ToobitPublicClient) -> dict[str, Any]:
    observed_at = await client.server_time()
    exchange_info = await client.exchange_info()
    async with database.session() as session:
        result = await sync_universe(
            session,
            exchange_info,
            observed_at=observed_at,
            rest_url=client.base_url,
            websocket_url=client.settings.toobit_ws_url,
        )
        return result.model_dump(mode="json")


async def capture_snapshot(
    database: Database, client: ToobitPublicClient, *, include_open_interest: bool = True
) -> dict[str, Any]:
    observed_at = await client.server_time()
    async with database.session() as session:
        return await capture_market_snapshot(
            session, client, observed_at=observed_at, include_open_interest=include_open_interest
        )


async def score_assets(
    database: Database,
    client: ToobitPublicClient,
    *,
    weights: ScoringWeights | None = None,
    filters: HardFilterConfig | None = None,
) -> dict[str, Any]:
    observed_at = await client.server_time()
    async with database.session() as session:
        return await refresh_asset_intelligence(
            session, client, observed_at=observed_at, weights=weights, filters=filters
        )


async def sync_core_candles(
    database: Database,
    client: ToobitPublicClient,
    settings: Settings,
    *,
    timeframes: tuple[str, ...] = ("1m", "5m", "15m", "1h", "4h", "1d"),
    target_bars: int = 1500,
) -> dict[str, Any]:
    async with database.session() as session:
        contracts = (
            await session.scalars(
                select(Contract).where(
                    Contract.tier == "CORE",
                    Contract.is_active.is_(True),
                    Contract.is_crypto.is_(True),
                )
            )
        ).all()
    if not contracts:
        return {"status": "SKIPPED", "reason": "Core universe is empty"}
    semaphore = asyncio.Semaphore(max(1, min(settings.toobit_max_concurrency, 3)))
    observed_at = await client.server_time()

    async def sync_one(contract: Contract, timeframe: str) -> dict[str, Any]:
        async with semaphore:
            async with database.session() as session:
                current = await session.get(Contract, contract.id)
                if current is None:
                    return {"symbol": contract.symbol, "timeframe": timeframe, "status": "SKIPPED"}
                result = await sync_candles(
                    session,
                    client,
                    current,
                    timeframe,
                    target_bars=target_bars,
                    now=observed_at,
                )
                validation = result["validation"]
                return {
                    "symbol": contract.symbol,
                    "timeframe": timeframe,
                    "status": validation.status,
                    "score": validation.score,
                    "inserted": result["inserted"],
                    "updated": result["updated"],
                    "gap_repairs": result["gap_repairs"],
                }

    tasks = [sync_one(contract, timeframe) for contract in contracts for timeframe in timeframes]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    failures = [result for result in results if isinstance(result, Exception)]
    reports = [result for result in results if not isinstance(result, Exception)]
    return {
        "contracts": len(contracts),
        "timeframes": list(timeframes),
        "completed": len(reports),
        "failed": len(failures),
        "errors": [str(result) for result in failures[:20]],
        "reports": reports,
    }


async def apply_retention(
    database: Database,
    *,
    now: datetime | None = None,
    ticker_retention_days: int = 14,
    orderbook_retention_days: int = 3,
) -> dict[str, int]:
    """Prune reproducible high-volume snapshots; retain all candle history by default.

    Candles feed ATL/research reconstruction and may not be recoverable from the exchange later.
    Consequently this automated policy never deletes MarketCandle rows. A future archival policy
    must verify a durable archive and explicit recovery path before moving or pruning candles.
    """
    now = now or datetime.now(tz=UTC)
    cutoffs = {
        "tickers": now - timedelta(days=ticker_retention_days),
        "orderbooks": now - timedelta(days=orderbook_retention_days),
    }
    deleted: dict[str, int] = {"candles": 0}
    async with database.session() as session:
        for name, model, column in (
            ("tickers", MarketTicker, MarketTicker.observed_at),
            ("orderbooks", OrderBookSnapshot, OrderBookSnapshot.observed_at),
        ):
            result = await session.execute(delete(model).where(column < cutoffs[name]))
            deleted[name] = getattr(result, "rowcount", 0) or 0
        session.add(
            SystemEvent(
                level="INFO",
                component="retention",
                event_type="RETENTION_APPLIED",
                message="Expired reproducible ticker/orderbook snapshots removed; candle history preserved",
                details={"deleted": deleted, "cutoffs": {k: v.isoformat() for k, v in cutoffs.items()}},
            )
        )
    return deleted


__all__ = [
    "apply_retention",
    "capture_snapshot",
    "discover_universe",
    "score_assets",
    "sync_core_candles",
]


async def run_strategy_signals(database: Database, settings: Settings) -> dict[str, Any]:
    from titan.modules.strategy_engine.engine import run_strategy_scan

    return await run_strategy_scan(database, settings)


async def run_paper_trading(database: Database, settings: Settings) -> dict[str, Any]:
    from titan.modules.notifications.telegram import notify_trade_event
    from titan.modules.paper.engine import get_or_create_account, run_paper_cycle
    from titan.modules.risk.manager import capture_risk_snapshot

    result = await run_paper_cycle(database, settings)
    outcome_events = result.pop("outcome_events", [])
    notifications: list[dict[str, Any]] = []
    if outcome_events:
        async with database.session() as session:
            for event in outcome_events:
                event_type = str(event.get("event_type", ""))
                if event_type not in {
                    "TP1",
                    "TP2",
                    "TP3",
                    "STOP_LOSS",
                    "EXPIRED",
                    "INVALIDATED",
                    "CANCELLED",
                    "REJECTED",
                }:
                    continue
                notifications.append(
                    await notify_trade_event(
                        session,
                        settings,
                        trade_id=int(event.get("trade_id") or 0),
                        symbol=str(event["symbol"]),
                        event_type=event_type,
                        signal_id=str(event["signal_id"]) if event.get("signal_id") else None,
                        details={
                            key: value
                            for key, value in event.items()
                            if key not in {"trade_id", "signal_id", "symbol", "event_type"}
                        },
                    )
                )
    result["outcome_notifications"] = {
        "attempted": len(notifications),
        "sent": sum(1 for item in notifications if item.get("status") == "PROCESSED"),
    }
    async with database.session() as session:
        account = await get_or_create_account(session, settings)
        result["risk"] = await capture_risk_snapshot(session, account)
    return result


async def sync_core_funding(database: Database, client: ToobitPublicClient) -> dict[str, Any]:
    from titan.modules.market_data.derivatives import sync_funding_for_symbols

    async with database.session() as session:
        symbols = list(
            (
                await session.scalars(
                    select(Contract.symbol).where(
                        Contract.tier == "CORE",
                        Contract.is_active.is_(True),
                        Contract.is_crypto.is_(True),
                    )
                )
            ).all()
        )
        reports = await sync_funding_for_symbols(session, client, symbols)
    return {"contracts": len(symbols), "reports": reports}


async def run_core_intelligence(database: Database) -> dict[str, Any]:
    from titan.modules.intelligence.features import analyze_core_intelligence

    async with database.session() as session:
        return await analyze_core_intelligence(session)


__all__ += [
    "run_core_intelligence",
    "run_market_overview",
    "run_paper_trading",
    "run_short_term_signals",
    "run_strategy_signals",
    "sync_core_funding",
]


def due_market_timeframes(now: datetime) -> tuple[str, ...]:
    """Return intervals whose candle can have closed around ``now``.

    Missing intervals are additionally detected by the shared sync job, so downtime is repaired
    rather than skipped until the next calendar boundary.
    """
    minute = now.minute
    hour = now.hour
    due = ["1m"]
    for timeframe, minutes in (("3m", 3), ("5m", 5), ("15m", 15), ("30m", 30)):
        if minute % minutes == 0:
            due.append(timeframe)
    if minute < 5:
        due.append("1h")
    if minute < 5 and hour % 4 == 0:
        due.append("4h")
    if minute < 10 and hour == 0:
        due.append("1d")
    return tuple(due)


async def _missing_timeframes(database: Database, timeframes: tuple[str, ...]) -> tuple[str, ...]:
    async with database.session() as session:
        monitorable = await session.scalar(
            select(func.count())
            .select_from(Contract)
            .where(
                Contract.is_active.is_(True),
                Contract.is_crypto.is_(True),
                Contract.contract_type == "PERPETUAL",
            )
        )
        if not monitorable:
            return timeframes
        rows = await session.execute(
            select(MarketCandle.timeframe, func.count(func.distinct(MarketCandle.contract_id)))
            .where(MarketCandle.timeframe.in_(timeframes))
            .group_by(MarketCandle.timeframe)
        )
        covered = {timeframe: count for timeframe, count in rows}
    return tuple(timeframe for timeframe in timeframes if covered.get(timeframe, 0) < monitorable)


async def sync_shared_market_data(
    database: Database,
    client: ToobitPublicClient,
    settings: Settings,
    *,
    now: datetime | None = None,
    force_all: bool = False,
) -> dict[str, Any]:
    from titan.modules.floors.service import sync_shared_market_candles

    now = now or await client.server_time()
    all_timeframes = ("1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d")
    due = all_timeframes if force_all else due_market_timeframes(now)
    missing = await _missing_timeframes(database, all_timeframes)
    selected = tuple(dict.fromkeys((*due, *missing)))
    if not selected:
        return {"status": "SKIPPED", "reason": "No closed interval due", "observed_at": now}
    result = await sync_shared_market_candles(
        database,
        client,
        settings,
        timeframes=selected,
        target_bars=settings.floor_history_bars,
        now=now,
    )
    return {key: value for key, value in result.items() if key != "reports"}


async def _cursor(database: Database, component: str) -> int:
    async with database.session() as session:
        row = await session.scalar(
            select(SystemEvent)
            .where(
                SystemEvent.component == component,
                SystemEvent.event_type == "ROTATION_CURSOR",
            )
            .order_by(SystemEvent.observed_at.desc())
            .limit(1)
        )
        return int((row.details or {}).get("next_after_id", 0)) if row else 0


async def _save_cursor(database: Database, component: str, next_after_id: int) -> None:
    async with database.session() as session:
        session.add(
            SystemEvent(
                level="INFO",
                component=component,
                event_type="ROTATION_CURSOR",
                message="Full-market rotating batch cursor",
                details={"next_after_id": next_after_id},
            )
        )


async def run_floor_monitor(
    database: Database,
    settings: Settings,
    *,
    batch_size: int | None = None,
    timeframes: tuple[str, ...] = ("1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d"),
    after_id: int | None = None,
) -> dict[str, Any]:
    from titan.modules.floors.service import scan_market_floors
    from titan.modules.notifications.telegram import dispatch_floor_alerts

    async with database.session() as session:
        floor_settings = await session.scalar(select(FloorSettings).order_by(FloorSettings.id).limit(1))
    if floor_settings is None or not floor_settings.is_active:
        return {"status": "DISABLED", "batch_contracts": 0, "notifications": {"attempted": 0, "statuses": {}}}

    cursor = await _cursor(database, "floor-monitor") if after_id is None else after_id
    requested_after_id = cursor
    total_monitorable = 0
    batch_contracts = 0
    failed_contracts = 0
    levels_created = 0
    alerts = 0
    notification_attempts = 0
    notification_statuses: dict[str, int] = {}
    # Commit and dispatch contract-by-contract. This avoids withholding all floor alerts
    # until a long rotating-market batch has finished, and preserves cursor progress if a
    # later contract in the batch fails or the worker restarts.
    for _ in range(max(1, batch_size or settings.floor_scan_batch_size)):
        result = await scan_market_floors(
            database,
            timeframes=timeframes,
            batch_size=1,
            after_id=cursor,
        )
        if not result.get("batch_contracts"):
            break
        batch_contracts += int(result["batch_contracts"])
        failed_contracts += int(result["failed_contracts"])
        levels_created += int(result["levels_created"])
        alerts += int(result["alerts"])
        total_monitorable = int(result["total_monitorable_crypto_contracts"])
        cursor = int(result["next_after_id"])
        await _save_cursor(database, "floor-monitor", cursor)
        alert_ids = list(result.get("notify_alert_ids", []))
        if alert_ids:
            async with database.session() as session:
                notifications = await dispatch_floor_alerts(session, settings, alert_ids)
            notification_attempts += len(notifications)
            for item in notifications:
                status = str(item.get("status", "UNKNOWN"))
                notification_statuses[status] = notification_statuses.get(status, 0) + 1
    return {
        "observed_at": datetime.now(tz=UTC),
        "requested_after_id": requested_after_id,
        "next_after_id": cursor,
        "batch_contracts": batch_contracts,
        "failed_contracts": failed_contracts,
        "total_monitorable_crypto_contracts": total_monitorable,
        "timeframes": list(timeframes),
        "levels_created": levels_created,
        "alerts": alerts,
        "notifications": {
            "attempted": notification_attempts,
            "statuses": notification_statuses,
        },
    }


async def retry_telegram_notifications(database: Database, settings: Settings) -> dict[str, Any]:
    from titan.modules.notifications.telegram import retry_failed_deliveries

    async with database.session() as session:
        return await retry_failed_deliveries(session, settings, limit=10)


async def run_anomaly_monitor(database: Database, settings: Settings) -> dict[str, Any]:
    from titan.modules.monitoring.anomalies import detect_market_anomalies
    from titan.modules.notifications.telegram import dispatch_anomalies

    result = await detect_market_anomalies(database)
    notifications: list[Any] = []
    if result["anomaly_ids"]:
        async with database.session() as session:
            notifications = await dispatch_anomalies(session, settings, result["anomaly_ids"])
    return {
        **result,
        "notifications": {
            "attempted": len(notifications),
            "statuses": {
                status: sum(1 for item in notifications if item.get("status") == status)
                for status in {item.get("status") for item in notifications}
            },
        },
    }


async def run_floor_evaluation(
    database: Database,
    *,
    batch_size: int = 5,
    timeframes: tuple[str, ...] = ("1h", "4h"),
) -> dict[str, Any]:
    from titan.modules.floors.config import PRESETS
    from titan.modules.floors.evaluation import evaluate_and_persist
    from titan.modules.floors.service import load_validated_frame

    after_id = await _cursor(database, "floor-evaluation")
    now = datetime.now(tz=UTC)
    evaluated: list[dict[str, Any]] = []
    async with database.session() as session:
        contracts = (
            await session.scalars(
                select(Contract)
                .where(
                    Contract.id > after_id,
                    Contract.is_active.is_(True),
                    Contract.is_crypto.is_(True),
                    Contract.contract_type == "PERPETUAL",
                )
                .order_by(Contract.id)
                .limit(batch_size)
            )
        ).all()
        if not contracts and after_id:
            contracts = (
                await session.scalars(
                    select(Contract)
                    .where(
                        Contract.is_active.is_(True),
                        Contract.is_crypto.is_(True),
                        Contract.contract_type == "PERPETUAL",
                    )
                    .order_by(Contract.id)
                    .limit(batch_size)
                )
            ).all()
        for contract in contracts:
            for timeframe in timeframes:
                frame, health = await load_validated_frame(
                    session,
                    contract,
                    timeframe,
                    now=now,
                    limit=700,
                    min_bars=150,
                )
                if frame is None:
                    evaluated.append(
                        {
                            "symbol": contract.symbol,
                            "timeframe": timeframe,
                            "status": "SKIPPED",
                            "health": health,
                        }
                    )
                    continue
                row = await evaluate_and_persist(
                    session,
                    contract,
                    frame,
                    timeframe,
                    horizon_bars=12,
                    evaluation_bars=180,
                    preset=PRESETS["BALANCED"],
                    now=now,
                )
                evaluated.append(
                    {
                        "symbol": contract.symbol,
                        "timeframe": timeframe,
                        "status": "EVALUATED",
                        "run_id": row.id,
                        "samples": row.metrics.get("samples", 0),
                    }
                )
        next_after_id = contracts[-1].id if contracts else 0
    await _save_cursor(database, "floor-evaluation", next_after_id)
    return {
        "observed_at": now,
        "contracts": len(contracts),
        "next_after_id": next_after_id,
        "evaluations": evaluated,
        "stored_runs": len([item for item in evaluated if item["status"] == "EVALUATED"]),
    }


async def run_short_term_signals(
    database: Database,
    settings: Settings,
    *,
    timeframes: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    from titan.modules.notifications.telegram import dispatch_short_term_signals
    from titan.modules.short_term.service import (
        scan_short_term_market,
        update_short_term_lifecycle,
    )

    lifecycle = await update_short_term_lifecycle(database)
    lifecycle_notifications: list[dict[str, Any]] = []
    transitions = lifecycle.get("transitions", [])
    if transitions:
        from titan.modules.notifications.telegram import notify_short_term_transition

        async with database.session() as session:
            for transition in transitions:
                lifecycle_notifications.append(
                    await notify_short_term_transition(
                        session,
                        settings,
                        signal_id=transition["signal_id"],
                        previous_status=transition["previous_status"],
                        status=transition["status"],
                    )
                )
    result = await scan_short_term_market(database, settings, timeframes=timeframes)
    notifications: list[Any] = []
    if result.get("signal_ids"):
        async with database.session() as session:
            notifications = await dispatch_short_term_signals(session, settings, list(result["signal_ids"]))
    summary = {key: value for key, value in result.items() if key not in {"reports", "signal_ids"}}
    summary["lifecycle"] = {key: value for key, value in lifecycle.items() if key != "transitions"}
    summary["lifecycle"]["notifications"] = {
        "attempted": len(lifecycle_notifications),
        "sent": sum(1 for item in lifecycle_notifications if item.get("status") == "PROCESSED"),
    }
    summary["notifications"] = {
        "attempted": len(notifications),
        "statuses": {
            status: sum(1 for item in notifications if item.get("status") == status)
            for status in {item.get("status") for item in notifications}
        },
    }
    return summary


async def run_atl_monitor(
    database: Database,
    client: ToobitPublicClient,
    settings: Settings,
    *,
    batch_size: int = 30,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Rotate across every active crypto perpetual; page lifetime history back to its start."""
    from titan.modules.atl.engine import scan_atl_contract
    from titan.modules.notifications.telegram import dispatch_atl_alerts

    now = now or await client.server_time()
    cursor = await _cursor(database, "atl-monitor")
    async with database.session() as session:
        base_query = (
            select(Contract)
            .join(Exchange, Exchange.id == Contract.exchange_id)
            .where(
                Exchange.code == "toobit",
                Exchange.is_active.is_(True),
                Contract.is_active.is_(True),
                Contract.trading_status == "TRADING",
                Contract.is_crypto.is_(True),
                Contract.contract_type == "PERPETUAL",
            )
            .order_by(Contract.id)
        )
        contracts = list(
            (await session.scalars(base_query.where(Contract.id > cursor).limit(batch_size))).all()
        )
        if len(contracts) < batch_size:
            remaining = batch_size - len(contracts)
            wrapped = list(
                (await session.scalars(base_query.where(Contract.id <= cursor).limit(remaining))).all()
            )
            contracts.extend(wrapped)
        if not contracts and cursor:
            contracts = list((await session.scalars(base_query.limit(batch_size))).all())
        reports = [await scan_atl_contract(session, client, contract, now=now) for contract in contracts]
        event_ids = [event_id for report in reports for event_id in report.get("events", [])]
        notifications = await dispatch_atl_alerts(session, settings, event_ids) if event_ids else []
        next_cursor = contracts[-1].id if contracts else cursor
    if contracts:
        await _save_cursor(database, "atl-monitor", next_cursor)
    async with database.session() as session:
        from titan.modules.atl.engine import atl_history_inventory

        inventory = await atl_history_inventory(session)
    return {
        "status": "COMPLETED",
        "batch_contracts": len(contracts),
        "next_after_id": next_cursor,
        "reports": reports,
        "history_inventory": inventory,
        "notifications": {
            "attempted": len(notifications),
            "sent": sum(1 for result in notifications if result.get("status") == "PROCESSED"),
        },
    }


async def run_market_overview(database: Database, settings: Settings) -> dict[str, Any]:
    from titan.modules.monitoring.overview import capture_market_overview
    from titan.modules.notifications.telegram import dispatch_market_conditions

    result = await capture_market_overview(database)
    notifications: list[Any] = []
    if result.get("condition_ids"):
        async with database.session() as session:
            notifications = await dispatch_market_conditions(session, settings, list(result["condition_ids"]))
    return {
        **result,
        "notifications": {
            "attempted": len(notifications),
            "statuses": {
                status: sum(1 for item in notifications if item.get("status") == status)
                for status in {item.get("status") for item in notifications}
            },
        },
    }
