"""Shared cryptocurrency market-data acquisition, independent of floor scanning."""

import asyncio
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from titan.core.config import Settings
from titan.db.models import CandleSyncState, Contract, TimeframeSyncState
from titan.db.session import Database
from titan.exchange.toobit.client import INTERVAL_MS, ToobitPublicClient
from titan.modules.market_data.collector import sync_candles


def _tf_scheduling_rank(timeframe: str) -> tuple[int, int]:
    """Ingest 1m bars first so downstream consumers see fresh closes within the first seconds."""
    lane = 0 if timeframe == "1m" else (1 if timeframe in {"3m", "5m"} else 2)
    return (lane, INTERVAL_MS.get(timeframe, 0))


async def sync_shared_market_candles(
    database: Database,
    client: ToobitPublicClient,
    settings: Settings,
    *,
    timeframes: tuple[str, ...] = ("1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d"),
    target_bars: int = 600,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Acquire shared candles for signals, strategies, ATL, and market monitoring."""
    now = now or await client.server_time()
    async with database.session() as session:
        contracts = list(
            (
                await session.scalars(
                    select(Contract)
                    .where(
                        Contract.is_active.is_(True),
                        Contract.is_crypto.is_(True),
                        Contract.contract_type == "PERPETUAL",
                    )
                    .order_by(Contract.id)
                )
            ).all()
        )
    # Actual exchange HTTP in-flight is bounded (and prioritized) by ToobitPublicClient's
    # PriorityHttpLimiter; DB checkouts are released before network I/O. Bounding the whole
    # DB+HTTP+DB cycle to the HTTP limit needlessly serialized ~20ms of local DB work per bar.
    # Match the HTTP concurrency cap (12): 24 outer tasks only contended for the 10-conn DB pool
    # while waiting on the same 12-slot PriorityHttpLimiter on 1 vCPU.
    semaphore = asyncio.Semaphore(max(8, settings.toobit_max_concurrency))

    async def sync_one(
        contract: Contract, timeframe: str, *, prefer_derivation: bool = False
    ) -> dict[str, Any]:
        async with semaphore:
            # session.__aexit__ commits AFTER the body: keep it inside try so a flush/commit
            # error (e.g. lock_timeout) rolls back cleanly and is isolated to this one contract
            # instead of raising PendingRollbackError out of asyncio.gather and failing all 513.
            try:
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
                        now=now,
                        prefer_derivation=prefer_derivation,
                    )
                    validation = result["validation"]
                    return {
                        "symbol": contract.symbol,
                        "timeframe": timeframe,
                        "status": validation.status,
                        "bars": validation.valid_count,
                        "inserted": result["inserted"],
                        "updated": result["updated"],
                        "derived_locally": bool(result.get("derived_locally")),
                    }
            except Exception as exc:
                await _record_sync_failure(database, contract.id, timeframe, observed_at=now, error=str(exc))
                return {
                    "symbol": contract.symbol,
                    "timeframe": timeframe,
                    "status": "FAILED",
                    "error": str(exc)[:500],
                }

    ordered_timeframes = tuple(sorted(timeframes, key=_tf_scheduling_rank))
    results: list[dict[str, Any]] = []
    if "1m" in ordered_timeframes:
        # Complete every 1m sync FIRST so 3m/5m can be aggregated locally from exact,
        # freshly persisted 1m closes instead of spending 513 extra exchange HTTP calls.
        results.extend(await asyncio.gather(*(sync_one(c, "1m") for c in contracts)))
    for timeframe in ordered_timeframes:
        if timeframe == "1m":
            continue
        prefer = settings.market_data_derive_from_1m and "1m" in ordered_timeframes
        results.extend(
            await asyncio.gather(*(sync_one(c, timeframe, prefer_derivation=prefer) for c in contracts))
        )
    failed = [item for item in results if item["status"] == "FAILED"]
    http_saved = sum(1 for item in results if item.get("derived_locally"))
    await _record_timeframe_results(database, timeframes, results, observed_at=now)
    return {
        "observed_at": now,
        "contracts": len(contracts),
        "timeframes": list(timeframes),
        "jobs": len(results),
        "http_saved": http_saved,
        "failed": len(failed),
        "failed_timeframes": sorted({item["timeframe"] for item in failed}),
        "errors": failed[:30],
        "reports": results,
    }


async def _record_sync_failure(
    database: Database,
    contract_id: int,
    timeframe: str,
    *,
    observed_at: datetime,
    error: str,
) -> None:
    finished = datetime.now(tz=UTC)
    status = "HISTORY_UNAVAILABLE" if "400" in error or "symbol" in error.lower() else "FAILED"
    try:
        async with database.session() as session:
            state = await session.get(CandleSyncState, (contract_id, timeframe))
            if state is None:
                state = CandleSyncState(contract_id=contract_id, timeframe=timeframe)
                session.add(state)
            state.last_sync_observed_at = observed_at
            state.last_sync_finished_at = finished
            state.last_status = status
            state.consecutive_failures = int(state.consecutive_failures or 0) + 1
            state.updated_at = finished
    except Exception:
        # Sync-state bookkeeping must never mask the primary sync outcome.
        return


async def _record_timeframe_results(
    database: Database,
    timeframes: tuple[str, ...],
    results: list[dict[str, Any]],
    *,
    observed_at: datetime,
) -> None:
    finished = datetime.now(tz=UTC)
    async with database.session() as session:
        for timeframe in timeframes:
            failed_count = sum(
                1 for item in results if item["timeframe"] == timeframe and item["status"] == "FAILED"
            )
            state = await session.get(TimeframeSyncState, timeframe)
            if state is None:
                state = TimeframeSyncState(timeframe=timeframe)
                session.add(state)
            state.last_run_at = finished
            state.last_failed_count = failed_count
            if failed_count == 0:
                state.last_clean_observed_at = observed_at
            state.updated_at = finished
