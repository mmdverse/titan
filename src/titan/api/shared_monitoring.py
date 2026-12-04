"""Shared market monitoring and notification settings."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select

from titan.api.deps import get_database, get_settings, get_toobit
from titan.core.config import Settings
from titan.db.models import Contract, MarketAnomaly, MarketTicker
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient
from titan.modules.notifications.telegram import CATEGORIES, get_notification_settings, notification_dict

router = APIRouter(tags=["monitoring", "notifications"])
FLOOR_TIMEFRAMES = ("1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d")
ALERT_STAGES = ("APPROACHING", "TOUCHED", "PROBABLE_FLOOR", "CONFIRMED_REVERSAL", "BROKEN")


def _json(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    return value


class NotificationUpdate(BaseModel):
    enabled: bool | None = None
    sensitivity: str | None = None
    min_score: float | None = Field(default=None, ge=0, le=100)
    timeframes: list[str] | None = None
    stages: list[str] | None = None
    chat_ids: list[int] | None = None


class SharedSyncRequest(BaseModel):
    timeframes: list[str] = list(FLOOR_TIMEFRAMES)
    target_bars: int = Field(default=600, ge=100, le=5000)

    @field_validator("timeframes")
    @classmethod
    def validate_sync_timeframes(cls, value: list[str]) -> list[str]:
        invalid = set(value) - set(FLOOR_TIMEFRAMES)
        if invalid or not value:
            raise ValueError(f"invalid/empty timeframes: {sorted(invalid)}")
        return value


@router.post("/market/shared-sync")
async def shared_market_sync(
    request: SharedSyncRequest,
    database: Database = Depends(get_database),
    client: ToobitPublicClient = Depends(get_toobit),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    from titan.modules.market_data.shared import sync_shared_market_candles

    return await sync_shared_market_candles(
        database,
        client,
        settings,
        timeframes=tuple(request.timeframes),
        target_bars=request.target_bars,
    )


@router.get("/market/monitor")
async def market_monitor(
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    search: str | None = Query(None, max_length=50),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    conditions = [
        Contract.is_active.is_(True),
        Contract.is_crypto.is_(True),
        Contract.contract_type == "PERPETUAL",
    ]
    if search:
        conditions.append(Contract.symbol.ilike(f"%{search.upper()}%"))
    async with database.session() as session:
        latest = (
            select(
                MarketTicker.contract_id.label("contract_id"),
                func.max(MarketTicker.observed_at).label("observed_at"),
            )
            .group_by(MarketTicker.contract_id)
            .subquery()
        )
        total = await session.scalar(select(func.count()).select_from(Contract).where(*conditions))
        result: Any = await session.execute(
            select(
                Contract,
                MarketTicker,
            )
            .outerjoin(latest, latest.c.contract_id == Contract.id)
            .outerjoin(
                MarketTicker,
                (MarketTicker.contract_id == Contract.id)
                & (MarketTicker.observed_at == latest.c.observed_at),
            )
            .where(*conditions)
            .order_by(Contract.symbol)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = result.all()
        items = []
        for contract, ticker in rows:
            items.append(
                {
                    "symbol": contract.symbol,
                    "base_asset": contract.base_asset,
                    "quote_asset": contract.quote_asset,
                    "tier": contract.tier,
                    "asset_class": contract.asset_class,
                    "last_price": _json(ticker.last_price) if ticker else None,
                    "price_change_percent": _json(ticker.price_change_percent) if ticker else None,
                    "quote_volume_24h": _json(ticker.quote_volume_24h) if ticker else None,
                    "spread_bps": _json(ticker.spread_bps) if ticker else None,
                    "funding_rate": _json(ticker.funding_rate) if ticker else None,
                    "open_interest": _json(ticker.open_interest) if ticker else None,
                    "market_observed_at": _json(ticker.observed_at) if ticker else None,
                    "is_stale": ticker.is_stale if ticker else None,
                    "quality_flags": ticker.quality_flags if ticker else ["MISSING_TICKER"],
                }
            )
    return {"page": page, "page_size": page_size, "total": total or 0, "items": items}


@router.get("/market/monitor/summary")
async def monitor_summary(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        crypto = await session.scalar(
            select(func.count())
            .select_from(Contract)
            .where(
                Contract.is_active.is_(True),
                Contract.is_crypto.is_(True),
                Contract.contract_type == "PERPETUAL",
            )
        )
        non_crypto = await session.scalar(
            select(func.count())
            .select_from(Contract)
            .where(Contract.is_active.is_(True), Contract.is_crypto.is_(False))
        )
        recent_anomalies = await session.scalar(
            select(func.count())
            .select_from(MarketAnomaly)
            .where(
                MarketAnomaly.observed_at
                >= datetime.now(tz=UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            )
        )
        core = await session.scalar(
            select(func.count())
            .select_from(Contract)
            .where(Contract.tier == "CORE", Contract.is_crypto.is_(True))
        )
    return {
        "crypto_contracts_monitored": crypto or 0,
        "active_non_crypto_excluded": non_crypto or 0,
        "deep_trading_core": min(core or 0, 50),
        "anomalies_today": recent_anomalies or 0,
        "note": "Market monitoring is independent of the deep-trading Core universe.",
    }


@router.get("/market/anomalies")
async def market_anomalies(
    symbol: str | None = None,
    anomaly_type: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    conditions = []
    if anomaly_type:
        conditions.append(MarketAnomaly.anomaly_type == anomaly_type)
    async with database.session() as session:
        query = select(MarketAnomaly, Contract).join(Contract)
        if symbol:
            conditions.append(Contract.symbol == symbol.upper())
        rows = (
            await session.execute(
                query.where(*conditions).order_by(MarketAnomaly.observed_at.desc()).limit(limit)
            )
        ).all()
    return {
        "items": [
            {
                "id": row.id,
                "symbol": contract.symbol,
                "anomaly_type": row.anomaly_type,
                "severity": row.severity,
                "score": _json(row.score),
                "observed_at": _json(row.observed_at),
                "details": row.details,
                "notified_at": _json(row.notified_at),
            }
            for row, contract in rows
        ]
    }


@router.get("/notifications/settings")
async def notification_settings(
    database: Database = Depends(get_database),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    async with database.session() as session:
        rows = await get_notification_settings(session, settings)
        return {
            "telegram_globally_enabled": settings.telegram_enabled,
            "categories": {
                name: notification_dict(rows[name]) for name in CATEGORIES if name != "FLOOR_ALERTS"
            },
        }


@router.put("/notifications/settings/{category}")
async def update_notification_settings(
    category: str,
    update: NotificationUpdate,
    database: Database = Depends(get_database),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    category = category.upper()
    if category == "FLOOR_ALERTS" or category not in CATEGORIES:
        raise HTTPException(404, "Unknown notification category")
    async with database.session() as session:
        rows = await get_notification_settings(session, settings)
        row = rows[category]
        data = update.model_dump(exclude_unset=True)
        if "timeframes" in data:
            invalid = set(data["timeframes"]) - set(FLOOR_TIMEFRAMES)
            if invalid:
                raise HTTPException(422, f"invalid timeframes: {sorted(invalid)}")
        if "stages" in data:
            invalid = set(data["stages"]) - set(ALERT_STAGES)
            if invalid:
                raise HTTPException(422, f"invalid stages: {sorted(invalid)}")
        for key, value in data.items():
            setattr(row, key, value)
        await session.flush()
        return notification_dict(row)


__all__ = ["router"]
