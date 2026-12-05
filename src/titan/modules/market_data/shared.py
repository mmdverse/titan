"""Shared cryptocurrency market-data acquisition, independent of floor scanning."""

import asyncio
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from titan.core.config import Settings
from titan.db.models import CandleSyncState, Contract, TimeframeSyncState
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient
from titan.modules.market_data.collector import sync_candles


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
    semaphore = asyncio.Semaphore(max(1, settings.toobit_max_concurrency))

    async def sync_one(contract: Contract, timeframe: str) -> dict[str, Any]:
        async with semaphore:
            async with database.session() as session:
                current = await session.get(Contract, contract.id)
                if current is None:
                    return {"symbol": contract.symbol, "timeframe": timeframe, "status": "SKIPPED"}
                try:
                    result = await sync_candles(
                        session,
                        client,
                        current,
                        timeframe,
                        target_bars=target_bars,
                        now=now,
                    )
                    validation = result["validation"]
                    return {
                        "symbol": contract.symbol,
                        "timeframe": timeframe,
                        "status": validation.status,
                        "bars": validation.valid_count,
                        "inserted": result["inserted"],
                        "updated": result["updated"],
                    }
                except Exception as exc:
                    await _record_sync_failure(
                        database, contract.id, timeframe, observed_at=now, error=str(exc)
                    )
                    return {
                        "symbol": contract.symbol,
                        "timeframe": timeframe,
                        "status": "FAILED",
                        "error": str(exc)[:500],
                    }

    tasks = [sync_one(contract, timeframe) for contract in contracts for timeframe in timeframes]
    results = await asyncio.gather(*tasks)
    failed = [item for item in results if item["status"] == "FAILED"]
    await _record_timeframe_results(database, timeframes, results, observed_at=now)
    return {
        "observed_at": now,
        "contracts": len(contracts),
        "timeframes": list(timeframes),
        "jobs": len(results),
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
