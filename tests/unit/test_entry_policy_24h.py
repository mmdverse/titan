from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tests.unit.test_expanded_engines import _contract
from titan.db.models import MarketCandle, ShortTermSignal
from titan.modules.short_term.engine import SetupCandidate
from titan.modules.short_term.service import _persist_candidate, update_short_term_lifecycle


def _bar(contract_id, t, low, high, opening, closing):
    return MarketCandle(
        contract_id=contract_id,
        timeframe="1m",
        open_time=t,
        close_time=t + timedelta(minutes=1),
        open=Decimal(str(opening)),
        high=Decimal(str(high)),
        low=Decimal(str(low)),
        close=Decimal(str(closing)),
        volume=Decimal("100"),
        is_closed=True,
        quality_flags=[],
        source="test",
    )


def _candidate(start):
    return SetupCandidate(
        timeframe="1m",
        setup="BREAKOUT",
        direction="LONG",
        score=80,
        signal_time=start,
        expires_at=start + timedelta(hours=24),
        entry_low=100,
        entry_high=101,
        stop_loss=90,
        tp1=105,
        tp2=110,
        tp3=115,
        risk_reward=2,
        reasons=[],
        indicators={},
        context={"entry_policy": "INVALIDATION_OR_24H_V1"},
    )


@pytest.mark.asyncio
async def test_entry_waits_over_one_hour_then_tracks_target(database):
    start = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=90)
    async with database.session() as session:
        contract = await _contract(session, symbol="WAIT-SWAP-USDT")
        row = await _persist_candidate(session, contract, _candidate(start))
        assert row is not None
        await session.flush()
        signal_id = row.id
        for i in range(70):
            session.add(_bar(contract.id, start + timedelta(minutes=i), 102, 103, 102, 103))
        session.add(_bar(contract.id, start + timedelta(minutes=70), 100, 102, 102, 101))
        session.add(_bar(contract.id, start + timedelta(minutes=71), 101, 106, 101, 105))
    result = await update_short_term_lifecycle(database, now=start + timedelta(minutes=90))
    assert result["activated"] == 1
    assert any(x["status"] == "TP1_HIT" for x in result["transitions"])
    async with database.session() as session:
        row = await session.get(ShortTermSignal, signal_id)
        assert row.status == "TP1_HIT"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("direction", "low", "high", "opening", "closing"),
    [("LONG", 87, 89, 88, 88), ("SHORT", 111, 113, 112, 112)],
)
async def test_pre_entry_stop_invalidates_without_claiming_fill(
    database, direction, low, high, opening, closing
):
    start = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=2)
    candidate = _candidate(start)
    from dataclasses import replace

    if direction == "SHORT":
        candidate = replace(candidate, direction="SHORT", stop_loss=110, tp1=95, tp2=92, tp3=88)
    async with database.session() as session:
        contract = await _contract(session, symbol="INVALID-SWAP-USDT")
        row = await _persist_candidate(session, contract, candidate)
        assert row is not None
        await session.flush()
        signal_id = row.id
        session.add(_bar(contract.id, start, low, high, opening, closing))
    result = await update_short_term_lifecycle(database, now=start + timedelta(minutes=2))
    assert result["activated"] == 0
    assert [e["status"] for e in result["transitions"]] == ["INVALIDATED"]
    async with database.session() as session:
        row = await session.get(ShortTermSignal, signal_id)
        assert row.status == "INVALIDATED"


@pytest.mark.asyncio
async def test_activated_signal_keeps_tracking_after_24h(database):
    from dataclasses import replace

    start = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=5)
    async with database.session() as session:
        contract = await _contract(session, symbol="AFTER-TTL-SWAP-USDT")
        row = await _persist_candidate(
            session, contract, replace(_candidate(start), expires_at=start + timedelta(minutes=1))
        )
        assert row is not None
        await session.flush()
        signal_id = row.id
        session.add(_bar(contract.id, start, 100, 102, 101, 101))
        session.add(_bar(contract.id, start + timedelta(minutes=1), 101, 106, 101, 105))
    await update_short_term_lifecycle(database, now=start + timedelta(minutes=3))
    async with database.session() as session:
        row = await session.get(ShortTermSignal, signal_id)
        assert row is not None and row.status == "TP1_HIT"


@pytest.mark.asyncio
async def test_new_signal_expires_at_24h_only_with_complete_history(database):
    from dataclasses import replace

    start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=25)
    async with database.session() as session:
        contract = await _contract(session, symbol="TTL-SWAP-USDT")
        candidate = replace(_candidate(start), timeframe="1h")
        row = await _persist_candidate(session, contract, candidate)
        assert row is not None
        await session.flush()
        signal_id = row.id
        for i in range(24):
            t = start + timedelta(hours=i)
            candle = _bar(contract.id, t, 102, 103, 102, 103)
            candle.timeframe = "1h"
            candle.close_time = t + timedelta(hours=1)
            session.add(candle)
    result = await update_short_term_lifecycle(database, now=start + timedelta(hours=25))
    assert result["expired"] == 1 and result["activated"] == 0
    async with database.session() as session:
        row = await session.get(ShortTermSignal, signal_id)
        assert row is not None and row.status == "EXPIRED"


@pytest.mark.asyncio
async def test_stop_in_delivery_bar_is_uncertain_not_fake_stop_outcome(database):
    from sqlalchemy import select

    from titan.db.models import ShortTermLifecycleEvent

    start = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=2)
    async with database.session() as session:
        contract = await _contract(session, symbol="AMBIGUOUS-SWAP-USDT")
        row = await _persist_candidate(session, contract, _candidate(start))
        assert row is not None
        row.notified_at = start + timedelta(seconds=30)
        await session.flush()
        signal_id = row.id
        session.add(_bar(contract.id, start, 89, 102, 101, 91))
    result = await update_short_term_lifecycle(database, now=start + timedelta(minutes=2))
    assert result["activated"] == 0 and result["stopped"] == 0
    async with database.session() as session:
        row = await session.get(ShortTermSignal, signal_id)
        assert row is not None and row.status == "INVALIDATED"
        assert row.context["lifecycle_uncertain_entry"] == "STOP_IN_DELIVERY_BAR"
        events = (await session.scalars(select(ShortTermLifecycleEvent))).all()
        assert len(events) == 1 and events[0].status == "INVALIDATED"


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
async def test_same_bar_entry_and_target_is_not_proven_profit(database, direction):
    from dataclasses import replace

    start = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=4)
    candidate = _candidate(start)
    if direction == "SHORT":
        candidate = replace(candidate, direction="SHORT", stop_loss=110, tp1=95, tp2=90, tp3=85)
    async with database.session() as session:
        contract = await _contract(session, symbol=f"AMBIG-TARGET-{direction}-SWAP-USDT")
        row = await _persist_candidate(session, contract, candidate)
        assert row is not None
        row.notified_at = start
        await session.flush()
        signal_id = row.id
        if direction == "LONG":
            session.add(_bar(contract.id, start, 99, 116, 115, 100))
        else:
            session.add(_bar(contract.id, start, 84, 102, 85, 101))
    await update_short_term_lifecycle(database, now=start + timedelta(minutes=2))
    async with database.session() as session:
        row = await session.get(ShortTermSignal, signal_id)
        assert row is not None and row.status == "TP3_HIT"
        assert row.context["lifecycle_uncertain_entry"] == "ENTRY_AND_TARGET_SAME_BAR"
