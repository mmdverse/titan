from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from titan.db.models import ATLAlert, ATLContractState, MarketCandle, MarketTicker
from titan.exchange.toobit.schemas import Candle
from titan.modules.atl.engine import atl_history_inventory, scan_atl_contract


class StubToobit:
    def __init__(self, daily_pages=None, live=None, price="8.8"):
        self.daily_pages = list(daily_pages or [])
        self.live = list(live or [])
        self.price = price

    async def klines(self, symbol, interval, **kwargs):
        if interval == "1d":
            return self.daily_pages.pop(0) if self.daily_pages else []
        return self.live

    async def tickers(self, symbol):
        return [{"lastPrice": self.price}]


def persist_live_data(
    session, contract_id: int, symbol: str, candles: list[Candle], now: datetime, price: str
) -> None:
    session.add(
        MarketTicker(
            contract_id=contract_id,
            observed_at=now,
            last_price=Decimal(price),
            is_stale=False,
            quality_flags=[],
        )
    )
    for item in candles:
        session.add(
            MarketCandle(
                contract_id=contract_id,
                timeframe=item.timeframe,
                open_time=item.open_time,
                close_time=item.close_time,
                open=item.open,
                high=item.high,
                low=item.low,
                close=item.close,
                volume=item.volume,
                quote_volume=item.quote_volume,
                trade_count=item.trade_count,
                taker_buy_base_volume=item.taker_buy_base_volume,
                taker_buy_quote_volume=item.taker_buy_quote_volume,
                is_closed=item.is_closed,
                quality_flags=[],
                source="test",
            )
        )


def candle(symbol: str, timeframe: str, opened: datetime, low: str, close: str) -> Candle:
    interval = timedelta(days=1) if timeframe == "1d" else timedelta(minutes=1)
    return Candle(
        symbol=symbol,
        timeframe=timeframe,
        open_time=opened,
        close_time=opened + interval,
        open=Decimal(close),
        high=Decimal(close),
        low=Decimal(low),
        close=Decimal(close),
        volume=Decimal("100"),
        quote_volume=None,
        trade_count=None,
        taker_buy_base_volume=None,
        taker_buy_quote_volume=None,
        is_closed=True,
    )


@pytest.mark.asyncio
async def test_bootstrap_from_daily_history_then_confirm_new_live_atl(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    oldest = datetime(2026, 11, 30, tzinfo=UTC)
    day1, day2 = (
        candle("ATL-SWAP-USDT", "1d", oldest, "10", "11"),
        candle("ATL-SWAP-USDT", "1d", oldest + timedelta(days=1), "9", "10"),
    )
    wick = candle("ATL-SWAP-USDT", "1m", now - timedelta(minutes=3), "8.5", "9.1")
    close_below = candle("ATL-SWAP-USDT", "1m", now - timedelta(minutes=2), "8.2", "8.4")
    client = StubToobit([[day1, day2], []], [wick, close_below])
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-SWAP-USDT")
        contract.listed_at = oldest
        persist_live_data(session, contract.id, contract.symbol, [wick, close_below], now, "8.8")
        first = await scan_atl_contract(session, client, contract, now=now)
        assert first["status"] == "BOOTSTRAPPING"
        assert first["atl"] == Decimal("9")
        second = await scan_atl_contract(session, client, contract, now=now)
        assert second["status"] == "READY"
        third = await scan_atl_contract(session, client, contract, now=now)
        assert third["status"] == "READY"
        events = (
            await session.scalars(
                __import__("sqlalchemy")
                .select(ATLAlert)
                .where(ATLAlert.contract_id == contract.id)
                .order_by(ATLAlert.id)
            )
        ).all()
        assert len(events) == 2
        assert [event.event_type for event in events] == ["ATL_POTENTIAL_BREAK", "ATL_CONFIRMED"]
        assert Decimal(events[0].details["penetration_low"]) == Decimal("8.5")
        assert events[1].previous_atl == Decimal("9")
        assert abs(events[1].new_atl - Decimal("8.2")) < Decimal("0.000000000001")
        assert events[0].history_is_complete is True
        inventory = await atl_history_inventory(session)
        assert inventory["eligible_contracts"] == 1
        assert inventory["coverage_by_status"]["READY"] == 1


@pytest.mark.asyncio
async def test_history_with_gaps_is_never_reported_as_definitive_atl(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    start = datetime(2026, 11, 20, tzinfo=UTC)
    rows = [
        candle("ATL-GAP-SWAP-USDT", "1d", start, "10", "11"),
        candle("ATL-GAP-SWAP-USDT", "1d", start + timedelta(days=4), "9", "10"),
    ]
    client = StubToobit([rows, []])
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-GAP-SWAP-USDT")
        await scan_atl_contract(session, client, contract, now=now)
        report = await scan_atl_contract(session, client, contract, now=now)
        assert report["status"] == "PARTIAL"
        assert report["history_complete"] is False
        state = await session.scalar(
            __import__("sqlalchemy")
            .select(ATLContractState)
            .where(ATLContractState.contract_id == contract.id)
        )
        assert state is not None and state.history_has_gaps is True


@pytest.mark.asyncio
async def test_missing_history_does_not_claim_atl(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    now = datetime.now(tz=UTC)
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-NODATA-SWAP-USDT")
        result = await scan_atl_contract(session, StubToobit([[]]), contract, now=now)
        assert result["status"] == "HISTORY_UNAVAILABLE"
        assert result["atl"] is None
        assert not (await session.scalars(__import__("sqlalchemy").select(ATLAlert))).all()


@pytest.mark.asyncio
async def test_contract_metadata_change_resets_history_without_merging(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    now = datetime.now(tz=UTC)
    aligned_now = now.replace(hour=0, minute=0, second=0, microsecond=0)
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-RELIST-SWAP-USDT")
        client = StubToobit([[candle(contract.symbol, "1d", aligned_now - timedelta(days=1), "4", "5")]])
        await scan_atl_contract(session, client, contract, now=now)
        state = await session.scalar(
            __import__("sqlalchemy")
            .select(ATLContractState)
            .where(ATLContractState.contract_id == contract.id)
        )
        assert state is not None and state.atl_price == Decimal("4")
        fingerprint = state.contract_fingerprint
        contract.contract_size = Decimal("10")
        reset = await scan_atl_contract(
            session,
            StubToobit([[candle(contract.symbol, "1d", aligned_now - timedelta(days=2), "6", "7")]]),
            contract,
            now=now,
        )
        assert reset["status"] == "BOOTSTRAPPING"
        assert state.contract_fingerprint != fingerprint
        assert state.atl_price == Decimal("6")


@pytest.mark.asyncio
async def test_unconfirmed_breach_is_distinct_and_deduplicated(database) -> None:
    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    start = datetime(2026, 11, 30, tzinfo=UTC)
    seed = candle("ATL-BREACH-SWAP-USDT", "1d", start, "9", "10")
    client = StubToobit([[seed], [], []], price="8.7")
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-BREACH-SWAP-USDT")
        persist_live_data(session, contract.id, contract.symbol, [], now, "8.7")
        await scan_atl_contract(session, client, contract, now=now)
        await scan_atl_contract(session, client, contract, now=now)
        first = await scan_atl_contract(session, client, contract, now=now)
        second = await scan_atl_contract(session, client, contract, now=now)
        assert first["events"]
        assert second["events"] == []
        event_rows = (await session.scalars(select(ATLAlert))).all()
        assert len(event_rows) == 1
        assert event_rows[0].event_type == "ATL_POTENTIAL_BREAK"
        assert event_rows[0].history_is_complete is False


@pytest.mark.asyncio
async def test_historical_daily_bars_are_persisted_per_contract_fingerprint(database) -> None:
    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract
    from titan.db.models import ATLHistoricalCandle

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    start = datetime(2026, 11, 30, tzinfo=UTC)
    rows = [
        candle("ATL-STORE-SWAP-USDT", "1d", start, "12", "13"),
        candle("ATL-STORE-SWAP-USDT", "1d", start + timedelta(days=1), "11", "12"),
    ]
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-STORE-SWAP-USDT")
        await scan_atl_contract(session, StubToobit([rows]), contract, now=now)
        stored = (await session.scalars(select(ATLHistoricalCandle))).all()
        assert len(stored) == 2
        assert {row.low for row in stored} == {Decimal("11"), Decimal("12")}


@pytest.mark.asyncio
async def test_atl_history_retries_after_temporary_api_unavailability(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    start = datetime(2026, 11, 30, tzinfo=UTC)
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-RECOVERY-SWAP-USDT")
        client = StubToobit([[], [candle(contract.symbol, "1d", start, "20", "21")]])
        failed = await scan_atl_contract(session, client, contract, now=now)
        retried = await scan_atl_contract(session, client, contract, now=now)
        assert failed["status"] == "HISTORY_UNAVAILABLE"
        assert retried["status"] == "BOOTSTRAPPING"
        assert retried["atl"] == Decimal("20")
