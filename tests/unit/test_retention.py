from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from titan.db.models import (
    ATLHistoricalCandle,
    Contract,
    FundingHistory,
    JobRun,
    MarketCandle,
    MarketTicker,
    OpenInterestHistory,
    PaperAccount,
    PaperTrade,
    RuntimeState,
    SystemEvent,
    TelegramDelivery,
)
from titan.workers.retention import RetentionPolicy, apply_retention, protected_candle_since


async def _contract(session, symbol: str = "TEST-SWAP-USDT") -> Contract:
    contract = Contract(
        exchange_id=1,
        symbol=symbol,
        internal_symbol=f"{symbol}:USDT",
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
    return contract


def _candle(contract_id: int, timeframe: str, open_time: datetime, *, closed: bool = True) -> MarketCandle:
    step = {"1m": 60, "1h": 3600, "4h": 14400, "1d": 86400}[timeframe]
    return MarketCandle(
        contract_id=contract_id,
        timeframe=timeframe,
        open_time=open_time,
        close_time=open_time + timedelta(seconds=step),
        open=Decimal("100"),
        high=Decimal("110"),
        low=Decimal("90"),
        close=Decimal("105"),
        volume=Decimal("1000"),
        is_closed=closed,
        quality_flags=[],
        source="test",
    )


@pytest.mark.asyncio
async def test_retention_preserves_historical_candles(database) -> None:
    now = datetime(2026, 12, 2, tzinfo=UTC)
    async with database.session() as session:
        contract = await _contract(session)
        session.add(_candle(contract.id, "1d", now - timedelta(days=365)))

    deleted = await apply_retention(database, now=now)

    async with database.session() as session:
        count = await session.scalar(select(func.count()).select_from(MarketCandle))
    assert deleted["candles"] == 0
    assert count == 1


@pytest.mark.asyncio
async def test_retention_keeps_newest_2200_closed_1h_bars_and_prunes_older(database) -> None:
    now = datetime(2026, 12, 2, tzinfo=UTC)
    keep = 2200
    async with database.session() as session:
        contract = await _contract(session)
        # 2,260 hourly bars ending 1h ago: oldest 60 exceed the 2,200-bar bound (and 94d > 60d floor).
        rows = [_candle(contract.id, "1h", now - timedelta(hours=i)) for i in range(1, keep + 61)]
        session.add_all(rows)

    deleted = await apply_retention(database, now=now, policy=RetentionPolicy(batch_size=500))

    async with database.session() as session:
        remaining = (
            await session.scalars(
                select(MarketCandle.open_time)
                .where(MarketCandle.timeframe == "1h")
                .order_by(MarketCandle.open_time)
            )
        ).all()
    assert deleted["candles"] == 60
    assert len(remaining) == keep
    assert min(remaining).replace(tzinfo=UTC) == now - timedelta(hours=keep)


@pytest.mark.asyncio
async def test_retention_never_deletes_below_bar_floor_even_past_day_floor(database) -> None:
    now = datetime(2026, 12, 2, tzinfo=UTC)
    async with database.session() as session:
        contract = await _contract(session)
        # Only 40 bars total, all 100 days old (> 60d 1h floor): bar floor protects all of them.
        session.add_all([_candle(contract.id, "1h", now - timedelta(days=100, hours=i)) for i in range(40)])

    deleted = await apply_retention(database, now=now)

    async with database.session() as session:
        count = await session.scalar(select(func.count()).select_from(MarketCandle))
    assert deleted["candles"] == 0
    assert count == 40


@pytest.mark.asyncio
async def test_retention_protects_open_paper_trade_window(database) -> None:
    now = datetime(2026, 12, 2, tzinfo=UTC)
    entry_time = now - timedelta(days=200)
    async with database.session() as session:
        contract = await _contract(session)
        account = PaperAccount(
            id=1,
            name="main",
            starting_balance=Decimal("10000"),
            balance=Decimal("10000"),
            equity=Decimal("10000"),
        )
        session.add(account)
        await session.flush()
        session.add(
            PaperTrade(
                account_id=account.id,
                contract_id=contract.id,
                direction="LONG",
                status="OPEN",
                entry_time=entry_time,
                entry_price=Decimal("100"),
                quantity=Decimal("1"),
                leverage=Decimal("1"),
                stop_loss=Decimal("90"),
                take_profits=[110],
            )
        )
        # 2,300 bars ending now + 199d bar (inside protected window) + 210d bar (before entry - 2d).
        session.add_all([_candle(contract.id, "1h", now - timedelta(hours=i)) for i in range(1, 2301)])
        session.add(_candle(contract.id, "1h", now - timedelta(days=199)))
        session.add(_candle(contract.id, "1h", now - timedelta(days=210)))
        protect = await protected_candle_since(session)

    assert protect == entry_time - timedelta(days=2)
    deleted = await apply_retention(database, now=now)

    async with database.session() as session:
        oldest = await session.scalar(select(func.min(MarketCandle.open_time)))
        count = await session.scalar(select(func.count()).select_from(MarketCandle))
    # Open-trade protection keeps the ENTIRE window since entry - 2d (incl. all 2,300 recent bars
    # and the 199d bar); only the 210d bar before the protected window is eligible for deletion.
    assert deleted["candles"] == 1
    assert count == 2301
    assert oldest is not None and oldest.replace(tzinfo=UTC) == now - timedelta(days=199)


@pytest.mark.asyncio
async def test_retention_prunes_expired_ops_and_preserves_active_and_audit_rows(database) -> None:
    now = datetime(2026, 12, 2, tzinfo=UTC)
    async with database.session() as session:
        contract = await _contract(session)
        session.add_all(
            [
                MarketTicker(contract_id=contract.id, observed_at=now - timedelta(hours=25)),
                MarketTicker(contract_id=contract.id, observed_at=now - timedelta(hours=2)),
                OpenInterestHistory(
                    contract_id=contract.id,
                    observed_at=now - timedelta(days=8),
                    open_interest=Decimal("100"),
                ),
                OpenInterestHistory(
                    contract_id=contract.id,
                    observed_at=now - timedelta(days=2),
                    open_interest=Decimal("101"),
                ),
                JobRun(job_name="a", started_at=now - timedelta(days=30), status="RUNNING"),
                JobRun(
                    job_name="b",
                    started_at=now - timedelta(days=10),
                    finished_at=now - timedelta(days=10),
                    status="SUCCEEDED",
                ),
                TelegramDelivery(
                    dedupe_key="p1",
                    chat_id="1",
                    message_type="SIGNAL",
                    payload={},
                    status="PENDING",
                    created_at=now - timedelta(days=60),
                ),
                TelegramDelivery(
                    dedupe_key="r1",
                    chat_id="1",
                    message_type="SIGNAL",
                    payload={},
                    status="RETRYABLE",
                    created_at=now - timedelta(days=60),
                ),
                TelegramDelivery(
                    dedupe_key="s1",
                    chat_id="1",
                    message_type="SIGNAL",
                    payload={},
                    status="SENT",
                    created_at=now - timedelta(days=40),
                ),
                SystemEvent(
                    level="ERROR",
                    component="x",
                    event_type="E",
                    message="keep errors 30d",
                    details={},
                    observed_at=now - timedelta(days=20),
                ),
                SystemEvent(
                    level="INFO",
                    component="x",
                    event_type="I",
                    message="prune info >14d",
                    details={},
                    observed_at=now - timedelta(days=20),
                ),
                ATLHistoricalCandle(
                    contract_id=contract.id,
                    contract_fingerprint="fp",
                    timeframe="1d",
                    open_time=now - timedelta(days=1500),
                    low=Decimal("1"),
                    high=Decimal("2"),
                    close=Decimal("1.5"),
                    volume=Decimal("10"),
                ),
                FundingHistory(
                    contract_id=contract.id,
                    funding_time=now - timedelta(days=900),
                    rate=Decimal("0.0001"),
                ),
            ]
        )

    deleted = await apply_retention(database, now=now)

    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(MarketTicker)) == 1
        assert await session.scalar(select(func.count()).select_from(OpenInterestHistory)) == 1
        assert await session.scalar(select(func.count()).select_from(JobRun)) == 1
        assert await session.scalar(select(func.count()).select_from(TelegramDelivery)) == 2
        # 20d INFO pruned; 20d ERROR + new RETENTION_APPLIED INFO remain.
        assert await session.scalar(select(func.count()).select_from(SystemEvent)) == 2
        assert await session.scalar(select(func.count()).select_from(ATLHistoricalCandle)) == 1
        assert await session.scalar(select(func.count()).select_from(FundingHistory)) == 1
        # Cursor state is never touched by retention.
        session.add(RuntimeState(key="rotation_cursor:atl-monitor", value={"next_after_id": 5}))
    assert deleted["tickers"] == 1
    assert deleted["open_interest"] == 1
    assert deleted["job_runs"] == 1
    assert deleted["telegram_terminal"] == 1

    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(RuntimeState)) == 1
