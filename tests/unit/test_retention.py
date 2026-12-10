from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from titan.db.models import (
    ATLHistoricalCandle,
    Contract,
    FundingHistory,
    HunterTickStat,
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
async def test_retention_keeps_newest_2200_closed_4h_bars_and_prunes_older(database) -> None:
    now = datetime(2026, 12, 2, tzinfo=UTC)
    keep = 2200
    async with database.session() as session:
        contract = await _contract(session)
        # 2,260 4h bars ending 4h ago: oldest 60 exceed the 2,200-bar bound (376.7d > 270d floor,
        # so the bar bound dominates for 4h — the 1h floor of 240d now dominates its own bar bound).
        rows = [_candle(contract.id, "4h", now - timedelta(hours=4 * i)) for i in range(1, keep + 61)]
        session.add_all(rows)

    deleted = await apply_retention(database, now=now, policy=RetentionPolicy(batch_size=500))

    async with database.session() as session:
        remaining = (
            await session.scalars(
                select(MarketCandle.open_time)
                .where(MarketCandle.timeframe == "4h")
                .order_by(MarketCandle.open_time)
            )
        ).all()
    assert deleted["candles"] == 60
    assert len(remaining) == keep
    assert min(remaining).replace(tzinfo=UTC) == now - timedelta(hours=4 * keep)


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
async def test_retention_keeps_intraday_research_depth_within_day_floor(database) -> None:
    """Bars newer than the (research-depth) day floor survive even past the 2,200-bar bound.

    Intraday bars cannot be re-fetched from Toobit REST (shallow kline history), so the
    1m day floor (21d) must win over the bar floor for recent data while bars older
    than the floor are still pruned.
    """
    now = datetime(2026, 12, 2, tzinfo=UTC)
    async with database.session() as session:
        contract = await _contract(session)
        # Cluster A: 2,400 recent 1m bars (now-40h .. now) — all inside the 21d floor.
        session.add_all(
            [_candle(contract.id, "1m", now - timedelta(minutes=i)) for i in range(1, 2401)]
        )
        # Cluster B: 200 bars at ~22 days old — beyond the 21d floor.
        session.add_all(
            [
                _candle(contract.id, "1m", now - timedelta(days=22, minutes=i))
                for i in range(200)
            ]
        )

    deleted = await apply_retention(database, now=now, policy=RetentionPolicy(batch_size=500))

    async with database.session() as session:
        count = await session.scalar(select(func.count()).select_from(MarketCandle))
        oldest = await session.scalar(
            select(func.min(MarketCandle.open_time)).where(MarketCandle.timeframe == "1m")
        )
    assert deleted["candles"] == 200  # only the beyond-floor cluster is pruned
    assert count == 2400
    assert oldest is not None and oldest.replace(tzinfo=UTC) >= now - timedelta(days=21)


@pytest.mark.asyncio
async def test_retention_protects_open_paper_trade_window(database) -> None:
    now = datetime(2026, 12, 2, tzinfo=UTC)
    entry_time = now - timedelta(days=25)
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
        # 2,400 recent 1m bars + a 26d bar INSIDE the protected window (entry - 2d = 27d ago)
        # + a 28d bar before it. Without protection the 21d 1m floor would prune the 26d bar too.
        session.add_all([_candle(contract.id, "1m", now - timedelta(minutes=i)) for i in range(1, 2401)])
        session.add(_candle(contract.id, "1m", now - timedelta(days=26)))
        session.add(_candle(contract.id, "1m", now - timedelta(days=28)))
        protect = await protected_candle_since(session)

    assert protect == entry_time - timedelta(days=2)
    deleted = await apply_retention(database, now=now)

    async with database.session() as session:
        oldest = await session.scalar(select(func.min(MarketCandle.open_time)))
        count = await session.scalar(select(func.count()).select_from(MarketCandle))
    # Open-trade protection keeps everything since entry - 2d (incl. the 26d bar that the
    # research-depth floor alone would have pruned); only the 28d bar is eligible.
    assert deleted["candles"] == 1
    assert count == 2401
    assert oldest is not None and oldest.replace(tzinfo=UTC) == now - timedelta(days=26)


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


async def test_tick_stats_get_their_own_retention(database) -> None:
    """hunter_tick_stats (forward-only flow rows) is pruned at tick_stats_retention_days."""
    from titan.workers.retention import RetentionPolicy

    policy = RetentionPolicy()
    now = datetime.now(tz=UTC)
    old_time = now - timedelta(days=policy.tick_stats_retention_days + 1)
    keep_time = now - timedelta(days=policy.tick_stats_retention_days - 5)
    async with database.session() as session:
        session.add(
            HunterTickStat(
                contract_id=1, bucket_time=old_time, trade_count=1,
                open=Decimal("1"), high=Decimal("2"), low=Decimal("1"), close=Decimal("1.5"),
            )
        )
        session.add(
            HunterTickStat(
                contract_id=1, bucket_time=keep_time, trade_count=1,
                open=Decimal("1"), high=Decimal("2"), low=Decimal("1"), close=Decimal("1.5"),
            )
        )
        await session.commit()

    deleted = await apply_retention(database, now=now)
    assert deleted["hunter_tick_stats"] == 1

    async with database.session() as session:
        remaining = (await session.scalars(select(HunterTickStat))).all()
        assert len(remaining) == 1
