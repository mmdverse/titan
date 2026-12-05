from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select

from titan.db.models import Contract, MarketCandle
from titan.exchange.toobit.schemas import Candle
from titan.modules.market_data.collector import sync_candles


class FakeKlineClient:
    """Explicit test double for Toobit's documented array/paging semantics."""

    def __init__(self, now: datetime, bars: int = 200):
        self.now = now
        self.bars = bars
        self.calls = 0

    async def server_time(self) -> datetime:
        return self.now

    async def klines(
        self,
        symbol: str,
        interval: str,
        *,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = 1000,
        server_now: datetime | None = None,
    ) -> list[Candle]:
        self.calls += 1
        assert interval == "1h"
        end = datetime.fromtimestamp((end_time or int(self.now.timestamp() * 1000)) / 1000, tz=UTC)
        start = (
            datetime.fromtimestamp(start_time / 1000, tz=UTC)
            if start_time is not None
            else end - timedelta(hours=self.bars)
        )
        rows: list[Candle] = []
        cursor = start.replace(minute=0, second=0, microsecond=0)
        while cursor <= end:
            if cursor <= self.now - timedelta(hours=1):
                close = cursor + timedelta(hours=1)
                rows.append(
                    Candle(
                        symbol=symbol,
                        timeframe="1h",
                        open_time=cursor,
                        close_time=close,
                        open=Decimal("100"),
                        high=Decimal("102"),
                        low=Decimal("99"),
                        close=Decimal("101"),
                        volume=Decimal("1000"),
                        quote_volume=Decimal("101000"),
                        trade_count=50,
                        taker_buy_base_volume=Decimal("500"),
                        taker_buy_quote_volume=Decimal("50500"),
                        is_closed=(server_now or self.now) >= close,
                    )
                )
            cursor += timedelta(hours=1)
        return rows[-limit:]


def contract() -> Contract:
    return Contract(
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
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.01"),
        min_quantity=Decimal("0.01"),
        contract_size=Decimal("1"),
        metadata_json={},
    )


@pytest.mark.asyncio
async def test_backfill_is_deduplicated_and_closes_only_are_validated(database) -> None:
    now = datetime(2026, 1, 10, 12, tzinfo=UTC)
    client = FakeKlineClient(now)
    async with database.session() as session:
        item = contract()
        session.add(item)
        await session.flush()
        result = await sync_candles(session, client, item, "1h", target_bars=100, now=now)
        assert result["inserted"] == 100
        assert result["validation"].status == "PASS"
        assert result["validation"].valid_count == 100
        assert all(row.is_closed for row in result["validation"].candles)
        count = await session.scalar(select(func.count()).select_from(MarketCandle))
        assert count == 100


@pytest.mark.asyncio
async def test_interior_gap_is_repaired_instead_of_hidden(database) -> None:
    now = datetime(2026, 1, 10, 12, tzinfo=UTC)
    client = FakeKlineClient(now)
    async with database.session() as session:
        item = contract()
        session.add(item)
        await session.flush()
        await sync_candles(session, client, item, "1h", target_bars=100, now=now)
        rows = (
            await session.scalars(select(MarketCandle).order_by(MarketCandle.open_time).offset(45).limit(4))
        ).all()
        await session.execute(delete(MarketCandle).where(MarketCandle.id.in_([row.id for row in rows])))
        await session.flush()
        result = await sync_candles(session, client, item, "1h", target_bars=100, now=now)
        assert result["gap_repairs"] >= 1
        assert result["validation"].missing_bar_count == 0
        assert result["validation"].status == "PASS"
        count = await session.scalar(select(func.count()).select_from(MarketCandle))
        assert count == 100


@pytest.mark.asyncio
async def test_offline_period_is_backfilled_from_last_persisted_bar(database) -> None:
    initial_now = datetime(2026, 1, 10, 12, tzinfo=UTC)
    client = FakeKlineClient(initial_now)
    async with database.session() as session:
        item = contract()
        session.add(item)
        await session.flush()
        await sync_candles(session, client, item, "1h", target_bars=50, now=initial_now)

    later = initial_now + timedelta(hours=8)
    client.now = later
    client.bars = 500
    async with database.session() as session:
        item = await session.scalar(select(Contract).where(Contract.symbol == "TEST-SWAP-USDT"))
        result = await sync_candles(session, client, item, "1h", target_bars=50, now=later)
        assert result["validation"].missing_bar_count == 0
        assert result["validation"].valid_count >= 58
        assert result["validation"].status == "PASS"


@pytest.mark.asyncio
async def test_incremental_catchup_fetches_missing_span_not_bootstrap_history(database) -> None:
    class MeasuredClient(FakeKlineClient):
        def __init__(self, now):
            super().__init__(now)
            self.limits = []

        async def klines(self, symbol, interval, **kwargs):
            self.limits.append(kwargs.get("limit"))
            return await super().klines(symbol, interval, **kwargs)

    initial = datetime(2026, 1, 10, 12, tzinfo=UTC)
    client = MeasuredClient(initial)
    async with database.session() as session:
        item = contract()
        session.add(item)
        await session.flush()
        await sync_candles(session, client, item, "1h", target_bars=100, now=initial)
    client.now = initial + timedelta(hours=2)
    client.limits.clear()
    async with database.session() as session:
        item = await session.scalar(select(Contract).where(Contract.symbol == "TEST-SWAP-USDT"))
        result = await sync_candles(session, client, item, "1h", target_bars=100, now=client.now)
        assert result["validation"].missing_bar_count == 0
        assert result["validation"].valid_count == 102
        assert client.limits == [5]


@pytest.mark.asyncio
async def test_incremental_catchup_pages_without_losing_long_gap(database) -> None:
    initial = datetime(2026, 1, 10, 12, tzinfo=UTC)
    client = FakeKlineClient(initial)
    async with database.session() as session:
        item = contract()
        session.add(item)
        await session.flush()
        await sync_candles(session, client, item, "1h", target_bars=50, now=initial)
    client.now = initial + timedelta(hours=1300)
    async with database.session() as session:
        item = await session.scalar(select(Contract).where(Contract.symbol == "TEST-SWAP-USDT"))
        result = await sync_candles(session, client, item, "1h", target_bars=50, now=client.now)
        assert result["validation"].missing_bar_count == 0
        assert result["validation"].valid_count == 1350
