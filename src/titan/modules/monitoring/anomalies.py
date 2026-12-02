from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import Contract, MarketAnomaly, MarketCandle, MarketTicker, OpenInterestHistory
from titan.db.session import Database


def _bucket(now: datetime, minutes: int) -> str:
    epoch = int(now.timestamp())
    return str(epoch - epoch % (minutes * 60))


def _severity(score: float) -> str:
    return "CRITICAL" if score >= 85 else "WARNING" if score >= 65 else "INFO"


async def _latest_tickers(session: AsyncSession) -> dict[int, MarketTicker]:
    latest = (
        select(
            MarketTicker.contract_id.label("contract_id"),
            func.max(MarketTicker.observed_at).label("observed_at"),
        )
        .group_by(MarketTicker.contract_id)
        .subquery()
    )
    rows = await session.scalars(
        select(MarketTicker).join(
            latest,
            (MarketTicker.contract_id == latest.c.contract_id)
            & (MarketTicker.observed_at == latest.c.observed_at),
        )
    )
    return {row.contract_id: row for row in rows}


async def detect_market_anomalies(
    database: Database,
    *,
    now: datetime | None = None,
    cooldown_minutes: int = 15,
) -> dict[str, Any]:
    """Detect abnormal crypto-market conditions from the shared market-data store."""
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
        tickers = await _latest_tickers(session)
        since = now - timedelta(minutes=35)
        candle_rows = (
            await session.scalars(
                select(MarketCandle)
                .where(
                    MarketCandle.timeframe == "1m",
                    MarketCandle.is_closed.is_(True),
                    MarketCandle.open_time >= since,
                )
                .order_by(MarketCandle.contract_id, MarketCandle.open_time)
            )
        ).all()
        candles: dict[int, list[MarketCandle]] = {}
        for candle_row in candle_rows:
            candles.setdefault(candle_row.contract_id, []).append(candle_row)
        oi_rows = (
            await session.scalars(
                select(OpenInterestHistory)
                .where(OpenInterestHistory.observed_at >= now - timedelta(hours=2))
                .order_by(OpenInterestHistory.contract_id, OpenInterestHistory.observed_at)
            )
        ).all()
        oi_values: dict[int, list[Decimal]] = {}
        for oi_row in oi_rows:
            oi_values.setdefault(oi_row.contract_id, []).append(oi_row.open_interest)

        detected: list[MarketAnomaly] = []
        for contract in contracts:
            ticker = tickers.get(contract.id)
            observations: list[tuple[str, float, dict[str, Any]]] = []
            if ticker is not None:
                if ticker.is_stale:
                    observations.append(
                        (
                            "STALE_MARKET_DATA",
                            60,
                            {
                                "quality_flags": ticker.quality_flags,
                                "observed_at": ticker.observed_at.isoformat(),
                            },
                        )
                    )
                change = (
                    float(ticker.price_change_percent) if ticker.price_change_percent is not None else None
                )
                if change is not None and abs(change) >= 10:
                    observations.append(
                        (
                            "ABNORMAL_24H_MOVE",
                            min(100, 55 + abs(change)),
                            {"price_change_percent": change},
                        )
                    )
                spread = float(ticker.spread_bps) if ticker.spread_bps is not None else None
                if spread is not None and spread >= 25:
                    observations.append(("ABNORMAL_SPREAD", min(100, 50 + spread), {"spread_bps": spread}))
                funding = float(ticker.funding_rate) if ticker.funding_rate is not None else None
                if funding is not None and abs(funding) >= 0.001:
                    observations.append(
                        (
                            "ABNORMAL_FUNDING",
                            min(100, 55 + abs(funding) * 10_000),
                            {"funding_rate": funding},
                        )
                    )
            values = oi_values.get(contract.id, [])
            if len(values) >= 2 and values[-2] > 0:
                oi_change = float((values[-1] - values[-2]) / values[-2] * 100)
                if abs(oi_change) >= 10:
                    observations.append(
                        (
                            "ABNORMAL_OPEN_INTEREST",
                            min(100, 55 + abs(oi_change)),
                            {"open_interest_change_percent": oi_change},
                        )
                    )
            rows = candles.get(contract.id, [])
            if rows:
                last_close = rows[-1].close_time
                if last_close.tzinfo is None:
                    last_close = last_close.replace(tzinfo=UTC)
                if now - last_close > timedelta(minutes=3):
                    rows = []
            if len(rows) >= 21:
                closes = [float(row.close) for row in rows]
                volumes = [float(row.volume) for row in rows]
                average_volume = sum(volumes[-21:-1]) / 20
                relative_volume = volumes[-1] / average_volume if average_volume > 0 else 0
                if relative_volume >= 5:
                    observations.append(
                        (
                            "VOLUME_SPIKE",
                            min(100, 50 + relative_volume * 5),
                            {"relative_volume_20": relative_volume, "volume": volumes[-1]},
                        )
                    )
                for bars, threshold, label in (
                    (5, 2.0, "RAPID_5M_MOVE"),
                    (15, 4.0, "RAPID_15M_MOVE"),
                ):
                    if len(closes) > bars and closes[-bars - 1] > 0:
                        move = (closes[-1] - closes[-bars - 1]) / closes[-bars - 1] * 100
                        if abs(move) >= threshold:
                            observations.append(
                                (
                                    label,
                                    min(100, 55 + abs(move) * 5),
                                    {"move_percent": move, "bars": bars},
                                )
                            )
            for anomaly_type, score, details in observations:
                dedupe = f"{anomaly_type}:{contract.id}:{_bucket(now, cooldown_minutes)}"
                exists = await session.scalar(
                    select(MarketAnomaly.id).where(MarketAnomaly.dedupe_key == dedupe)
                )
                if exists is not None:
                    continue
                row = MarketAnomaly(
                    dedupe_key=dedupe,
                    contract_id=contract.id,
                    anomaly_type=anomaly_type,
                    severity=_severity(score),
                    score=Decimal(str(round(score, 4))),
                    observed_at=now,
                    details={
                        **details,
                        "symbol": contract.symbol,
                        "source": "shared_market_candles_and_tickers",
                        "data_stale": bool(ticker.is_stale) if ticker is not None else None,
                    },
                )
                session.add(row)
                detected.append(row)
        await session.flush()
        return {
            "observed_at": now,
            "contracts_checked": len(contracts),
            "anomalies": len(detected),
            "anomaly_ids": [row.id for row in detected],
            "by_type": {
                name: sum(1 for item in detected if item.anomaly_type == name)
                for name in sorted({item.anomaly_type for item in detected})
            },
        }


__all__ = ["detect_market_anomalies"]
