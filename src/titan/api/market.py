from datetime import datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.api.deps import get_database, get_toobit
from titan.db.models import Contract, DataQualityReport, MarketTicker
from titan.db.session import Database
from titan.domain.enums import AssetTier
from titan.exchange.toobit.client import ToobitPublicClient
from titan.modules.market_data.collector import recent_candles, sync_candles
from titan.modules.universe.market_snapshot import capture_market_snapshot
from titan.modules.universe.service import sync_universe

router = APIRouter(prefix="/market", tags=["market"])


def json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def contract_dict(contract: Contract) -> dict[str, Any]:
    return {
        "id": contract.id,
        "symbol": contract.symbol,
        "internal_symbol": contract.internal_symbol,
        "base_asset": contract.base_asset,
        "quote_asset": contract.quote_asset,
        "settle_asset": contract.settle_asset,
        "contract_type": contract.contract_type,
        "trading_status": contract.trading_status,
        "is_active": contract.is_active,
        "asset_class": contract.asset_class,
        "is_crypto": contract.is_crypto,
        "tier": contract.tier,
        "tick_size": json_value(contract.tick_size),
        "step_size": json_value(contract.step_size),
        "min_quantity": json_value(contract.min_quantity),
        "contract_size": json_value(contract.contract_size),
        "max_leverage": json_value(contract.max_leverage),
        "asset_score": json_value(contract.asset_score),
        "rank": contract.rank,
        "data_quality_score": json_value(contract.data_quality_score),
        "selection_reason": contract.selection_reason,
        "exclusion_reason": contract.exclusion_reason,
        "last_seen_at": json_value(contract.last_seen_at),
    }


async def latest_ticker(session: AsyncSession, contract_id: int) -> MarketTicker | None:
    return await session.scalar(
        select(MarketTicker)
        .where(MarketTicker.contract_id == contract_id)
        .order_by(MarketTicker.observed_at.desc())
        .limit(1)
    )


@router.get("/universe")
async def universe(
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    tier: AssetTier | None = None,
    active: bool | None = None,
    search: str | None = Query(None, max_length=50),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    conditions = []
    if tier:
        conditions.append(Contract.tier == tier)
    if active is not None:
        conditions.append(Contract.is_active.is_(active))
    if search:
        conditions.append(Contract.symbol.ilike(f"%{search.upper()}%"))
    async with database.session() as session:
        total = await session.scalar(select(func.count()).select_from(Contract).where(*conditions))
        contracts = (
            await session.scalars(
                select(Contract)
                .where(*conditions)
                .order_by(Contract.asset_score.desc().nullslast(), Contract.symbol)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
        items = []
        for contract in contracts:
            ticker = await latest_ticker(session, contract.id)
            items.append(
                {
                    **contract_dict(contract),
                    "market": None
                    if ticker is None
                    else {
                        "observed_at": json_value(ticker.observed_at),
                        "last_price": json_value(ticker.last_price),
                        "mark_price": json_value(ticker.mark_price),
                        "quote_volume_24h": json_value(ticker.quote_volume_24h),
                        "price_change_percent": json_value(ticker.price_change_percent),
                        "spread_bps": json_value(ticker.spread_bps),
                        "funding_rate": json_value(ticker.funding_rate),
                        "open_interest": json_value(ticker.open_interest),
                        "is_stale": ticker.is_stale,
                        "quality_flags": ticker.quality_flags,
                    },
                }
            )
    return {
        "page": page,
        "page_size": page_size,
        "total": total or 0,
        "items": items,
    }


@router.get("/assets")
async def assets(
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    tier: AssetTier | None = None,
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    return await universe(
        page=page, page_size=page_size, tier=tier, active=None, search=None, database=database
    )


@router.get("/top50")
async def top50(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        rows = (
            await session.scalars(
                select(Contract)
                .where(
                    Contract.tier == AssetTier.CORE,
                    Contract.is_active.is_(True),
                    Contract.is_crypto.is_(True),
                )
                .order_by(Contract.rank.asc().nullslast(), Contract.asset_score.desc().nullslast())
                .limit(50)
            )
        ).all()
        return {"count": len(rows), "items": [contract_dict(row) for row in rows]}


@router.get("/watchlist")
async def watchlist(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        rows = (
            await session.scalars(
                select(Contract)
                .where(
                    Contract.tier == AssetTier.WATCHLIST,
                    Contract.is_active.is_(True),
                    Contract.is_crypto.is_(True),
                )
                .order_by(Contract.asset_score.desc().nullslast())
                .limit(30)
            )
        ).all()
        return {"count": len(rows), "items": [contract_dict(row) for row in rows]}


@router.get("/assets/{symbol}")
async def asset_detail(symbol: str, database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        contract = await session.scalar(select(Contract).where(Contract.symbol == symbol.upper()))
        if contract is None:
            raise HTTPException(404, "Contract not found")
        ticker = await latest_ticker(session, contract.id)
        quality = await session.scalar(
            select(DataQualityReport)
            .where(DataQualityReport.contract_id == contract.id)
            .order_by(DataQualityReport.observed_at.desc())
            .limit(1)
        )
        return {
            **contract_dict(contract),
            "market": None
            if ticker is None
            else {
                "observed_at": json_value(ticker.observed_at),
                "last_price": json_value(ticker.last_price),
                "mark_price": json_value(ticker.mark_price),
                "index_price": json_value(ticker.index_price),
                "volume_24h": json_value(ticker.volume_24h),
                "quote_volume_24h": json_value(ticker.quote_volume_24h),
                "funding_rate": json_value(ticker.funding_rate),
                "open_interest": json_value(ticker.open_interest),
                "spread_bps": json_value(ticker.spread_bps),
                "quality_flags": ticker.quality_flags,
                "is_stale": ticker.is_stale,
            },
            "data_quality": None
            if quality is None
            else {
                "timeframe": quality.timeframe,
                "score": json_value(quality.score),
                "status": quality.status,
                "checks": quality.checks,
                "observed_at": json_value(quality.observed_at),
            },
        }


@router.get("/candles/{symbol}")
async def candles(
    symbol: str,
    timeframe: str = Query("1h", pattern="^(1m|3m|5m|15m|30m|1h|4h|1d)$"),
    limit: int = Query(500, ge=10, le=5000),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    async with database.session() as session:
        contract = await session.scalar(select(Contract).where(Contract.symbol == symbol.upper()))
        if contract is None:
            raise HTTPException(404, "Contract not found")
        rows = await recent_candles(session, contract.id, timeframe, limit=limit)
        return {
            "symbol": contract.symbol,
            "timeframe": timeframe,
            "count": len(rows),
            "candles": [
                {
                    "open_time": row.open_time.isoformat(),
                    "close_time": row.close_time.isoformat(),
                    "open": json_value(row.open),
                    "high": json_value(row.high),
                    "low": json_value(row.low),
                    "close": json_value(row.close),
                    "volume": json_value(row.volume),
                    "quote_volume": json_value(row.quote_volume),
                    "is_closed": row.is_closed,
                }
                for row in rows
            ],
        }


class UniverseScanRequest(BaseModel):
    include_open_interest: bool = True


@router.post("/universe/scan")
async def scan_universe(
    request: UniverseScanRequest,
    database: Database = Depends(get_database),
    client: ToobitPublicClient = Depends(get_toobit),
) -> dict[str, Any]:
    async with database.session() as session:
        exchange_info = await client.exchange_info()
        server_time = await client.server_time()
        result = await sync_universe(
            session,
            exchange_info,
            observed_at=server_time,
            rest_url=client.base_url,
            websocket_url=client.settings.toobit_ws_url,
        )
        snapshot = await capture_market_snapshot(
            session,
            client,
            observed_at=server_time,
            include_open_interest=request.include_open_interest,
        )
        return {"universe": result.model_dump(mode="json"), "snapshot": snapshot}


class CandleSyncRequest(BaseModel):
    symbol: str = Field(min_length=3, max_length=80)
    timeframe: str = Field(pattern="^(1m|3m|5m|15m|30m|1h|4h|1d)$")
    target_bars: int = Field(default=1500, ge=50, le=5000)


@router.post("/candles/sync")
async def sync_symbol_candles(
    request: CandleSyncRequest,
    database: Database = Depends(get_database),
    client: ToobitPublicClient = Depends(get_toobit),
) -> dict[str, Any]:
    async with database.session() as session:
        contract = await session.scalar(select(Contract).where(Contract.symbol == request.symbol.upper()))
        if contract is None:
            raise HTTPException(404, "Contract not found; run universe scan first")
        if not contract.is_active:
            raise HTTPException(409, "Inactive contracts cannot enter the analysis pipeline")
        result = await sync_candles(
            session, client, contract, request.timeframe, target_bars=request.target_bars
        )
        validation: Any = result["validation"]
        return {**result, "validation": validation.as_dict()}


@router.get("/intelligence/{symbol}")
async def contract_intelligence(
    symbol: str,
    timeframes: str = Query("15m,1h,4h,1d"),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    from titan.modules.intelligence.features import analyze_contract_intelligence

    selected = tuple(item.strip() for item in timeframes.split(",") if item.strip())
    invalid = set(selected) - {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"}
    if invalid:
        raise HTTPException(422, f"Unsupported timeframes: {sorted(invalid)}")
    async with database.session() as session:
        contract = await session.scalar(select(Contract).where(Contract.symbol == symbol.upper()))
        if contract is None:
            raise HTTPException(404, "Contract not found; run universe scan first")
        return await analyze_contract_intelligence(session, contract, timeframes=selected, persist=True)
