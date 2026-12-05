from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import Contract, MarketAnomaly, MarketTicker
from titan.db.session import Database


def _bucket(now: datetime, minutes: int) -> str:
    epoch = int(now.timestamp())
    return str(epoch - epoch % (minutes * 60))


def _severity(score: float) -> str:
    return "CRITICAL" if score >= 85 else "WARNING" if score >= 65 else "INFO"


async def _latest_tickers(session: AsyncSession) -> dict[int, MarketTicker]:
    from titan.modules.market_data.queries import latest_tickers_by_contract

    return await latest_tickers_by_contract(session)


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
        from titan.modules.market_data.queries import (
            ANOMALY_CANDLE_COLUMNS,
            recent_oi_by_contract,
            window_candle_select,
        )

        contract_ids = [c.id for c in contracts]
        dialect = session.get_bind().dialect.name
        tickers = await _latest_tickers(session)
        since = now - timedelta(minutes=35)
        candle_stmt = window_candle_select(
            dialect,
            timeframe="1m",
            since=since,
            columns=ANOMALY_CANDLE_COLUMNS,
            contract_ids=contract_ids,
        )
        candles: dict[int, list[Any]] = {}
        for candle_row in (await session.execute(candle_stmt)).all():
            candles.setdefault(candle_row.contract_id, []).append(candle_row)
        oi_recent = await recent_oi_by_contract(
            session,
            limit=2,
            since=now - timedelta(hours=2),
            contract_ids=contract_ids,
        )
        oi_values = {cid: list(reversed(values)) for cid, values in oi_recent.items()}

        detected: list[MarketAnomaly] = []
        pending: list[tuple[Contract, MarketTicker | None, str, str, float, dict[str, Any]]] = []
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
                pending.append((contract, ticker, dedupe, anomaly_type, score, details))

        existing_keys: set[str] = set()
        if pending:
            existing_keys = set(
                (
                    await session.scalars(
                        select(MarketAnomaly.dedupe_key).where(
                            MarketAnomaly.dedupe_key.in_([item[2] for item in pending])
                        )
                    )
                ).all()
            )
        for contract, ticker, dedupe, anomaly_type, score, details in pending:
            if dedupe in existing_keys:
                continue
            existing_keys.add(dedupe)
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
