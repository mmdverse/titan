from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from titan.db.models import Contract, MarketCandle
from titan.workers.jobs import apply_retention


@pytest.mark.asyncio
async def test_retention_preserves_historical_candles(database) -> None:
    now = datetime(2026, 12, 2, tzinfo=UTC)
    async with database.session() as session:
        contract = Contract(
            exchange_id=1,
            symbol="TEST-SWAP-USDT",
            internal_symbol="TEST/USDT:USDT",
            base_asset="TEST",
            quote_asset="USDT",
            settle_asset="USDT",
            contract_type="PERPETUAL",
            trading_status="TRADING",
            is_active=True,
            tier="UNIVERSE",
            metadata_json={},
        )
        session.add(contract)
        await session.flush()
        session.add(
            MarketCandle(
                contract_id=contract.id,
                timeframe="1d",
                open_time=now - timedelta(days=365),
                close_time=now - timedelta(days=364),
                open=Decimal("100"),
                high=Decimal("110"),
                low=Decimal("90"),
                close=Decimal("105"),
                volume=Decimal("1000"),
                is_closed=True,
                quality_flags=[],
                source="test",
            )
        )

    deleted = await apply_retention(database, now=now)

    async with database.session() as session:
        count = await session.scalar(select(func.count()).select_from(MarketCandle))
    assert deleted["candles"] == 0
    assert count == 1
