from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select

from titan.api.deps import get_database, get_settings, get_toobit
from titan.core.config import Settings
from titan.db.models import (
    Contract,
    FloorAlert,
    FloorAlertEvent,
    FloorEvaluationRun,
    FloorLevel,
    MarketAnomaly,
    MarketTicker,
)
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient
from titan.modules.floors.config import (
    ALERT_STAGES,
    FLOOR_TIMEFRAMES,
    FLOOR_TYPES,
    PRESETS,
    get_floor_settings,
    get_preset,
    settings_as_dict,
)
from titan.modules.floors.evaluation import evaluate_and_persist
from titan.modules.floors.service import (
    apply_floor_preset,
    load_validated_frame,
    scan_market_floors,
)
from titan.modules.notifications.telegram import (
    CATEGORIES,
    get_notification_settings,
    notification_dict,
)

router = APIRouter(tags=["floors", "monitoring", "notifications"])


def _json(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _alert_dict(row: FloorAlert, contract: Contract) -> dict[str, Any]:
    return {
        "id": row.id,
        "symbol": contract.symbol,
        "asset_class": contract.asset_class,
        "timeframe": row.timeframe,
        "floor_type": row.floor_type,
        "stage": row.stage,
        "status": row.status,
        "score": _json(row.score),
        "price": _json(row.price),
        "floor_low": _json(row.floor_low),
        "floor_high": _json(row.floor_high),
        "distance_percent": _json(row.distance_percent),
        "touches": row.touches,
        "reaction_percent": _json(row.reaction_percent),
        "volume_state": row.volume_state,
        "momentum_state": row.momentum_state,
        "confirming_timeframes": row.confirming_timeframes,
        "reasons": row.reasons,
        "details": row.details,
        "first_seen_at": _json(row.first_seen_at),
        "last_updated_at": _json(row.last_updated_at),
        "expires_at": _json(row.expires_at),
        "notified_at": _json(row.notified_at),
    }


def _level_dict(row: FloorLevel, contract: Contract) -> dict[str, Any]:
    return {
        "id": row.id,
        "symbol": contract.symbol,
        "timeframe": row.timeframe,
        "floor_type": row.floor_type,
        "status": row.status,
        "price_low": _json(row.price_low),
        "price_high": _json(row.price_high),
        "reference_price": _json(row.reference_price),
        "score": _json(row.strength_score),
        "touches": row.touches,
        "reaction_percent": _json(row.reaction_percent),
        "components": row.components,
        "origin_time": _json(row.origin_time),
        "confirmed_at": _json(row.confirmed_at),
        "first_seen_at": _json(row.first_seen_at),
        "last_seen_at": _json(row.last_seen_at),
        "expires_at": _json(row.expires_at),
        "details": row.details,
    }


class FloorSettingsUpdate(BaseModel):
    profile: str | None = None
    min_score: float | None = Field(default=None, ge=0, le=100)
    max_distance_percent: float | None = Field(default=None, gt=0, le=20)
    min_confirmations: int | None = Field(default=None, ge=1, le=8)
    min_alert_interval_seconds: int | None = Field(default=None, ge=0, le=86_400)
    timeframes: list[str] | None = None
    floor_types: list[str] | None = None
    stages: list[str] | None = None
    is_active: bool | None = None

    @field_validator("timeframes")
    @classmethod
    def valid_timeframes(cls, value: list[str] | None) -> list[str] | None:
        if value is not None:
            invalid = set(value) - set(FLOOR_TIMEFRAMES)
            if invalid or not value:
                raise ValueError(f"invalid/empty timeframes: {sorted(invalid)}")
        return value

    @field_validator("floor_types")
    @classmethod
    def valid_floor_types(cls, value: list[str] | None) -> list[str] | None:
        if value is not None:
            invalid = set(value) - set(FLOOR_TYPES)
            if invalid or not value:
                raise ValueError(f"invalid/empty floor types: {sorted(invalid)}")
        return value

    @field_validator("stages")
    @classmethod
    def valid_stages(cls, value: list[str] | None) -> list[str] | None:
        if value is not None:
            invalid = set(value) - set(ALERT_STAGES)
            if invalid or not value:
                raise ValueError(f"invalid/empty stages: {sorted(invalid)}")
        return value


class NotificationUpdate(BaseModel):
    enabled: bool | None = None
    sensitivity: str | None = None
    min_score: float | None = Field(default=None, ge=0, le=100)
    timeframes: list[str] | None = None
    stages: list[str] | None = None
    chat_ids: list[int] | None = None


@router.get("/floors/presets")
async def floor_presets() -> dict[str, Any]:
    return {"presets": {name: preset.as_dict() for name, preset in PRESETS.items()}}


@router.get("/floors/settings")
async def floor_settings(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        row = await get_floor_settings(session)
        assert row is not None
        return settings_as_dict(row)


@router.put("/floors/settings")
async def update_floor_settings(
    update: FloorSettingsUpdate, database: Database = Depends(get_database)
) -> dict[str, Any]:
    data = update.model_dump(exclude_unset=True)
    profile = data.pop("profile", None)
    async with database.session() as session:
        current = await get_floor_settings(session)
        assert current is not None
        if profile and profile.upper() in PRESETS:
            preset = get_preset(profile)
            manual = data or None
            row = await apply_floor_preset(session, preset, manual=manual)
        else:
            if profile not in (None, "CUSTOM"):
                raise HTTPException(422, "profile must be SENSITIVE, BALANCED, STRICT or CUSTOM")
            manual = {**data, "profile": "CUSTOM"} if data else {}
            if manual:
                for key, value in manual.items():
                    setattr(current, key, value)
                await session.flush()
            row = current
        if row.min_confirmations > len(row.timeframes or []):
            raise HTTPException(422, "min_confirmations cannot exceed selected timeframes")
        return settings_as_dict(row)


@router.post("/floors/settings/preset/{name}")
async def set_floor_preset(name: str, database: Database = Depends(get_database)) -> dict[str, Any]:
    try:
        preset = get_preset(name)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    async with database.session() as session:
        return settings_as_dict(await apply_floor_preset(session, preset))


@router.get("/floors/levels")
async def floor_levels(
    symbol: str | None = None,
    timeframe: str | None = None,
    floor_type: str | None = None,
    min_score: float = Query(0, ge=0, le=100),
    active_only: bool = True,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    conditions = [FloorLevel.strength_score >= min_score]
    if active_only:
        conditions.append(FloorLevel.is_active.is_(True))
    if timeframe:
        conditions.append(FloorLevel.timeframe == timeframe)
    if floor_type:
        conditions.append(FloorLevel.floor_type == floor_type)
    async with database.session() as session:
        query = select(FloorLevel, Contract).join(Contract, Contract.id == FloorLevel.contract_id)
        if symbol:
            conditions.append(Contract.symbol == symbol.upper())
        total = await session.scalar(
            select(func.count()).select_from(FloorLevel).join(Contract).where(*conditions)
        )
        rows = (
            await session.execute(
                query.where(*conditions)
                .order_by(FloorLevel.strength_score.desc(), FloorLevel.last_seen_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
    return {
        "page": page,
        "page_size": page_size,
        "total": total or 0,
        "items": [_level_dict(level, contract) for level, contract in rows],
    }


@router.get("/floors/alerts")
async def floor_alerts(
    symbol: str | None = None,
    timeframe: str | None = None,
    floor_type: str | None = None,
    stage: str | None = None,
    status: str | None = None,
    min_score: float = Query(0, ge=0, le=100),
    active_only: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    conditions = [FloorAlert.score >= min_score]
    if timeframe:
        conditions.append(FloorAlert.timeframe == timeframe)
    if floor_type:
        conditions.append(FloorAlert.floor_type == floor_type)
    if stage:
        conditions.append(FloorAlert.stage == stage)
    if status:
        conditions.append(FloorAlert.status == status)
    if active_only:
        conditions.append(FloorAlert.status.in_(["NEW", "UPDATED", "CONFIRMED"]))
    async with database.session() as session:
        query = select(FloorAlert, Contract).join(Contract, Contract.id == FloorAlert.contract_id)
        if symbol:
            conditions.append(Contract.symbol == symbol.upper())
        total = await session.scalar(
            select(func.count()).select_from(FloorAlert).join(Contract).where(*conditions)
        )
        rows = (
            await session.execute(
                query.where(*conditions)
                .order_by(FloorAlert.last_updated_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
    return {
        "page": page,
        "page_size": page_size,
        "total": total or 0,
        "items": [_alert_dict(alert, contract) for alert, contract in rows],
    }


@router.get("/floors/alerts/{alert_id}")
async def floor_alert_detail(alert_id: int, database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        row = await session.get(FloorAlert, alert_id)
        if row is None:
            raise HTTPException(404, "Floor alert not found")
        contract = await session.get(Contract, row.contract_id)
        events = (
            await session.scalars(
                select(FloorAlertEvent)
                .where(FloorAlertEvent.alert_id == alert_id)
                .order_by(FloorAlertEvent.event_time)
            )
        ).all()
        assert contract is not None
        return {
            **_alert_dict(row, contract),
            "events": [
                {
                    "event_type": event.event_type,
                    "event_time": _json(event.event_time),
                    "price": _json(event.price),
                    "score": _json(event.score),
                    "details": event.details,
                }
                for event in events
            ],
        }


@router.post("/floors/alerts/{alert_id}/close")
async def close_floor_alert(alert_id: int, database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        row = await session.get(FloorAlert, alert_id)
        if row is None:
            raise HTTPException(404, "Floor alert not found")
        row.status = "CLOSED"
        row.last_updated_at = datetime.now(tz=UTC)
        await session.flush()
        return {"id": row.id, "status": row.status}


class FloorScanRequest(BaseModel):
    timeframes: list[str] = list(FLOOR_TIMEFRAMES)
    batch_size: int = Field(default=50, ge=1, le=1000)
    after_id: int = Field(default=0, ge=0)

    @field_validator("timeframes")
    @classmethod
    def validate_scan_timeframes(cls, value: list[str]) -> list[str]:
        invalid = set(value) - set(FLOOR_TIMEFRAMES)
        if invalid or not value:
            raise ValueError(f"invalid/empty timeframes: {sorted(invalid)}")
        return value


@router.post("/floors/scan")
async def scan_floors(
    request: FloorScanRequest, database: Database = Depends(get_database)
) -> dict[str, Any]:
    return await scan_market_floors(
        database,
        timeframes=tuple(request.timeframes),
        batch_size=request.batch_size,
        after_id=request.after_id,
    )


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
    from titan.modules.floors.service import sync_shared_market_candles

    return await sync_shared_market_candles(
        database,
        client,
        settings,
        timeframes=tuple(request.timeframes),
        target_bars=request.target_bars,
    )


@router.get("/floors/evaluations")
async def floor_evaluations(
    symbol: str | None = None,
    timeframe: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    conditions = []
    if symbol:
        conditions.append(FloorEvaluationRun.symbol == symbol.upper())
    if timeframe:
        conditions.append(FloorEvaluationRun.timeframe == timeframe)
    async with database.session() as session:
        rows = (
            await session.scalars(
                select(FloorEvaluationRun)
                .where(*conditions)
                .order_by(FloorEvaluationRun.started_at.desc())
                .limit(limit)
            )
        ).all()
    return {
        "items": [
            {
                "id": row.id,
                "symbol": row.symbol,
                "timeframe": row.timeframe,
                "horizon_bars": row.horizon_bars,
                "started_at": _json(row.started_at),
                "metrics": row.metrics,
                "data_fingerprint": row.data_fingerprint,
            }
            for row in rows
        ]
    }


class EvaluationRequest(BaseModel):
    timeframe: str = "1h"
    horizon_bars: int = Field(default=12, ge=1, le=200)
    evaluation_bars: int = Field(default=180, ge=60, le=1000)
    preset: str = "BALANCED"


@router.post("/floors/evaluate/{symbol}")
async def evaluate_symbol_floors(
    symbol: str,
    request: EvaluationRequest,
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    if request.timeframe not in FLOOR_TIMEFRAMES:
        raise HTTPException(422, "unsupported timeframe")
    if request.preset.upper() not in PRESETS:
        raise HTTPException(422, "unknown preset")
    now = datetime.now(tz=UTC)
    async with database.session() as session:
        contract = await session.scalar(select(Contract).where(Contract.symbol == symbol.upper()))
        if contract is None:
            raise HTTPException(404, "Contract not found")
        frame, health = await load_validated_frame(
            session,
            contract,
            request.timeframe,
            now=now,
            limit=max(500, request.evaluation_bars + 150),
            min_bars=120,
        )
        if frame is None:
            raise HTTPException(409, {"message": "Insufficient valid shared candles", "health": health})
        row = await evaluate_and_persist(
            session,
            contract,
            frame,
            request.timeframe,
            horizon_bars=request.horizon_bars,
            evaluation_bars=request.evaluation_bars,
            preset=get_preset(request.preset),
            now=now,
        )
        return {"id": row.id, "symbol": row.symbol, "metrics": row.metrics}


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
        floor_counts = (
            select(
                FloorLevel.contract_id.label("contract_id"),
                func.count(FloorLevel.id).label("floors"),
                func.max(FloorLevel.strength_score).label("best_floor_score"),
            )
            .where(FloorLevel.is_active.is_(True))
            .group_by(FloorLevel.contract_id)
            .subquery()
        )
        alert_counts = (
            select(
                FloorAlert.contract_id.label("contract_id"),
                func.count(FloorAlert.id).label("alerts"),
            )
            .where(FloorAlert.status.in_(["NEW", "UPDATED", "CONFIRMED"]))
            .group_by(FloorAlert.contract_id)
            .subquery()
        )
        total = await session.scalar(select(func.count()).select_from(Contract).where(*conditions))
        result: Any = await session.execute(
            select(
                Contract,
                MarketTicker,
                floor_counts.c.floors,
                floor_counts.c.best_floor_score,
                alert_counts.c.alerts,
            )
            .outerjoin(latest, latest.c.contract_id == Contract.id)
            .outerjoin(
                MarketTicker,
                (MarketTicker.contract_id == Contract.id)
                & (MarketTicker.observed_at == latest.c.observed_at),
            )
            .outerjoin(floor_counts, floor_counts.c.contract_id == Contract.id)
            .outerjoin(alert_counts, alert_counts.c.contract_id == Contract.id)
            .where(*conditions)
            .order_by(Contract.symbol)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = result.all()
        items = []
        for contract, ticker, floors, best_score, alerts in rows:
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
                    "active_floors": floors or 0,
                    "best_floor_score": _json(best_score),
                    "active_alerts": alerts or 0,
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
        active_floors = await session.scalar(
            select(func.count()).select_from(FloorLevel).where(FloorLevel.is_active.is_(True))
        )
        stage_rows = await session.execute(
            select(FloorAlert.stage, func.count())
            .where(FloorAlert.status.in_(["NEW", "UPDATED", "CONFIRMED"]))
            .group_by(FloorAlert.stage)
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
        "active_floor_levels": active_floors or 0,
        "active_alerts_by_stage": {stage: count for stage, count in stage_rows},
        "anomalies_today": recent_anomalies or 0,
        "note": "Floor monitoring is not limited by the deep-trading Core universe.",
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
            "categories": {name: notification_dict(rows[name]) for name in CATEGORIES},
        }


@router.put("/notifications/settings/{category}")
async def update_notification_settings(
    category: str,
    update: NotificationUpdate,
    database: Database = Depends(get_database),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    category = category.upper()
    if category not in CATEGORIES:
        raise HTTPException(404, f"Unknown notification category; choose from {CATEGORIES}")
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
