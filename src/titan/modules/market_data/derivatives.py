from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import Contract, FundingHistory
from titan.exchange.toobit.client import ToobitPublicClient, decimal_or_none, utc_from_ms


async def sync_funding_history(
    session: AsyncSession,
    client: ToobitPublicClient,
    contract: Contract,
    *,
    limit: int = 1000,
) -> dict[str, Any]:
    """Persist actual settlement rates; these are the only funding source used by default."""
    rows = await client.funding_history(contract.symbol, limit=limit)
    parsed: dict[datetime, tuple[Decimal, str | None]] = {}
    for row in rows:
        timestamp = row.get("settleTime") or row.get("fundingTime") or row.get("time")
        rate = decimal_or_none(row.get("settleRate") or row.get("fundingRate") or row.get("rate"))
        if timestamp is None or rate is None:
            continue
        parsed[utc_from_ms(timestamp)] = (rate, row.get("period"))
    existing: dict[datetime, FundingHistory] = {}
    if parsed:
        existing_rows = (
            await session.scalars(
                select(FundingHistory).where(
                    FundingHistory.contract_id == contract.id,
                    FundingHistory.funding_time.in_(list(parsed)),
                )
            )
        ).all()
        existing = {
            row.funding_time.replace(tzinfo=UTC) if row.funding_time.tzinfo is None else row.funding_time: row
            for row in existing_rows
        }
    inserted = updated = 0
    for funding_time, (rate, period) in parsed.items():
        funding_row = existing.get(funding_time)
        if funding_row is None:
            funding_row = FundingHistory(contract_id=contract.id, funding_time=funding_time, rate=rate)
            session.add(funding_row)
            inserted += 1
        else:
            funding_row.rate = rate
            updated += 1
        funding_row.period = period
    await session.flush()
    return {
        "symbol": contract.symbol,
        "received": len(rows),
        "inserted": inserted,
        "updated": updated,
        "total": len(parsed),
    }


async def funding_events(
    session: AsyncSession,
    contract_id: int,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[tuple[datetime, float]]:
    conditions = [FundingHistory.contract_id == contract_id]
    if start is not None:
        conditions.append(FundingHistory.funding_time >= start)
    if end is not None:
        conditions.append(FundingHistory.funding_time <= end)
    rows = (
        await session.scalars(select(FundingHistory).where(*conditions).order_by(FundingHistory.funding_time))
    ).all()
    return [
        (
            row.funding_time.replace(tzinfo=UTC) if row.funding_time.tzinfo is None else row.funding_time,
            float(row.rate),
        )
        for row in rows
    ]


async def sync_funding_for_symbols(
    session: AsyncSession,
    client: ToobitPublicClient,
    symbols: list[str],
) -> list[dict[str, Any]]:
    reports: list[dict[str, Any]] = []
    for symbol in symbols:
        contract = await session.scalar(select(Contract).where(Contract.symbol == symbol))
        if contract is None:
            reports.append({"symbol": symbol, "status": "NOT_FOUND"})
            continue
        await session.commit()
        reports.append(await sync_funding_history(session, client, contract))
        await session.commit()
    return reports


__all__ = ["funding_events", "sync_funding_for_symbols", "sync_funding_history"]
