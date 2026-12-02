"""Market-wide breadth, risk conditions, and historical overview snapshots."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import Contract, MarketCondition, MarketOverviewSnapshot, MarketTicker
from titan.db.session import Database


def _bucket(now: datetime, minutes: int) -> str:
    epoch = int(now.timestamp())
    return str(epoch - epoch % (minutes * 60))


def _severity(score: float) -> str:
    return "CRITICAL" if score >= 85 else "WARNING" if score >= 65 else "INFO"


def _latest_ticker_query():
    latest = (
        select(
            MarketTicker.contract_id.label("contract_id"),
            func.max(MarketTicker.observed_at).label("observed_at"),
        )
        .group_by(MarketTicker.contract_id)
        .subquery()
    )
    return select(MarketTicker).join(
        latest,
        (MarketTicker.contract_id == latest.c.contract_id)
        & (MarketTicker.observed_at == latest.c.observed_at),
    )


async def capture_market_overview(database: Database, *, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(tz=UTC)
    async with database.session() as session:
        contracts = (
            await session.scalars(
                select(Contract).where(
                    Contract.is_active.is_(True),
                    Contract.is_crypto.is_(True),
                    Contract.contract_type == "PERPETUAL",
                )
            )
        ).all()
        tickers = {row.contract_id: row for row in (await session.scalars(_latest_ticker_query())).all()}
        observed: list[tuple[Contract, MarketTicker, float]] = []
        stale = 0
        for contract in contracts:
            ticker = tickers.get(contract.id)
            if ticker is None:
                continue
            observed_at = ticker.observed_at
            if observed_at.tzinfo is None:
                observed_at = observed_at.replace(tzinfo=UTC)
            if ticker.is_stale or now - observed_at > timedelta(minutes=5):
                stale += 1
                continue
            if ticker.price_change_percent is None:
                continue
            observed.append((contract, ticker, float(ticker.price_change_percent)))
        if not observed:
            return {
                "status": "NO_DATA",
                "observed_at": now,
                "contracts": len(contracts),
                "stale_tickers": stale,
                "message": "No fresh ticker observations for active crypto perpetuals",
            }
        changes = [item[2] for item in observed]
        advancers = sum(1 for value in changes if value > 0)
        decliners = sum(1 for value in changes if value < 0)
        unchanged = len(changes) - advancers - decliners
        absolute = [abs(value) for value in changes]
        total_volume = sum(float(ticker.quote_volume_24h or 0) for _, ticker, _ in observed)
        by_symbol = {contract.symbol: change for contract, _, change in observed}
        strongest = sorted(observed, key=lambda item: item[2], reverse=True)[:10]
        weakest = sorted(observed, key=lambda item: item[2])[:10]
        snapshot = MarketOverviewSnapshot(
            observed_at=now,
            contracts_observed=len(observed),
            advancers=advancers,
            decliners=decliners,
            unchanged=unchanged,
            median_change_percent=Decimal(str(round(median(changes), 10))),
            average_change_percent=Decimal(str(round(sum(changes) / len(changes), 10))),
            total_quote_volume_24h=Decimal(str(round(total_volume, 8))),
            btc_change_percent=(
                Decimal(str(by_symbol["BTC-SWAP-USDT"])) if "BTC-SWAP-USDT" in by_symbol else None
            ),
            eth_change_percent=(
                Decimal(str(by_symbol["ETH-SWAP-USDT"])) if "ETH-SWAP-USDT" in by_symbol else None
            ),
            stale_tickers=stale,
            strongest=[
                {"symbol": contract.symbol, "change_percent": round(change, 6)}
                for contract, _, change in strongest
            ],
            weakest=[
                {"symbol": contract.symbol, "change_percent": round(change, 6)}
                for contract, _, change in weakest
            ],
            details={
                "median_absolute_change_percent": round(median(absolute), 6),
                "assets_abs_move_at_least_10_percent": sum(1 for value in absolute if value >= 10),
                "advancer_ratio": round(advancers / len(observed), 6),
                "decliner_ratio": round(decliners / len(observed), 6),
            },
        )
        session.add(snapshot)
        conditions = await _detect_conditions(
            session,
            now=now,
            observed=len(observed),
            advancers=advancers,
            decliners=decliners,
            median_change=median(changes),
            median_absolute=median(absolute),
            large_moves=sum(1 for value in absolute if value >= 10),
            stale=stale,
        )
        await session.flush()
        return {
            "status": "COMPLETED",
            "observed_at": now,
            "overview_id": snapshot.id,
            "contracts_observed": len(observed),
            "advancers": advancers,
            "decliners": decliners,
            "unchanged": unchanged,
            "median_change_percent": round(median(changes), 6),
            "total_quote_volume_24h": round(total_volume, 2),
            "stale_tickers": stale,
            "condition_ids": [row.id for row in conditions],
        }


async def _detect_conditions(
    session: AsyncSession,
    *,
    now: datetime,
    observed: int,
    advancers: int,
    decliners: int,
    median_change: float,
    median_absolute: float,
    large_moves: int,
    stale: int,
) -> list[MarketCondition]:
    observations: list[tuple[str, float, dict[str, Any], int]] = []
    decliner_ratio = decliners / observed
    advancer_ratio = advancers / observed
    if decliner_ratio >= 0.70 and median_change <= -2:
        score = min(100, 50 + decliner_ratio * 30 + abs(median_change) * 2)
        observations.append(
            (
                "MARKET_BROAD_DECLINE",
                score,
                {
                    "decliners": decliners,
                    "observed": observed,
                    "decliner_ratio": round(decliner_ratio, 4),
                    "median_change_percent": round(median_change, 4),
                },
                60,
            )
        )
    if advancer_ratio >= 0.70 and median_change >= 2:
        score = min(100, 50 + advancer_ratio * 30 + median_change * 2)
        observations.append(
            (
                "MARKET_BROAD_ADVANCE",
                score,
                {
                    "advancers": advancers,
                    "observed": observed,
                    "advancer_ratio": round(advancer_ratio, 4),
                    "median_change_percent": round(median_change, 4),
                },
                60,
            )
        )
    if median_absolute >= 4 or large_moves / observed >= 0.25:
        score = min(100, 45 + median_absolute * 5 + large_moves / observed * 50)
        observations.append(
            (
                "MARKET_HIGH_VOLATILITY",
                score,
                {
                    "median_absolute_change_percent": round(median_absolute, 4),
                    "assets_abs_move_at_least_10_percent": large_moves,
                    "observed": observed,
                },
                60,
            )
        )
    if stale / observed >= 0.20:
        score = min(100, 50 + stale / observed * 100)
        observations.append(
            (
                "MARKET_DATA_STALE",
                score,
                {"stale_tickers": stale, "observed": observed},
                15,
            )
        )
    created: list[MarketCondition] = []
    for condition_type, score, details, bucket_minutes in observations:
        dedupe = f"{condition_type}:{_bucket(now, bucket_minutes)}"
        existing = await session.scalar(
            select(MarketCondition.id).where(MarketCondition.dedupe_key == dedupe)
        )
        if existing is not None:
            continue
        row = MarketCondition(
            dedupe_key=dedupe,
            condition_type=condition_type,
            severity=_severity(score),
            score=Decimal(str(round(score, 4))),
            observed_at=now,
            details=details,
        )
        session.add(row)
        created.append(row)
    await session.flush()
    return created


async def latest_overview(session: AsyncSession) -> MarketOverviewSnapshot | None:
    return await session.scalar(
        select(MarketOverviewSnapshot).order_by(MarketOverviewSnapshot.observed_at.desc()).limit(1)
    )


__all__ = ["capture_market_overview", "latest_overview"]
