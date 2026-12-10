"""Lookback-safe, batched retention for high-volume market and telemetry tables.

Every cutoff is strictly above the maximum lookback verified across ``src/``:
- Max bar-count lookback: 1,500 closed bars (``intelligence/features.py``, ``short_term``).
  We keep BOTH a per-timeframe day floor AND the newest 2,200 closed bars per (contract, TF),
  plus any candle newer than an open paper trade / active signal start (minus 2 days).
- Intraday bars are NOT re-fetchable: Toobit REST kline history is shallow (measured
  2026-12-10: 1m ≈ 2.5d, 3m/5m ≈ 7-14d, 15m ≈ 30-60d, 30m ≈ 60-120d, 1h ≈ 120-240d,
  4h ≈ 500-730d; 12h/1d deep). Deleting them destroys irreplaceable research data for
  the Hunter validation battery (mission section 14), so intraday floors are sized to
  keep research depth: 1m/3m: 21d, 5m: 45d, 15m: 60d, 30m: 120d, 1h: 240d.
- ``1h``: 240d floor AND >= 2,200 closed bars (= 91.7d) — floor dominates.
- ``4h``: 270d floor AND >= 2,200 closed bars (= 366.7d) >> 250d (1,500-bar) feature lookback.
- ``1d``/``1w`` and ``atl_historical_candles`` and ``funding_history``: never pruned.
- ``market_tickers``: every reader is latest-only; 24h retention (was unbounded in practice).
- ``open_interest_history``: 7d >> 2d scoring lookback (anomalies use latest 2 points).
- Trade/signal/lifecycle/selection audit records are never pruned here.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.logging import get_logger
from titan.db.models import (
    ApiHealthLog,
    AssetRanking,
    AssetRotationHistory,
    AssetScore,
    DataQualityReport,
    HunterTickStat,
    JobRun,
    MarketAnomaly,
    MarketCandle,
    MarketCondition,
    MarketOverviewSnapshot,
    MarketRegime,
    MarketTicker,
    OpenInterestHistory,
    OrderBookSnapshot,
    PaperTrade,
    PortfolioRiskSnapshot,
    ShortTermSignal,
    ShortTermSignalSubscription,
    ShortTermSubscriptionEvent,
    Signal,
    SystemEvent,
    TelegramDelivery,
)
from titan.db.session import Database
from titan.modules.short_term.service import ACTIVE_STATUSES as ST_ACTIVE_STATUSES

ACTIVE_SIGNAL_STATUSES = ("NEW", "PENDING", "ACTIVE", "TP1_HIT", "TP2_HIT")

CANDLE_MIN_RETENTION_DAYS: dict[str, int] = {
    # Intraday floors keep Hunter research depth: Toobit cannot re-fetch these bars
    # (REST kline depth is measured shallow — see module docstring). Do not lower
    # without checking that the data is re-obtainable.
    "1m": 21,
    "3m": 21,
    "5m": 45,
    "15m": 60,
    "30m": 120,
    "1h": 240,
    "4h": 270,
}
DEFAULT_KEEP_CLOSED_BARS = 2_200
DEFAULT_BATCH_SIZE = 25_000


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    ticker_retention_hours: int = 24
    orderbook_retention_days: int = 3
    open_interest_retention_days: int = 7
    data_quality_retention_days: int = 7
    asset_scores_retention_days: int = 14
    asset_rankings_retention_days: int = 14
    market_regimes_retention_days: int = 14
    asset_rotation_retention_days: int = 90  # minimum_holding_hours = 6h
    job_runs_retention_days: int = 7
    api_health_retention_days: int = 7
    system_events_retention_days: int = 14
    system_events_error_retention_days: int = 30
    overview_snapshots_retention_days: int = 7
    market_conditions_retention_days: int = 14
    market_anomalies_retention_days: int = 14
    portfolio_risk_retention_days: int = 30
    telegram_terminal_retention_days: int = 30
    st_subscription_terminal_retention_days: int = 14
    # hunter_tick_stats: forward-only flow data (not re-fetchable) — keep research depth.
    tick_stats_retention_days: int = 21
    candle_keep_closed_bars: int = DEFAULT_KEEP_CLOSED_BARS
    batch_size: int = DEFAULT_BATCH_SIZE


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def protected_candle_since(session: AsyncSession) -> datetime | None:
    """Earliest timestamp still needed by open paper trades or active signals (minus 2 days)."""
    candidates = [
        await session.scalar(select(func.min(PaperTrade.entry_time)).where(PaperTrade.status == "OPEN")),
        await session.scalar(
            select(func.min(ShortTermSignal.signal_time)).where(
                ShortTermSignal.status.in_(ST_ACTIVE_STATUSES)
            )
        ),
        await session.scalar(
            select(func.min(Signal.created_at)).where(Signal.status.in_(ACTIVE_SIGNAL_STATUSES))
        ),
        await session.scalar(
            select(func.min(ShortTermSignal.data_timestamp))
            .join(
                ShortTermSignalSubscription,
                ShortTermSignalSubscription.signal_id == ShortTermSignal.id,
            )
            .where(
                (ShortTermSignalSubscription.decision == "AWAITING")
                | (
                    (ShortTermSignalSubscription.decision == "ENTERED")
                    & ShortTermSignalSubscription.monitor_status.in_(("ENTERED", "TP1_HIT", "TP2_HIT"))
                )
            )
        ),
    ]
    present = [_aware(value) for value in candidates if value is not None]
    if not present:
        return None
    return min(present) - timedelta(days=2)


async def _delete_batched(
    session: AsyncSession,
    model: type[Any],
    condition: Any,
    *,
    batch_size: int,
    commit_per_batch: bool = True,
) -> int:
    total = 0
    pk_cols = list(model.__table__.primary_key.columns)
    if not pk_cols:
        raise ValueError(f"batched delete requires a primary key on {model.__tablename__}")
    while True:
        subquery = select(*pk_cols).where(condition).limit(batch_size)
        matcher = pk_cols[0].in_(subquery) if len(pk_cols) == 1 else tuple_(*pk_cols).in_(subquery)
        result = await session.execute(
            delete(model).where(matcher).execution_options(synchronize_session=False)
        )
        count = getattr(result, "rowcount", 0) or 0
        total += count
        if commit_per_batch:
            await session.commit()
        else:
            await session.flush()
        if count < batch_size:
            return total


async def _candle_cutoffs(
    session: AsyncSession, *, timeframe: str, keep_closed_bars: int
) -> list[tuple[int, datetime]]:
    if session.get_bind().dialect.name == "postgresql":
        rows = (
            await session.execute(
                text(
                    """
                    SELECT s.contract_id, c.cutoff_open_time
                    FROM (
                        SELECT DISTINCT contract_id FROM market_candles WHERE timeframe = :tf
                    ) s
                    CROSS JOIN LATERAL (
                        SELECT mc.open_time AS cutoff_open_time
                        FROM market_candles mc
                        WHERE mc.contract_id = s.contract_id
                          AND mc.timeframe = :tf
                          AND mc.is_closed = true
                        ORDER BY mc.open_time DESC
                        OFFSET :bar_offset LIMIT 1
                    ) c
                    """
                ),
                {"tf": timeframe, "bar_offset": max(keep_closed_bars - 1, 0)},
            )
        ).all()
        return [(int(row[0]), _aware(row[1])) for row in rows]

    contract_ids = (
        await session.scalars(
            select(MarketCandle.contract_id).where(MarketCandle.timeframe == timeframe).distinct()
        )
    ).all()
    cutoffs: list[tuple[int, datetime]] = []
    for contract_id in contract_ids:
        cutoff = await session.scalar(
            select(MarketCandle.open_time)
            .where(
                MarketCandle.contract_id == contract_id,
                MarketCandle.timeframe == timeframe,
                MarketCandle.is_closed.is_(True),
            )
            .order_by(MarketCandle.open_time.desc())
            .offset(max(keep_closed_bars - 1, 0))
            .limit(1)
        )
        if cutoff is not None:
            cutoffs.append((int(contract_id), _aware(cutoff)))
    return cutoffs


async def _prune_candles_pg(
    session: AsyncSession,
    *,
    timeframe: str,
    cutoffs: list[tuple[int, datetime]],
    batch_size: int,
) -> int:
    if not cutoffs:
        return 0
    # Inline VALUES join instead of a session-local TEMP TABLE. After ``commit()`` the pool may
    # hand out a *different* connection, where a TEMP TABLE is invisible, and the mandatory
    # cleanup in ``finally`` then ran on an aborted transaction and masked the real error
    # (production retention failures on 2026-12-06/07 were this exact chain). Both column
    # positions are cast explicitly because untyped ``text()`` params arrive as text.
    values_sql = ", ".join(
        f"(CAST(:cid_{i} AS bigint), CAST(:cut_{i} AS timestamptz))" for i in range(len(cutoffs))
    )
    params: dict[str, Any] = {"tf": timeframe, "batch_size": batch_size}
    for i, (cid, cutoff) in enumerate(cutoffs):
        params[f"cid_{i}"] = cid
        params[f"cut_{i}"] = cutoff
    try:
        total = 0
        while True:
            result = await session.execute(
                text(
                    f"""
                    DELETE FROM market_candles mc
                    WHERE mc.id IN (
                        SELECT mc2.id
                        FROM market_candles mc2
                        JOIN (VALUES {values_sql}) AS c(contract_id, cutoff)
                            ON c.contract_id = mc2.contract_id
                        WHERE mc2.timeframe = :tf
                          AND mc2.open_time < c.cutoff
                        LIMIT :batch_size
                    )
                    """
                ),
                params,
            )
            count = getattr(result, "rowcount", 0) or 0
            total += count
            await session.commit()
            if count < batch_size:
                return total
    finally:
        # The loop leaves no temp objects behind; only guarantee the pool never sees a
        # failed transaction. Any in-flight exception propagates unchanged.
        if session.in_transaction():
            await session.rollback()


async def _prune_candles(
    database: Database, now: datetime, policy: RetentionPolicy
) -> tuple[int, dict[str, Any]]:
    async with database.session() as session:
        protect_since = await protected_candle_since(session)

    total = 0
    by_tf: dict[str, int] = {}
    is_pg = not database.engine.url.get_backend_name().startswith("sqlite")
    for timeframe, days in CANDLE_MIN_RETENTION_DAYS.items():
        time_upper_bound = now - timedelta(days=days)
        if protect_since is not None:
            time_upper_bound = min(time_upper_bound, protect_since)
        async with database.session() as session:
            raw_cutoffs = await _candle_cutoffs(
                session, timeframe=timeframe, keep_closed_bars=policy.candle_keep_closed_bars
            )
            # min() keeps the MORE conservative boundary: both >= day floor AND >= keep_closed_bars.
            if is_pg:
                effective = [(cid, min(bar_cutoff, time_upper_bound)) for cid, bar_cutoff in raw_cutoffs]
                deleted = await _prune_candles_pg(
                    session,
                    timeframe=timeframe,
                    cutoffs=effective,
                    batch_size=policy.batch_size,
                )
            else:
                deleted = 0
                for cid, bar_cutoff in raw_cutoffs:
                    cutoff = min(bar_cutoff, time_upper_bound)
                    deleted += await _delete_batched(
                        session,
                        MarketCandle,
                        (MarketCandle.contract_id == cid)
                        & (MarketCandle.timeframe == timeframe)
                        & (MarketCandle.open_time < cutoff),
                        batch_size=policy.batch_size,
                    )
            by_tf[timeframe] = deleted
            total += deleted
    return total, {
        "by_timeframe": by_tf,
        "protected_since": protect_since.isoformat() if protect_since else None,
        "keep_closed_bars": policy.candle_keep_closed_bars,
    }


async def apply_retention(
    database: Database,
    *,
    now: datetime | None = None,
    ticker_retention_days: int | None = None,
    orderbook_retention_days: int | None = None,
    policy: RetentionPolicy | None = None,
) -> dict[str, Any]:
    """Prune expired reproducible telemetry/candles in bounded, committed batches.

    ``ticker_retention_days`` / ``orderbook_retention_days`` remain accepted for CLI compatibility.
    """
    log = get_logger("retention")
    now = _aware(now or datetime.now(tz=UTC))
    base = policy or RetentionPolicy()
    if ticker_retention_days is not None or orderbook_retention_days is not None:
        overrides: dict[str, int] = {}
        if ticker_retention_days is not None:
            overrides["ticker_retention_hours"] = ticker_retention_days * 24
        if orderbook_retention_days is not None:
            overrides["orderbook_retention_days"] = orderbook_retention_days
        base = RetentionPolicy(**{**{k: getattr(base, k) for k in base.__slots__}, **overrides})

    deleted: dict[str, Any] = {"candles": 0}
    cutoffs: dict[str, str] = {}

    # 1) Time-bounded operational tables (each batch commits independently).
    time_specs: list[tuple[str, type[Any], Any, datetime]] = [
        (
            "tickers",
            MarketTicker,
            MarketTicker.observed_at < now - timedelta(hours=base.ticker_retention_hours),
            now - timedelta(hours=base.ticker_retention_hours),
        ),
        (
            "orderbooks",
            OrderBookSnapshot,
            OrderBookSnapshot.observed_at < now - timedelta(days=base.orderbook_retention_days),
            now - timedelta(days=base.orderbook_retention_days),
        ),
        (
            "open_interest",
            OpenInterestHistory,
            OpenInterestHistory.observed_at < now - timedelta(days=base.open_interest_retention_days),
            now - timedelta(days=base.open_interest_retention_days),
        ),
        (
            "data_quality",
            DataQualityReport,
            DataQualityReport.observed_at < now - timedelta(days=base.data_quality_retention_days),
            now - timedelta(days=base.data_quality_retention_days),
        ),
        (
            "asset_scores",
            AssetScore,
            AssetScore.observed_at < now - timedelta(days=base.asset_scores_retention_days),
            now - timedelta(days=base.asset_scores_retention_days),
        ),
        (
            "asset_rankings",
            AssetRanking,
            AssetRanking.observed_at < now - timedelta(days=base.asset_rankings_retention_days),
            now - timedelta(days=base.asset_rankings_retention_days),
        ),
        (
            "market_regimes",
            MarketRegime,
            MarketRegime.observed_at < now - timedelta(days=base.market_regimes_retention_days),
            now - timedelta(days=base.market_regimes_retention_days),
        ),
        (
            "asset_rotations",
            AssetRotationHistory,
            AssetRotationHistory.observed_at < now - timedelta(days=base.asset_rotation_retention_days),
            now - timedelta(days=base.asset_rotation_retention_days),
        ),
        (
            "job_runs",
            JobRun,
            (JobRun.started_at < now - timedelta(days=base.job_runs_retention_days))
            & (JobRun.status != "RUNNING"),
            now - timedelta(days=base.job_runs_retention_days),
        ),
        (
            "api_health",
            ApiHealthLog,
            ApiHealthLog.observed_at < now - timedelta(days=base.api_health_retention_days),
            now - timedelta(days=base.api_health_retention_days),
        ),
        (
            "system_events",
            SystemEvent,
            (SystemEvent.observed_at < now - timedelta(days=base.system_events_retention_days))
            & ~(
                SystemEvent.level.in_(["ERROR", "CRITICAL"])
                & (SystemEvent.observed_at >= now - timedelta(days=base.system_events_error_retention_days))
            ),
            now - timedelta(days=base.system_events_retention_days),
        ),
        (
            "overview_snapshots",
            MarketOverviewSnapshot,
            MarketOverviewSnapshot.observed_at < now - timedelta(days=base.overview_snapshots_retention_days),
            now - timedelta(days=base.overview_snapshots_retention_days),
        ),
        (
            "market_conditions",
            MarketCondition,
            MarketCondition.observed_at < now - timedelta(days=base.market_conditions_retention_days),
            now - timedelta(days=base.market_conditions_retention_days),
        ),
        (
            "market_anomalies",
            MarketAnomaly,
            MarketAnomaly.observed_at < now - timedelta(days=base.market_anomalies_retention_days),
            now - timedelta(days=base.market_anomalies_retention_days),
        ),
        (
            "portfolio_risk",
            PortfolioRiskSnapshot,
            PortfolioRiskSnapshot.observed_at < now - timedelta(days=base.portfolio_risk_retention_days),
            now - timedelta(days=base.portfolio_risk_retention_days),
        ),
        (
            "hunter_tick_stats",
            HunterTickStat,
            HunterTickStat.bucket_time < now - timedelta(days=base.tick_stats_retention_days),
            now - timedelta(days=base.tick_stats_retention_days),
        ),
        (
            "telegram_terminal",
            TelegramDelivery,
            (TelegramDelivery.created_at < now - timedelta(days=base.telegram_terminal_retention_days))
            & (TelegramDelivery.status.in_(["SENT", "CANCELLED"])),
            now - timedelta(days=base.telegram_terminal_retention_days),
        ),
        (
            "st_subscription_events",
            ShortTermSubscriptionEvent,
            (
                ShortTermSubscriptionEvent.created_at
                < now - timedelta(days=base.st_subscription_terminal_retention_days)
            )
            & (ShortTermSubscriptionEvent.dispatch_status.in_(["DISPATCHED", "SUPPRESSED"])),
            now - timedelta(days=base.st_subscription_terminal_retention_days),
        ),
        (
            "st_subscriptions_terminal",
            ShortTermSignalSubscription,
            (
                ShortTermSignalSubscription.updated_at
                < now - timedelta(days=base.st_subscription_terminal_retention_days)
            )
            & (
                ShortTermSignalSubscription.decision.in_(["SKIPPED", "EXPIRED_TIMEOUT", "TOO_LATE"])
                | ShortTermSignalSubscription.monitor_status.in_(["STOPPED", "TP3_HIT", "TIME_STOP"])
            ),
            now - timedelta(days=base.st_subscription_terminal_retention_days),
        ),
    ]

    for name, model, condition, cutoff in time_specs:
        cutoffs[name] = cutoff.isoformat()
        async with database.session() as session:
            deleted[name] = await _delete_batched(session, model, condition, batch_size=base.batch_size)

    # 2) Lookback-safe candle pruning (1d/1w/ATL/funding untouched).
    candle_count, candle_meta = await _prune_candles(database, now, base)
    deleted["candles"] = candle_count
    deleted["candle_details"] = candle_meta

    async with database.session() as session:
        session.add(
            SystemEvent(
                level="INFO",
                component="retention",
                event_type="RETENTION_APPLIED",
                message=(
                    "Lookback-safe retention applied in bounded batches; "
                    "1d/ATL/funding history and active-trade windows preserved"
                ),
                details={"deleted": deleted, "cutoffs": cutoffs},
            )
        )
    log.info("retention_applied", deleted=deleted)
    return deleted


__all__ = [
    "CANDLE_MIN_RETENTION_DAYS",
    "DEFAULT_KEEP_CLOSED_BARS",
    "RetentionPolicy",
    "apply_retention",
    "protected_candle_since",
]
