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
        # only the confirmed new low exists — the unconfirmed penetration (wick)
        # records nothing (owner policy: near/probable chatter removed)
        assert len(events) == 1
        assert [event.event_type for event in events] == ["ATL_CONFIRMED"]
        assert events[0].previous_atl == Decimal("9")
        assert abs(events[0].new_atl - Decimal("8.2")) < Decimal("0.000000000001")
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
async def test_unconfirmed_breach_records_nothing(database) -> None:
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
        # an unconfirmed live penetration ("شاید") records nothing at all —
        # no rows, no events (owner policy 2026-12-11)
        assert first["events"] == []
        assert second["events"] == []
        event_rows = (await session.scalars(select(ATLAlert))).all()
        assert event_rows == []
        # the READY verdict still works (exhausted exchange history boundary)
        assert first["status"] == "READY"
        assert first["history_complete"] is True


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


@pytest.mark.asyncio
async def test_exhausted_history_without_listing_becomes_ready_with_distinct_reason(
    database,
) -> None:
    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    start = datetime(2026, 11, 30, tzinfo=UTC)
    seed = candle("ATL-EXH-SWAP-USDT", "1d", start, "10", "11")
    client = StubToobit([[seed], []])
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-EXH-SWAP-USDT")
        assert contract.listed_at is None
        await scan_atl_contract(session, client, contract, now=now)
        report = await scan_atl_contract(session, client, contract, now=now)
        assert report["status"] == "READY"
        assert report["history_complete"] is True
        state = await session.scalar(
            select(ATLContractState).where(ATLContractState.contract_id == contract.id)
        )
        assert state is not None
        assert (state.details or {})["history_completeness_reason"] == "EXCHANGE_HISTORY_EXHAUSTED"


@pytest.mark.asyncio
async def test_listed_contract_still_requires_reaching_listing_start(database) -> None:
    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    # Exchange history starts AFTER the contract's listing date: never claim verified ATL.
    start = datetime(2026, 6, 1, tzinfo=UTC)
    seed = candle("ATL-LATE-SWAP-USDT", "1d", start, "10", "11")
    client = StubToobit([[seed], []])
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-LATE-SWAP-USDT")
        contract.listed_at = datetime(2024, 1, 1, tzinfo=UTC)
        await scan_atl_contract(session, client, contract, now=now)
        report = await scan_atl_contract(session, client, contract, now=now)
        assert report["status"] == "PARTIAL"
        state = await session.scalar(
            select(ATLContractState).where(ATLContractState.contract_id == contract.id)
        )
        # listed_at is set, first_at (2026-06-01) > listed_at + 1 day => LISTING_START_NOT_REACHED
        assert (state.details or {})["history_completeness_reason"] == "LISTING_START_NOT_REACHED"


@pytest.mark.asyncio
async def test_legacy_partial_state_reevaluates_to_ready(database) -> None:
    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    seed = candle("ATL-REEV-SWAP-USDT", "1d", datetime(2026, 11, 30, tzinfo=UTC), "10", "11")
    client = StubToobit([[seed], [], []])
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-REEV-SWAP-USDT")
        await scan_atl_contract(session, client, contract, now=now)
        report = await scan_atl_contract(session, client, contract, now=now)
        assert report["status"] == "READY"
        # simulate a pre-fix PARTIAL state that had finished backfill
        state = await session.scalar(
            select(ATLContractState).where(ATLContractState.contract_id == contract.id)
        )
        state.status = "PARTIAL"
        await session.flush()
        report = await scan_atl_contract(session, client, contract, now=now)
        assert report["status"] == "READY"
        assert (state.details or {})["history_completeness_reason"] == "EXCHANGE_HISTORY_EXHAUSTED"
        assert (state.details or {}).get("ready_reevaluated_at")


@pytest.mark.asyncio
async def test_replay_events_are_recorded_but_never_dispatched(database) -> None:
    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    start = datetime(2026, 11, 30, tzinfo=UTC)
    seed = candle("ATL-REPLAY-SWAP-USDT", "1d", start, "10", "11")
    # 1m candles from a 45-minute-old backlog (beyond the 30-minute replay horizon)
    old_wick = candle("ATL-REPLAY-SWAP-USDT", "1m", now - timedelta(minutes=45), "9.5", "10.2")
    old_break = candle("ATL-REPLAY-SWAP-USDT", "1m", now - timedelta(minutes=44), "9.1", "9.4")
    client = StubToobit([[seed], []], [old_wick, old_break])
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-REPLAY-SWAP-USDT")
        persist_live_data(
            session, contract.id, contract.symbol, [old_wick, old_break], now, "9.4"
        )
        await scan_atl_contract(session, client, contract, now=now)
        await scan_atl_contract(session, client, contract, now=now)
        report = await scan_atl_contract(session, client, contract, now=now)
        assert report["events"] == []
        assert report["replay_events"] >= 1
        rows = (
            await session.scalars(
                select(ATLAlert).where(ATLAlert.contract_id == contract.id).order_by(ATLAlert.id)
            )
        ).all()
        assert rows
        assert all(row.details.get("replay") is True for row in rows)
        for row in rows:
            candle_open = datetime.fromisoformat(row.details["candle_time"])
            observed = row.observed_at
            expected = candle_open + timedelta(minutes=1)
            if observed.tzinfo is not None:
                observed = observed.replace(tzinfo=None)
            if expected.tzinfo is not None:
                expected = expected.replace(tzinfo=None)
            assert observed == expected


@pytest.mark.asyncio
async def test_fresh_1m_events_still_dispatch(database) -> None:
    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    start = datetime(2026, 11, 30, tzinfo=UTC)
    seed = candle("ATL-FRESH-SWAP-USDT", "1d", start, "10", "11")
    wick = candle("ATL-FRESH-SWAP-USDT", "1m", now - timedelta(minutes=2), "9.5", "10.2")
    break_ = candle("ATL-FRESH-SWAP-USDT", "1m", now - timedelta(minutes=1), "9.1", "9.4")
    client = StubToobit([[seed], []], [wick, break_])
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-FRESH-SWAP-USDT")
        persist_live_data(session, contract.id, contract.symbol, [wick, break_], now, "9.4")
        await scan_atl_contract(session, client, contract, now=now)
        await scan_atl_contract(session, client, contract, now=now)
        report = await scan_atl_contract(session, client, contract, now=now)
        assert report["events"]
        assert report["replay_events"] == 0
        rows = (await session.scalars(select(ATLAlert))).all()
        assert all(row.details.get("replay") is False for row in rows)


@pytest.mark.asyncio
async def test_listing_date_appearing_later_adopts_fingerprint_without_reset(
    database,
) -> None:
    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract
    from titan.modules.atl.engine import (
        _fingerprint_payload,
        contract_fingerprint,
        legacy_contract_fingerprints,
    )

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    aligned_now = now.replace(hour=0, minute=0, second=0, microsecond=0)
    seed = candle("ATL-ADOPT-SWAP-USDT", "1d", aligned_now - timedelta(days=1), "10", "11")
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-ADOPT-SWAP-USDT")
        await scan_atl_contract(session, StubToobit([[seed]]), contract, now=now)
        state = await session.scalar(
            select(ATLContractState).where(ATLContractState.contract_id == contract.id)
        )
        # emulate a pre-fix stored fingerprint (identity payload included listed_at, then None)
        legacy_unknown = _fingerprint_payload(contract, include_listed_at=True, listed_at_override=None)
        state.contract_fingerprint = legacy_unknown
        pages_before = state.history_pages
        atl_before = state.atl_price
        contract.listed_at = datetime(2026, 6, 1, tzinfo=UTC)
        assert contract_fingerprint(contract) != legacy_unknown
        assert legacy_unknown in legacy_contract_fingerprints(contract)
        await scan_atl_contract(session, StubToobit([[]]), contract, now=now)
        assert state.atl_price == atl_before
        assert state.contract_fingerprint == contract_fingerprint(contract)
        assert state.history_pages == pages_before  # no wipe, no re-bootstrap
        assert (state.details or {}).get("fingerprint_migration") == "LISTED_AT_REMOVED_FROM_IDENTITY"


@pytest.mark.asyncio
async def test_provisional_low_expires_when_price_recovers(database) -> None:
    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    seed = candle("ATL-PROV-SWAP-USDT", "1d", datetime(2026, 11, 30, tzinfo=UTC), "10", "11")
    wick = candle("ATL-PROV-SWAP-USDT", "1m", now - timedelta(minutes=4), "8.5", "10.2")
    recovery = candle("ATL-PROV-SWAP-USDT", "1m", now - timedelta(minutes=3), "9.9", "10.4")
    break_ = candle("ATL-PROV-SWAP-USDT", "1m", now - timedelta(minutes=2), "8.8", "9.6")
    client = StubToobit([[seed], []], [wick, recovery, break_])
    async with database.session() as session:
        contract = await _contract(session, symbol="ATL-PROV-SWAP-USDT")
        persist_live_data(
            session, contract.id, contract.symbol, [wick, recovery, break_], now, "9.6"
        )
        await scan_atl_contract(session, client, contract, now=now)
        await scan_atl_contract(session, client, contract, now=now)
        report = await scan_atl_contract(session, client, contract, now=now)
        state = await session.scalar(
            select(ATLContractState).where(ATLContractState.contract_id == contract.id)
        )
        assert state is not None
        assert state.provisional_low is None  # cleared by the recovery bar, not by the break
        break_events = [
            row
            for row in (
                await session.scalars(select(ATLAlert).where(ATLAlert.contract_id == contract.id))
            ).all()
            if row.event_type == "ATL_CONFIRMED"
        ]
        assert break_events, report
        assert abs(break_events[0].new_atl - Decimal("8.8")) < Decimal("1e-9")  # not the stale 8.5 wick


def test_atl_message_labels_exchange_exhausted_distinctly() -> None:
    from titan.modules.notifications.templates import atl_message

    exhausted = atl_message(
        event_type="ATL_CONFIRMED",
        symbol="ATL-SWAP-USDT",
        current_price="9.1",
        previous_atl="10",
        new_atl="9.0",
        history_first_at=datetime(2021, 1, 1, tzinfo=UTC),
        history_complete=True,
        timeframe="1m",
        tick_size=Decimal("0.01"),
        verification_reason="EXCHANGE_HISTORY_EXHAUSTED",
    )
    listed = atl_message(
        event_type="ATL_CONFIRMED",
        symbol="ATL-SWAP-USDT",
        current_price="9.1",
        previous_atl="10",
        new_atl="9.0",
        history_first_at=datetime(2021, 1, 1, tzinfo=UTC),
        history_complete=True,
        timeframe="1m",
        tick_size=Decimal("0.01"),
        verification_reason="COMPLETE_FROM_LISTING",
    )
    assert "تاریخچهٔ صرافی" in exhausted
    assert "ATL" not in exhausted.split("تاریخچهٔ صرافی")[0].split("\n")[0]
    assert "کف تاریخی جدید (ATL)" in listed
