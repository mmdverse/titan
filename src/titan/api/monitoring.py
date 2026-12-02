from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from titan.api.deps import get_database
from titan.db.models import MarketCondition, MarketOverviewSnapshot
from titan.db.session import Database
from titan.modules.monitoring.overview import latest_overview

router = APIRouter(tags=["monitoring"])


def _overview_dict(row: MarketOverviewSnapshot) -> dict[str, Any]:
    return {
        "id": row.id,
        "observed_at": row.observed_at.isoformat(),
        "contracts_observed": row.contracts_observed,
        "advancers": row.advancers,
        "decliners": row.decliners,
        "unchanged": row.unchanged,
        "median_change_percent": float(row.median_change_percent)
        if row.median_change_percent is not None
        else None,
        "average_change_percent": float(row.average_change_percent)
        if row.average_change_percent is not None
        else None,
        "total_quote_volume_24h": float(row.total_quote_volume_24h)
        if row.total_quote_volume_24h is not None
        else None,
        "btc_change_percent": float(row.btc_change_percent) if row.btc_change_percent is not None else None,
        "eth_change_percent": float(row.eth_change_percent) if row.eth_change_percent is not None else None,
        "stale_tickers": row.stale_tickers,
        "strongest": row.strongest,
        "weakest": row.weakest,
        "details": row.details,
    }


@router.get("/market/overview")
async def market_overview(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        row = await latest_overview(session)
        if row is None:
            return {"status": "NO_DATA", "message": "No market overview snapshot captured yet"}
        return _overview_dict(row)


@router.get("/market/overview/history")
async def market_overview_history(
    limit: int = Query(100, ge=1, le=1000),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    async with database.session() as session:
        rows = (
            await session.scalars(
                select(MarketOverviewSnapshot)
                .order_by(MarketOverviewSnapshot.observed_at.desc())
                .limit(limit)
            )
        ).all()
    return {"items": [_overview_dict(row) for row in rows]}


@router.get("/market/conditions")
async def market_conditions(
    condition_type: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    conditions = []
    if condition_type:
        conditions.append(MarketCondition.condition_type == condition_type.upper())
    async with database.session() as session:
        rows = (
            await session.scalars(
                select(MarketCondition)
                .where(*conditions)
                .order_by(MarketCondition.observed_at.desc())
                .limit(limit)
            )
        ).all()
    return {
        "items": [
            {
                "id": row.id,
                "condition_type": row.condition_type,
                "severity": row.severity,
                "score": float(row.score),
                "observed_at": row.observed_at.isoformat(),
                "details": row.details,
                "notified_at": row.notified_at.isoformat() if row.notified_at else None,
            }
            for row in rows
        ]
    }


@router.post("/market/overview/capture")
async def capture_overview(
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    from titan.modules.monitoring.overview import capture_market_overview

    return await capture_market_overview(database)


__all__ = ["router"]
