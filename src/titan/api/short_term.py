from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select

from titan.api.deps import get_database, get_settings
from titan.core.config import Settings
from titan.db.models import Contract, ShortTermSignal
from titan.db.session import Database
from titan.modules.dayhunt.service import day_hunt_settings_dict, get_day_hunt_settings
from titan.modules.short_term.service import (
    get_short_term_settings,
    short_term_settings_dict,
    signal_dict,
)
from titan.modules.sniper.live import SHORT_TERM_TIMEFRAMES

router = APIRouter(tags=["short-term"])


class ShortTermSettingsUpdate(BaseModel):
    enabled: bool | None = None
    min_score: float | None = Field(default=None, ge=0, le=100)
    min_risk_reward: float | None = Field(default=None, gt=0, le=10)
    timeframes: list[str] | None = None
    cooldown_minutes: int | None = Field(default=None, ge=0, le=1440)
    max_signals_per_scan: int | None = Field(default=None, ge=1, le=200)
    max_spread_bps: float | None = Field(default=None, gt=0, le=1000)
    min_quote_volume_24h: float | None = Field(default=None, ge=0)

    @field_validator("timeframes")
    @classmethod
    def valid_timeframes(cls, value: list[str] | None) -> list[str] | None:
        if value is not None:
            invalid = set(value) - set(SHORT_TERM_TIMEFRAMES)
            if invalid or not value:
                raise ValueError(f"invalid/empty timeframes: {sorted(invalid)}")
        return value


class DayHuntSettingsUpdate(BaseModel):
    enabled: bool | None = None
    min_quote_volume_24h: float | None = Field(default=None, ge=0)
    cooldown_minutes: int | None = Field(default=None, ge=0, le=10080)
    max_signals_per_scan: int | None = Field(default=None, ge=1, le=50)


class ShortTermScanRequest(BaseModel):
    timeframes: list[str] | None = None

    @field_validator("timeframes")
    @classmethod
    def valid_timeframes(cls, value: list[str] | None) -> list[str] | None:
        if value is not None:
            invalid = set(value) - set(SHORT_TERM_TIMEFRAMES)
            if invalid or not value:
                raise ValueError(f"invalid/empty timeframes: {sorted(invalid)}")
        return value


@router.get("/short-term/settings")
async def short_term_settings(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        row = await get_short_term_settings(session)
        assert row is not None
        return short_term_settings_dict(row)


@router.put("/short-term/settings")
async def update_short_term_settings(
    update: ShortTermSettingsUpdate, database: Database = Depends(get_database)
) -> dict[str, Any]:
    data = update.model_dump(exclude_unset=True)
    async with database.session() as session:
        row = await get_short_term_settings(session)
        assert row is not None
        for key, value in data.items():
            setattr(row, key, value)
        await session.flush()
        return short_term_settings_dict(row)


@router.get("/day-hunt/settings")
async def day_hunt_settings(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        row = await get_day_hunt_settings(session)
        assert row is not None
        return day_hunt_settings_dict(row)


@router.put("/day-hunt/settings")
async def update_day_hunt_settings(
    update: DayHuntSettingsUpdate, database: Database = Depends(get_database)
) -> dict[str, Any]:
    data = update.model_dump(exclude_unset=True)
    async with database.session() as session:
        row = await get_day_hunt_settings(session)
        assert row is not None
        for key, value in data.items():
            setattr(row, key, value)
        await session.flush()
        return day_hunt_settings_dict(row)


@router.get("/short-term/signals")
async def short_term_signals(
    symbol: str | None = None,
    direction: str | None = None,
    timeframe: str | None = None,
    status: str | None = None,
    setup: str | None = None,
    min_score: float = Query(0, ge=0, le=100),
    active_only: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    database: Database = Depends(get_database),
) -> dict[str, Any]:
    conditions = [ShortTermSignal.score >= min_score]
    if direction:
        conditions.append(ShortTermSignal.direction == direction.upper())
    if timeframe:
        conditions.append(ShortTermSignal.timeframe == timeframe)
    if status:
        conditions.append(ShortTermSignal.status == status.upper())
    if setup:
        conditions.append(ShortTermSignal.setup == setup.upper())
    if active_only:
        conditions.append(ShortTermSignal.status.in_(["NEW", "ACTIVE", "TP1_HIT", "TP2_HIT"]))
    async with database.session() as session:
        query = select(ShortTermSignal, Contract).join(Contract, Contract.id == ShortTermSignal.contract_id)
        if symbol:
            conditions.append(Contract.symbol == symbol.upper())
        total = await session.scalar(
            select(func.count()).select_from(ShortTermSignal).join(Contract).where(*conditions)
        )
        rows = (
            await session.execute(
                query.where(*conditions)
                .order_by(ShortTermSignal.signal_time.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
    return {
        "page": page,
        "page_size": page_size,
        "total": total or 0,
        "items": [signal_dict(row, contract) for row, contract in rows],
    }


@router.get("/short-term/signals/{signal_id}")
async def short_term_signal_detail(
    signal_id: str, database: Database = Depends(get_database)
) -> dict[str, Any]:
    async with database.session() as session:
        row = await session.get(ShortTermSignal, signal_id)
        if row is None:
            raise HTTPException(404, "Short-term signal not found")
        contract = await session.get(Contract, row.contract_id)
        return signal_dict(row, contract)


@router.post("/short-term/scan")
async def scan_short_term(
    request: ShortTermScanRequest | None = None,
    database: Database = Depends(get_database),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    from titan.workers.jobs import run_short_term_signals

    return await run_short_term_signals(
        database,
        settings,
        timeframes=tuple(request.timeframes) if request and request.timeframes else None,
    )


@router.get("/short-term/summary")
async def short_term_summary(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        status_rows = await session.execute(
            select(ShortTermSignal.status, func.count()).group_by(ShortTermSignal.status)
        )
        direction_rows = await session.execute(
            select(ShortTermSignal.direction, func.count())
            .where(ShortTermSignal.status.in_(["NEW", "ACTIVE", "TP1_HIT", "TP2_HIT"]))
            .group_by(ShortTermSignal.direction)
        )
        latest = await session.scalar(select(func.max(ShortTermSignal.signal_time)))
        settings_row = await get_short_term_settings(session)
        assert settings_row is not None
    return {
        "by_status": {status: count for status, count in status_rows},
        "active_by_direction": {direction: count for direction, count in direction_rows},
        "latest_signal_time": latest.isoformat() if latest else None,
        "settings": short_term_settings_dict(settings_row),
        "independent_engine": True,
        "validated_strategy_assignments_required": False,
    }


__all__ = ["router"]
