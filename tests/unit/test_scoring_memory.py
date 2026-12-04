from datetime import UTC, datetime, timedelta
from decimal import Decimal
from statistics import mean, pstdev

import pytest
from sqlalchemy import select

from titan.db.models import DataQualityReport, MarketCandle, OpenInterestHistory
from titan.modules.assets.scoring import _history_stats, _latest_quality, _oi_changes


@pytest.mark.asyncio
async def test_bounded_scoring_matches_original_calculations(database):
    from tests.unit.test_expanded_engines import _contract

    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    async with database.session() as session:
        a = await _contract(session, symbol="SCORE-A-SWAP-USDT")
        b = await _contract(session, symbol="SCORE-B-SWAP-USDT")
        for contract in (a, b):
            for i in range(55):
                opened = now - timedelta(hours=55 - i)
                session.add(
                    MarketCandle(
                        contract_id=contract.id,
                        timeframe="1h",
                        open_time=opened,
                        close_time=opened + timedelta(hours=1),
                        open=Decimal("100"),
                        high=Decimal("102"),
                        low=Decimal("98"),
                        close=Decimal("100"),
                        volume=Decimal("1"),
                        quote_volume=None if i % 7 == 0 else Decimal(str(100 + i)),
                        is_closed=True,
                        quality_flags=[],
                        source="test",
                    )
                )
            for i in range(3):
                session.add(
                    DataQualityReport(
                        contract_id=contract.id,
                        timeframe="1h",
                        observed_at=now + timedelta(minutes=i),
                        score=Decimal(str(60 + i)),
                        status="GOOD",
                        checks={},
                    )
                )
                session.add(
                    OpenInterestHistory(
                        contract_id=contract.id,
                        observed_at=now - timedelta(minutes=3 - i),
                        open_interest=Decimal(str(100 + i * 10)),
                    )
                )
        await session.flush()
        expected_rows = (
            await session.execute(
                select(
                    MarketCandle.contract_id,
                    MarketCandle.open_time,
                    MarketCandle.quote_volume,
                    MarketCandle.high,
                    MarketCandle.low,
                    MarketCandle.close,
                )
                .where(
                    MarketCandle.timeframe == "1h",
                    MarketCandle.is_closed.is_(True),
                    MarketCandle.open_time >= now - timedelta(days=45),
                )
                .order_by(MarketCandle.contract_id, MarketCandle.open_time)
            )
        ).all()
        old_group = {}
        for row in expected_rows:
            old_group.setdefault(row.contract_id, []).append(row)
        actual = await _history_stats(session, now)
        for cid, rows in old_group.items():
            volume = [float(row.quote_volume) for row in rows if row.quote_volume is not None]
            ranges = [
                float((row.high - row.low) / row.close * 100)
                for row in rows[-24:]
                if row.close and row.close > 0
            ]
            assert actual[cid] == {
                "bars": len(rows),
                "volume_consistency": max(0.0, min(1.0, 1 - pstdev(volume) / mean(volume))),
                "average_hourly_range_percent": mean(ranges),
                "latest_24h_quote_volume": sum(volume[-24:]),
                "average_24h_quote_volume": mean(
                    [sum(volume[i : i + 24]) for i in range(0, len(volume) - 23, 24)]
                ),
            }
        latest = await _latest_quality(session)
        assert all(float(latest[c.id].score) == 62 for c in (a, b))
        changes = await _oi_changes(session, now)
        assert all(changes[c.id] == pytest.approx(100 / 11) for c in (a, b))
