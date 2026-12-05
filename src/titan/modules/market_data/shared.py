"""Shared cryptocurrency market-data acquisition, independent of floor scanning."""

import asyncio
from datetime import datetime
from typing import Any

from sqlalchemy import select

from titan.core.config import Settings
from titan.db.models import Contract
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
                    return {
                        "symbol": contract.symbol,
                        "timeframe": timeframe,
                        "status": "FAILED",
                        "error": str(exc)[:500],
                    }

    tasks = [sync_one(contract, timeframe) for contract in contracts for timeframe in timeframes]
    results = await asyncio.gather(*tasks)
    failed = [item for item in results if item["status"] == "FAILED"]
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
