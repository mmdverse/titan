from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import func, select, text

from titan.api.deps import get_database, get_settings
from titan.core.config import Settings
from titan.db.models import ApiHealthLog, Contract, JobRun, Signal, StrategyDefinition, SystemEvent
from titan.db.session import Database

router = APIRouter(tags=["system"])


@router.get("/health")
async def health(
    database: Database = Depends(get_database), settings: Settings = Depends(get_settings)
) -> dict[str, Any]:
    database_ok = True
    try:
        async with database.session() as session:
            await session.execute(text("SELECT 1"))
    except Exception:
        database_ok = False
    return {
        "status": "ok" if database_ok else "degraded",
        "service": "titan-api",
        "version": "0.1.0",
        "mode": "signal-only",
        "database": "ok" if database_ok else "unavailable",
        "redis": "configured" if settings.redis_url else "not_configured",
        "timestamp": datetime.now(tz=UTC).isoformat(),
    }


@router.get("/system/status")
async def system_status(database: Database = Depends(get_database)) -> dict[str, Any]:
    async with database.session() as session:
        total_contracts = await session.scalar(select(func.count()).select_from(Contract))
        active_contracts = await session.scalar(
            select(func.count()).select_from(Contract).where(Contract.is_active.is_(True))
        )
        core_count = await session.scalar(
            select(func.count()).select_from(Contract).where(Contract.tier == "CORE")
        )
        watchlist_count = await session.scalar(
            select(func.count()).select_from(Contract).where(Contract.tier == "WATCHLIST")
        )
        active_signals = await session.scalar(
            select(func.count())
            .select_from(Signal)
            .where(Signal.status.in_(["PENDING", "ACTIVE", "TP1_HIT", "TP2_HIT"]))
        )
        production_strategies = await session.scalar(
            select(func.count())
            .select_from(StrategyDefinition)
            .where(StrategyDefinition.status == "PRODUCTION")
        )
        last_job = await session.scalar(select(JobRun).order_by(JobRun.started_at.desc()).limit(1))
        last_api = await session.scalar(
            select(ApiHealthLog).order_by(ApiHealthLog.observed_at.desc()).limit(1)
        )
        recent_errors = (
            await session.scalars(
                select(SystemEvent)
                .where(SystemEvent.level.in_(["ERROR", "CRITICAL"]))
                .order_by(SystemEvent.observed_at.desc())
                .limit(10)
            )
        ).all()
    return {
        "market": {
            "total_contracts": total_contracts or 0,
            "active_contracts": active_contracts or 0,
            "core_50": core_count or 0,
            "opportunity_watchlist": watchlist_count or 0,
        },
        "signals": {"active": active_signals or 0},
        "strategies": {"production": production_strategies or 0},
        "last_job": None
        if last_job is None
        else {
            "name": last_job.job_name,
            "status": last_job.status,
            "started_at": last_job.started_at.isoformat(),
            "duration_ms": last_job.duration_ms,
            "error": last_job.error,
        },
        "last_api_health": None
        if last_api is None
        else {
            "service": last_api.service,
            "healthy": last_api.healthy,
            "observed_at": last_api.observed_at.isoformat(),
            "error": last_api.error,
        },
        "recent_errors": [
            {
                "time": row.observed_at.isoformat(),
                "component": row.component,
                "event": row.event_type,
                "message": row.message,
            }
            for row in recent_errors
        ],
    }


@router.get("/system/jobs")
async def jobs(limit: int = 50, database: Database = Depends(get_database)) -> dict[str, Any]:
    limit = min(max(limit, 1), 200)
    async with database.session() as session:
        rows = (await session.scalars(select(JobRun).order_by(JobRun.started_at.desc()).limit(limit))).all()
    return {
        "items": [
            {
                "id": row.id,
                "name": row.job_name,
                "status": row.status,
                "started_at": row.started_at.isoformat(),
                "finished_at": row.finished_at.isoformat() if row.finished_at else None,
                "duration_ms": row.duration_ms,
                "cpu_seconds": float(row.cpu_seconds) if row.cpu_seconds is not None else None,
                "memory_mb": float(row.memory_mb) if row.memory_mb is not None else None,
                "retry_count": row.retry_count,
                "error": row.error,
            }
            for row in rows
        ]
    }
