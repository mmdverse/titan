"""Shared hot-path market queries.

PostgreSQL 17 has no native skip-scan for ``GROUP BY contract_id`` + ``MAX(observed_at)``,
``row_number() OVER (PARTITION BY contract_id ...)``, or cross-contract ``WHERE timeframe = ...``
when the leading B-tree column is ``contract_id``. On PostgreSQL these helpers drive exactly
one small index probe per eligible contract via ``LATERAL``; on SQLite they keep equivalent SQL.
"""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, false, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from titan.db.models import (
    AssetRotationHistory,
    Contract,
    DataQualityReport,
    MarketCandle,
    MarketTicker,
    OpenInterestHistory,
)
from titan.domain.enums import AssetTier

SCORING_CANDLE_COLUMNS = (
    MarketCandle.contract_id,
    MarketCandle.open_time,
    MarketCandle.quote_volume,
    MarketCandle.high,
    MarketCandle.low,
    MarketCandle.close,
)

ANOMALY_CANDLE_COLUMNS = (
    MarketCandle.contract_id,
    MarketCandle.open_time,
    MarketCandle.close_time,
    MarketCandle.close,
    MarketCandle.volume,
)


def _contract_scope(contract_ids: Sequence[int] | None):
    if contract_ids is not None:
        return select(Contract.id.label("id")).where(Contract.id.in_(list(contract_ids))).subquery()
    return (
        select(Contract.id.label("id"))
        .where(
            Contract.is_active.is_(True),
            Contract.is_crypto.is_(True),
            Contract.contract_type == "PERPETUAL",
        )
        .subquery()
    )


def latest_ticker_select(
    dialect_name: str = "sqlite", *, contract_ids: Sequence[int] | None = None
) -> Select[Any]:
    """Return a Select yielding one latest ORM ``MarketTicker`` per eligible contract."""
    if contract_ids is not None and not contract_ids:
        return select(MarketTicker).where(false())
    scope = _contract_scope(contract_ids)

    if dialect_name == "postgresql":
        lateral_tickers = (
            select(MarketTicker)
            .where(MarketTicker.contract_id == scope.c.id)
            .order_by(MarketTicker.observed_at.desc(), MarketTicker.id.desc())
            .limit(1)
            .lateral("latest_ticker")
        )
        ticker_alias = aliased(MarketTicker, lateral_tickers)
        return select(ticker_alias).select_from(scope).join(lateral_tickers, true())

    latest_query = select(
        MarketTicker.contract_id.label("contract_id"),
        func.max(MarketTicker.observed_at).label("observed_at"),
    )
    if contract_ids is not None:
        latest_query = latest_query.where(MarketTicker.contract_id.in_(list(contract_ids)))
    else:
        latest_query = latest_query.join(Contract, MarketTicker.contract_id == Contract.id).where(
            Contract.is_active.is_(True),
            Contract.is_crypto.is_(True),
            Contract.contract_type == "PERPETUAL",
        )
    latest = latest_query.group_by(MarketTicker.contract_id).subquery()
    return select(MarketTicker).join(
        latest,
        (MarketTicker.contract_id == latest.c.contract_id)
        & (MarketTicker.observed_at == latest.c.observed_at),
    )


async def latest_tickers_by_contract(
    session: AsyncSession, *, contract_ids: Sequence[int] | None = None
) -> dict[int, MarketTicker]:
    stmt = latest_ticker_select(session.get_bind().dialect.name, contract_ids=contract_ids)
    rows = (await session.scalars(stmt)).all()
    return {row.contract_id: row for row in rows}


def window_candle_select(
    dialect_name: str = "sqlite",
    *,
    timeframe: str,
    since: datetime,
    columns: Sequence[Any] = SCORING_CANDLE_COLUMNS,
    contract_ids: Sequence[int] | None = None,
) -> Select[Any]:
    """Closed-candle narrow Select ordered by ``(contract_id, open_time)`` (stream-safe)."""
    if contract_ids is not None and not contract_ids:
        return select(*columns).where(false())
    if dialect_name == "postgresql":
        scope = _contract_scope(contract_ids)
        lateral_candles = (
            select(*columns)
            .where(
                MarketCandle.contract_id == scope.c.id,
                MarketCandle.timeframe == timeframe,
                MarketCandle.is_closed.is_(True),
                MarketCandle.open_time >= since,
            )
            .order_by(MarketCandle.open_time)
            .lateral("window_candles")
        )
        id_column = scope.c.id if contract_ids is None else lateral_candles.c.contract_id
        return (
            select(lateral_candles)
            .select_from(scope)
            .join(lateral_candles, true())
            .order_by(id_column, lateral_candles.c.open_time)
        )

    conditions = [
        MarketCandle.timeframe == timeframe,
        MarketCandle.is_closed.is_(True),
        MarketCandle.open_time >= since,
    ]
    if contract_ids is not None:
        conditions.append(MarketCandle.contract_id.in_(list(contract_ids)))
    return select(*columns).where(*conditions).order_by(MarketCandle.contract_id, MarketCandle.open_time)


async def latest_quality_by_contract(session: AsyncSession) -> dict[int, DataQualityReport]:
    if session.get_bind().dialect.name == "postgresql":
        scope = _contract_scope(None)
        lateral_dq = (
            select(DataQualityReport)
            .where(DataQualityReport.contract_id == scope.c.id)
            .order_by(DataQualityReport.observed_at.desc(), DataQualityReport.id.desc())
            .limit(1)
            .lateral("latest_dq")
        )
        dq_alias = aliased(DataQualityReport, lateral_dq)
        rows = (await session.scalars(select(dq_alias).select_from(scope).join(lateral_dq, true()))).all()
        return {row.contract_id: row for row in rows}

    ranked = select(
        DataQualityReport.id.label("id"),
        func.row_number()
        .over(
            partition_by=DataQualityReport.contract_id,
            order_by=(DataQualityReport.observed_at.desc(), DataQualityReport.id.desc()),
        )
        .label("rank"),
    ).subquery()
    sqlite_rows = await session.scalars(
        select(DataQualityReport).join(ranked, DataQualityReport.id == ranked.c.id).where(ranked.c.rank == 1)
    )
    return {row.contract_id: row for row in sqlite_rows}


def is_hourly_anchor(observed_at: datetime, *, interval_seconds: int = 300) -> bool:
    """True once per UTC hour for a periodic job (first ``interval_seconds`` of the hour)."""
    return (int(observed_at.timestamp()) % 3600) < max(1, interval_seconds)


async def latest_states_by_key(
    session: AsyncSession,
    *,
    model: type[Any],
    key_columns: Sequence[Any],
    value_columns: Sequence[Any],
    contract_ids: Sequence[int],
) -> dict[tuple[Any, ...], tuple[Any, ...]]:
    """Latest ``value_columns`` per ``key_columns`` tuple among ``contract_ids`` (for rollups)."""
    if not contract_ids:
        return {}
    id_column = model.id
    observed_column = model.observed_at
    contract_column = model.contract_id
    result: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    if session.get_bind().dialect.name == "postgresql":
        stmt = (
            select(*key_columns, *value_columns)
            .where(contract_column.in_(list(contract_ids)))
            .distinct(*key_columns)
            .order_by(*key_columns, observed_column.desc(), id_column.desc())
        )
    else:
        ranked = (
            select(
                *key_columns,
                *value_columns,
                func.row_number()
                .over(
                    partition_by=tuple(key_columns),
                    order_by=(observed_column.desc(), id_column.desc()),
                )
                .label("_rn"),
            )
            .where(contract_column.in_(list(contract_ids)))
            .subquery()
        )
        n_keys = len(key_columns)
        stmt = select(*[ranked.c[i] for i in range(n_keys + len(value_columns))]).where(ranked.c._rn == 1)
    n_keys = len(key_columns)
    for row in (await session.execute(stmt)).all():
        result[tuple(row[:n_keys])] = tuple(row[n_keys:])
    return result


async def latest_core_rotation_entries(session: AsyncSession) -> dict[int, datetime]:
    """Latest promotion-to-CORE timestamp per contract without loading all rotation history."""
    if session.get_bind().dialect.name == "postgresql":
        stmt = (
            select(AssetRotationHistory.contract_id, AssetRotationHistory.observed_at)
            .where(AssetRotationHistory.to_tier == AssetTier.CORE)
            .distinct(AssetRotationHistory.contract_id)
            .order_by(
                AssetRotationHistory.contract_id,
                AssetRotationHistory.observed_at.desc(),
                AssetRotationHistory.id.desc(),
            )
        )
    else:
        stmt = (
            select(
                AssetRotationHistory.contract_id,
                func.max(AssetRotationHistory.observed_at),
            )
            .where(AssetRotationHistory.to_tier == AssetTier.CORE)
            .group_by(AssetRotationHistory.contract_id)
        )
    return {row[0]: row[1] for row in (await session.execute(stmt)).all()}


async def latest_oi_with_time_by_contract(
    session: AsyncSession, *, contract_ids: Sequence[int]
) -> dict[int, tuple[Decimal, datetime]]:
    """Latest stored OI and its ``observed_at`` per contract (for rotation carry-forward)."""
    if not contract_ids:
        return {}
    result: dict[int, tuple[Decimal, datetime]] = {}
    if session.get_bind().dialect.name == "postgresql":
        scope = _contract_scope(contract_ids)
        lateral_oi = (
            select(
                OpenInterestHistory.contract_id.label("contract_id"),
                OpenInterestHistory.open_interest.label("open_interest"),
                OpenInterestHistory.observed_at.label("observed_at"),
            )
            .where(OpenInterestHistory.contract_id == scope.c.id)
            .order_by(OpenInterestHistory.observed_at.desc(), OpenInterestHistory.id.desc())
            .limit(1)
            .lateral("latest_oi")
        )
        rows = await session.execute(
            select(lateral_oi.c.contract_id, lateral_oi.c.open_interest, lateral_oi.c.observed_at)
            .select_from(scope)
            .join(lateral_oi, true())
        )
        for row in rows:
            result[row.contract_id] = (row.open_interest, row.observed_at)
        return result

    ranked = (
        select(
            OpenInterestHistory.contract_id.label("contract_id"),
            OpenInterestHistory.open_interest.label("open_interest"),
            OpenInterestHistory.observed_at.label("observed_at"),
            func.row_number()
            .over(
                partition_by=OpenInterestHistory.contract_id,
                order_by=(OpenInterestHistory.observed_at.desc(), OpenInterestHistory.id.desc()),
            )
            .label("rank"),
        )
        .where(OpenInterestHistory.contract_id.in_(list(contract_ids)))
        .subquery()
    )
    rows = await session.execute(
        select(ranked.c.contract_id, ranked.c.open_interest, ranked.c.observed_at).where(ranked.c.rank == 1)
    )
    for row in rows:
        result[row.contract_id] = (row.open_interest, row.observed_at)
    return result


async def recent_oi_by_contract(
    session: AsyncSession,
    *,
    limit: int = 2,
    since: datetime | None = None,
    contract_ids: Sequence[int] | None = None,
) -> dict[int, list[Decimal]]:
    """Return up to ``limit`` newest OI values per contract (index 0 = newest)."""
    if contract_ids is not None and not contract_ids:
        return {}
    grouped: dict[int, list[Decimal]] = {}
    if session.get_bind().dialect.name == "postgresql":
        scope = _contract_scope(contract_ids)
        conditions = [OpenInterestHistory.contract_id == scope.c.id]
        if since is not None:
            conditions.append(OpenInterestHistory.observed_at >= since)
        lateral_oi = (
            select(
                OpenInterestHistory.contract_id.label("contract_id"),
                OpenInterestHistory.open_interest.label("open_interest"),
            )
            .where(*conditions)
            .order_by(OpenInterestHistory.observed_at.desc(), OpenInterestHistory.id.desc())
            .limit(limit)
            .lateral("recent_oi")
        )
        rows = await session.execute(
            select(lateral_oi.c.contract_id, lateral_oi.c.open_interest)
            .select_from(scope)
            .join(lateral_oi, true())
        )
        for row in rows:
            grouped.setdefault(row.contract_id, []).append(row.open_interest)
        return grouped

    conditions = []
    if since is not None:
        conditions.append(OpenInterestHistory.observed_at >= since)
    if contract_ids is not None:
        conditions.append(OpenInterestHistory.contract_id.in_(list(contract_ids)))
    ranked = (
        select(
            OpenInterestHistory.contract_id.label("contract_id"),
            OpenInterestHistory.open_interest.label("open_interest"),
            func.row_number()
            .over(
                partition_by=OpenInterestHistory.contract_id,
                order_by=(OpenInterestHistory.observed_at.desc(), OpenInterestHistory.id.desc()),
            )
            .label("rank"),
        )
        .where(*conditions)
        .subquery()
    )
    rows = await session.execute(
        select(ranked.c.contract_id, ranked.c.open_interest, ranked.c.rank)
        .where(ranked.c.rank <= limit)
        .order_by(ranked.c.contract_id, ranked.c.rank)
    )
    for row in rows:
        grouped.setdefault(row.contract_id, []).append(row.open_interest)
    return grouped
