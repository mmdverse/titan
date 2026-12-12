import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from titan.core.config import Settings
from titan.db.models import (
    CandleSyncState,
    Contract,
    Exchange,
    JobRun,
    RuntimeState,
    SystemEvent,
    TimeframeSyncState,
)
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient
from titan.exchange.toobit.rate_limit import PRIORITY_CRITICAL
from titan.modules.assets.scoring import HardFilterConfig, ScoringWeights, refresh_asset_intelligence
from titan.modules.market_data.collector import sync_candles
from titan.modules.universe.market_snapshot import capture_market_snapshot
from titan.modules.universe.service import sync_universe
from titan.workers.retention import apply_retention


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


__all__ = [
    "apply_retention",
    "capture_snapshot",
    "discover_universe",
    "score_assets",
    "sync_core_candles",
]


async def run_strategy_signals(database: Database, settings: Settings) -> dict[str, Any]:
    if not settings.legacy_signals_enabled:
        return {"status": "SKIPPED", "reason": "legacy signal engine retired"}
    from titan.modules.strategy_engine.engine import run_strategy_scan

    return await run_strategy_scan(database, settings)


async def run_paper_trading(database: Database, settings: Settings) -> dict[str, Any]:
    if not settings.legacy_signals_enabled:
        return {"status": "SKIPPED", "reason": "legacy signal engine retired"}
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
            select(CandleSyncState.timeframe, func.count())
            .join(Contract, CandleSyncState.contract_id == Contract.id)
            .where(
                CandleSyncState.timeframe.in_(timeframes),
                CandleSyncState.last_closed_open_time.is_not(None),
                Contract.is_active.is_(True),
                Contract.is_crypto.is_(True),
                Contract.contract_type == "PERPETUAL",
            )
            .group_by(CandleSyncState.timeframe)
        )
        covered = {timeframe: count for timeframe, count in rows}
    return tuple(timeframe for timeframe in timeframes if covered.get(timeframe, 0) < monitorable)


async def _seed_timeframe_state_from_job_runs(
    database: Database, timeframes: tuple[str, ...], now: datetime
) -> None:
    """One-time handoff from pre-DB-1 JobRun history into O(1) timeframe_sync_state."""
    async with database.session() as session:
        existing = await session.scalar(select(func.count()).select_from(TimeframeSyncState))
        if existing:
            return
        runs: list[dict[str, Any] | None] = list(
            (
                await session.scalars(
                    select(JobRun.details)
                    .where(
                        JobRun.job_name == "shared-market-data",
                        JobRun.status == "SUCCESS",
                        JobRun.started_at >= now - timedelta(days=3),
                    )
                    .order_by(JobRun.started_at.desc())
                    .limit(5000)
                )
            ).all()
        )
        last: dict[str, datetime] = {}
        for details in runs:
            result = (details or {}).get("result") or {}
            if not isinstance(result, dict):
                continue
            failed = result.get("failed")
            failed_timeframes = result.get("failed_timeframes")
            if failed != 0 and not isinstance(failed_timeframes, list):
                continue
            try:
                observed = datetime.fromisoformat(result["observed_at"])
            except (KeyError, TypeError, ValueError):
                continue
            observed = observed.replace(tzinfo=UTC) if observed.tzinfo is None else observed.astimezone(UTC)
            if observed > now:
                continue
            for timeframe in result.get("timeframes", []):
                if (
                    timeframe in timeframes
                    and timeframe not in last
                    and timeframe not in (failed_timeframes or [])
                ):
                    last[timeframe] = observed
            if len(last) == len(timeframes):
                break
        seeded_at = datetime.now(tz=UTC)
        for timeframe in timeframes:
            session.add(
                TimeframeSyncState(
                    timeframe=timeframe,
                    last_clean_observed_at=last.get(timeframe),
                    last_run_at=seeded_at,
                    last_failed_count=0,
                    updated_at=seeded_at,
                )
            )


async def _overdue_market_timeframes(
    database: Database, timeframes: tuple[str, ...], now: datetime
) -> tuple[str, ...]:
    """Include boundaries missed while an earlier sync was still running.

    A successful all-contract run is credited to the exchange time captured at
    its start, not completion. Failed or incomplete runs cannot prove freshness.
    If history is unavailable we conservatively schedule the timeframe.
    """
    from titan.exchange.toobit.client import INTERVAL_MS

    now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    async with database.session() as session:
        if not await session.scalar(select(func.count()).select_from(TimeframeSyncState)):
            initialized = True
        else:
            initialized = False
    if initialized:
        await _seed_timeframe_state_from_job_runs(database, timeframes, now)

    async with database.session() as session:
        rows = (
            await session.scalars(
                select(TimeframeSyncState).where(TimeframeSyncState.timeframe.in_(timeframes))
            )
        ).all()
    last: dict[str, datetime] = {}
    for row in rows:
        observed = row.last_clean_observed_at
        if observed is None:
            continue
        observed = observed.replace(tzinfo=UTC) if observed.tzinfo is None else observed.astimezone(UTC)
        if observed <= now:
            last[row.timeframe] = observed
    overdue = [
        timeframe
        for timeframe in timeframes
        if timeframe not in last
        or int(last[timeframe].timestamp() * 1000) // INTERVAL_MS[timeframe]
        < int(now.timestamp() * 1000) // INTERVAL_MS[timeframe]
    ]
    # The oldest last-successful interval gets priority; unknown history comes first.
    return tuple(sorted(overdue, key=lambda name: last.get(name, datetime.min.replace(tzinfo=UTC))))


async def sync_shared_market_data(
    database: Database,
    client: ToobitPublicClient,
    settings: Settings,
    *,
    now: datetime | None = None,
    force_all: bool = False,
) -> dict[str, Any]:
    from titan.modules.market_data.shared import sync_shared_market_candles

    now = now or await client.server_time()
    all_timeframes = ("1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d")
    due = all_timeframes if force_all else due_market_timeframes(now)
    overdue = () if force_all else await _overdue_market_timeframes(database, all_timeframes, now)
    missing = await _missing_timeframes(database, all_timeframes)
    selected: tuple[str, ...]
    if force_all:
        selected = all_timeframes
    else:
        # Bound a catch-up batch to avoid one long run starving every other job.
        # Always refresh 1m; older missed timeframes rotate ahead of newer ones.
        candidates = tuple(dict.fromkeys(("1m", *overdue, *missing, *due)))
        selected = candidates[:3]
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
    key = f"rotation_cursor:{component}"
    async with database.session() as session:
        state = await session.get(RuntimeState, key)
        if state is not None:
            return int((state.value or {}).get("next_after_id", 0))
        # One-time fallback for upgrades from SystemEvent-based cursors.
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
    key = f"rotation_cursor:{component}"
    now = datetime.now(tz=UTC)
    async with database.session() as session:
        state = await session.get(RuntimeState, key)
        if state is None:
            session.add(RuntimeState(key=key, value={"next_after_id": next_after_id}, updated_at=now))
        else:
            state.value = {"next_after_id": next_after_id}
            state.updated_at = now


async def retry_telegram_notifications(
    database: Database, settings: Settings, client: ToobitPublicClient | None = None
) -> dict[str, Any]:
    from titan.modules.notifications.telegram import retry_failed_deliveries

    async with database.session() as session:
        if client is not None:
            session.info["short_term_market_client"] = client
        return await retry_failed_deliveries(session, settings, limit=10)


async def run_anomaly_monitor(database: Database, settings: Settings) -> dict[str, Any]:
    """Anomaly detection is telemetry-only; Telegram gets one curated daily digest instead."""
    from titan.modules.monitoring.anomalies import detect_market_anomalies

    result = await detect_market_anomalies(database)
    return {
        **result,
        "notifications": {"attempted": 0, "statuses": {}, "mode": "digest_only"},
    }


async def run_market_anomaly_digest(database: Database, settings: Settings) -> dict[str, Any]:
    from titan.modules.notifications.anomaly_digest import dispatch_market_anomaly_digest

    now = datetime.now(tz=UTC)
    async with database.session() as session:
        return await dispatch_market_anomaly_digest(session, settings, now=now)


async def run_daily_results_report(database: Database, settings: Settings) -> dict[str, Any]:
    from titan.modules.notifications.daily_report import dispatch_daily_results_report

    now = datetime.now(tz=UTC)
    async with database.session() as session:
        return await dispatch_daily_results_report(session, settings, now=now)


async def run_premove_c1_shadow(database: Database, settings: Settings) -> dict[str, Any]:
    if not settings.premove_shadow_enabled:
        return {"status": "DISABLED"}
    from titan.modules.premove.c1_shadow import run_c1_shadow

    async with database.session() as session:
        return await run_c1_shadow(session)


async def run_hunter_data_flush(database: Database, settings: Settings) -> dict[str, Any]:
    """Drain the live Hunter data plane into hunter_tick_stats (no-op when disabled)."""
    from titan.hunter.data.service import get_hunter_service

    service = get_hunter_service()
    if service is None or not settings.hunter_data_enabled:
        return {"status": "SKIPPED", "reason": "hunter data plane disabled"}
    return await service.flush(database)


async def run_hunter_premove_scan(database: Database, settings: Settings) -> dict[str, Any]:
    """Pre-move watchlist scan + prediction resolution (shadow/DB only)."""
    if not settings.hunter_premove_enabled:
        return {"status": "SKIPPED", "reason": "hunter premove disabled"}
    from titan.hunter.premove.scanner import run_premove_scan

    return await run_premove_scan(database, settings)


async def run_hunter_trigger_status(database: Database, settings: Settings) -> dict[str, Any]:
    """Observability snapshot for the shadow trigger (no side effects)."""
    if not settings.hunter_trigger_enabled:
        return {"status": "SKIPPED", "reason": "hunter trigger disabled"}
    from sqlalchemy import func, select

    from titan.db.models import HunterSignal
    from titan.hunter.trigger.service import get_trigger_service

    async with database.session() as session:
        rows = (
            await session.execute(
                select(HunterSignal.status, func.count()).group_by(HunterSignal.status)
            )
        ).all()
    service = get_trigger_service()
    return {
        "status": "OK",
        "signals_by_status": {str(s): int(c) for s, c in rows},
        "counters": dict(service.counters) if service else None,
    }


async def run_fast_short_term_lifecycle(
    database: Database, settings: Settings, client: ToobitPublicClient
) -> dict[str, Any]:
    """Track delivered 1m signals using bounded live public candles, without DB ingestion writes."""
    from titan.db.models import ShortTermSignal
    from titan.modules.notifications.lifecycle_outbox import dispatch_pending_lifecycle_events
    from titan.modules.short_term.service import ACTIVE_STATUSES, update_short_term_lifecycle

    now = datetime.now(UTC)
    async with database.session() as session:
        rows = (
            await session.execute(
                select(Contract.id, Contract.symbol)
                .join(ShortTermSignal, ShortTermSignal.contract_id == Contract.id)
                .where(
                    ShortTermSignal.timeframe == "1m",
                    ShortTermSignal.notified_at.is_not(None),
                    ShortTermSignal.status.in_(ACTIVE_STATUSES),
                    func.coalesce(ShortTermSignal.context["interactive_gate_v1"].as_boolean(), False).is_(
                        False
                    ),
                )
                .order_by(ShortTermSignal.updated_at, ShortTermSignal.id)
                .limit(30)
            )
        ).all()
    contracts = dict(rows)

    async def fetch(contract_id: int, symbol: str) -> tuple[int, list[Any]]:
        try:
            bars = await asyncio.wait_for(
                client.klines(symbol, "1m", limit=80, server_now=now, priority=PRIORITY_CRITICAL),
                timeout=8,
            )
            return contract_id, bars
        except Exception:
            return contract_id, []

    from titan.modules.short_term.interactive import monitor_interactive_signals

    gather_items: list[Any] = []
    if contracts:
        gather_items.append(asyncio.gather(*(fetch(cid, symbol) for cid, symbol in contracts.items())))
    gather_items.append(monitor_interactive_signals(database, client, now=now))
    gathered = await asyncio.gather(*gather_items)
    live = dict(gathered[0]) if contracts else {}
    interactive = gathered[-1]
    lifecycle = await update_short_term_lifecycle(
        database, now=now, limit=30, live_candles=live, only_notified_1m=True
    )
    notifications = await dispatch_pending_lifecycle_events(database, settings, limit=10)
    return {
        "lifecycle": {key: value for key, value in lifecycle.items() if key != "transitions"},
        "interactive": interactive,
        "notifications": notifications,
    }


async def sweep_expired_short_term_decisions(
    database: Database, settings: Settings
) -> dict[str, Any]:
    from titan.modules.short_term.interactive import sweep_expired_decisions

    return await sweep_expired_decisions(database, settings)


async def run_short_term_outcomes(database: Database, settings: Settings) -> dict[str, Any]:
    from titan.modules.notifications.lifecycle_outbox import dispatch_pending_lifecycle_events
    from titan.modules.short_term.interactive import dispatch_interactive_events

    legacy = await dispatch_pending_lifecycle_events(database, settings, limit=10)
    interactive = await dispatch_interactive_events(database, settings, limit=20)
    return {"legacy": legacy, "interactive": interactive}


async def run_short_term_signals(
    database: Database,
    settings: Settings,
    *,
    timeframes: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    from titan.modules.short_term.service import (
        scan_short_term_market,
        update_short_term_lifecycle,
    )

    lifecycle = await update_short_term_lifecycle(database, exclude_notified_1m=True)
    from titan.modules.notifications.lifecycle_outbox import dispatch_pending_lifecycle_events

    lifecycle_notifications = await dispatch_pending_lifecycle_events(database, settings)

    if not settings.legacy_signals_enabled:
        return {
            "status": "SKIPPED",
            "reason": "legacy signal engine retired (hunter engine is the signal source)",
            "lifecycle": {key: value for key, value in lifecycle.items() if key != "transitions"},
            "lifecycle_notifications": lifecycle_notifications,
        }
    result = await scan_short_term_market(database, settings, timeframes=timeframes)
    sweep = await sweep_expired_short_term_decisions(database, settings)
    notifications = result.get("notifications", [])
    summary = {
        key: value for key, value in result.items() if key not in {"reports", "signal_ids", "notifications"}
    }
    summary["decision_sweep"] = sweep
    summary["lifecycle"] = {key: value for key, value in lifecycle.items() if key != "transitions"}
    summary["lifecycle"]["notifications"] = lifecycle_notifications
    summary["notifications"] = {
        "attempted": len(notifications),
        "statuses": {
            status: sum(1 for item in notifications if item.get("status") == status)
            for status in {item.get("status") for item in notifications}
        },
    }
    return summary


async def run_day_hunt_signals(
    database: Database,
    settings: Settings,
) -> dict[str, Any]:
    if not settings.legacy_signals_enabled:
        return {"status": "SKIPPED", "reason": "legacy signal engine retired"}
    from titan.modules.dayhunt.service import scan_day_hunt_market

    result = await scan_day_hunt_market(database, settings)
    notifications = result.get("notifications", [])
    summary = {
        key: value for key, value in result.items() if key not in {"reports", "signal_ids", "notifications"}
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
    batch_size: int = 60,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Rotate across every active crypto perpetual; page lifetime history back to its start.

    Live phase is DB-only (no exchange HTTP), so a full sweep runs every ~9 minutes at 514
    contracts instead of ~18. Raised from 30 after the ATL deep-debug (2026-12-07).
    """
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
        # Release the read transaction before paginated exchange HTTP inside scan_atl_contract.
        await session.commit()
        reports = []
        for contract in contracts:
            report = await scan_atl_contract(session, client, contract, now=now)
            # Commit per contract so bootstrap progress survives restarts and never holds a long tx.
            await session.commit()
            reports.append(report)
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
