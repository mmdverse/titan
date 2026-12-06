from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from titan.modules.short_term.selection import RankedCandidate, rank_window, window_end, window_start


def candidate(signal_id, contract_id, direction, score, quality, time):
    return RankedCandidate(signal_id, contract_id, direction, Decimal(score), quality, time)


def test_window_uses_utc_and_is_half_open():
    t = datetime(2026, 1, 1, 1, 7, 59, tzinfo=timezone(timedelta(hours=1)))
    assert window_start(t) == datetime(2026, 1, 1, 0, 5, tzinfo=UTC)
    assert window_end(t) == datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
    with pytest.raises(ValueError):
        window_start(t.replace(tzinfo=None))


def test_top_three_overall_deduplicates_contract_and_breaks_ties():
    t = datetime(2026, 1, 1, tzinfo=UTC)
    choices = [
        candidate("a", 1, "LONG", "90", Decimal("80"), t),
        candidate("b", 1, "LONG", "89", Decimal("99"), t),
        candidate("c", 2, "LONG", "88", None, t),
        candidate("d", 3, "LONG", "88", Decimal("90"), t),
        candidate("e", 4, "LONG", "87", Decimal("100"), t),
        *[candidate(str(i), i, "SHORT", str(100 - i), None, t) for i in range(5, 10)],
    ]
    assert [x.signal_id for x in rank_window(choices)] == ["5", "6", "7"]
    assert rank_window(list(reversed(choices))) == rank_window(choices)


def test_reject_mixed_windows_and_duplicate_id():
    t = datetime(2026, 1, 1, tzinfo=UTC)
    c = candidate("x", 1, "LONG", "80", None, t)
    with pytest.raises(ValueError):
        rank_window([c, c])
    with pytest.raises(ValueError):
        rank_window([c, candidate("y", 2, "LONG", "80", None, t + timedelta(minutes=5))])


@pytest.mark.asyncio
async def test_selection_queue_commits_once_and_survives_new_session(database):
    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract
    from titan.db.models import ShortTermSelectionCandidate, ShortTermSelectionWindow
    from titan.modules.short_term.engine import SetupCandidate
    from titan.modules.short_term.selection import close_due_windows, enqueue_candidate
    from titan.modules.short_term.service import _persist_candidate

    start = datetime.now(UTC).replace(second=0, microsecond=0)
    async with database.session() as session:
        for i in range(5):
            contract = await _contract(session, symbol=f"SELECT-{i}-SWAP-USDT")
            setup = SetupCandidate(
                timeframe="1m",
                setup="BREAKOUT",
                direction="LONG",
                score=80 + i,
                signal_time=start,
                expires_at=start + timedelta(hours=1),
                entry_low=100,
                entry_high=101,
                stop_loss=90,
                tp1=105,
                tp2=110,
                tp3=115,
                risk_reward=2,
                reasons=[],
                indicators={},
            )
            signal = await _persist_candidate(session, contract, setup)
            assert signal is not None
            await session.flush()
            await enqueue_candidate(session, signal)
    async with database.session() as session:
        window = await session.scalar(select(ShortTermSelectionWindow))
        assert window is not None
        due = window.window_start.replace(tzinfo=UTC) + timedelta(minutes=5)
        winners = await close_due_windows(session, now=due)
        assert len(winners) == 3
    async with database.session() as session:
        assert await close_due_windows(session, now=due) == []
        candidates = (await session.scalars(select(ShortTermSelectionCandidate))).all()
        assert sum(c.state == "SELECTED" for c in candidates) == 3
        assert sum(c.state == "REJECTED" for c in candidates) == 2


def test_mixed_directions_compete_without_quota_and_empty_window_is_valid():
    t = datetime(2026, 1, 1, tzinfo=UTC)
    choices = [
        candidate("long1", 1, "LONG", "91", None, t),
        candidate("short1", 2, "SHORT", "90", None, t),
        candidate("long2", 3, "LONG", "89", None, t),
        candidate("short2", 4, "SHORT", "88", None, t),
    ]
    assert [x.signal_id for x in rank_window(choices)] == ["long1", "short1", "long2"]
    assert len(rank_window(choices[:2])) == 2
    assert rank_window([]) == []


@pytest.mark.asyncio
async def test_shared_rolling_reservations_apply_across_directions(database):
    from tests.unit.test_expanded_engines import _contract
    from titan.modules.short_term.engine import SetupCandidate
    from titan.modules.short_term.selection import enqueue_candidate, reserve_direction_slot
    from titan.modules.short_term.service import _persist_candidate

    now = datetime.now(UTC)
    async with database.session() as session:
        outcomes = []
        for i, direction in enumerate(("LONG", "SHORT", "LONG", "SHORT")):
            contract = await _contract(session, symbol=f"MIXED-{i}-SWAP-USDT")
            setup = SetupCandidate(
                setup="BREAKOUT",
                direction=direction,
                timeframe="1m",
                score=80,
                entry_low=99,
                entry_high=101,
                stop_loss=90 if direction == "LONG" else 110,
                tp1=105 if direction == "LONG" else 95,
                tp2=110 if direction == "LONG" else 90,
                tp3=115 if direction == "LONG" else 85,
                risk_reward=2,
                signal_time=now,
                expires_at=now + timedelta(hours=1),
                reasons=[],
                indicators={},
            )
            signal = await _persist_candidate(session, contract, setup)
            assert signal is not None
            await session.flush()
            await enqueue_candidate(session, signal)
            from sqlalchemy import select

            from titan.db.models import ShortTermSelectionCandidate

            queued = await session.scalar(
                select(ShortTermSelectionCandidate).where(ShortTermSelectionCandidate.signal_id == signal.id)
            )
            assert queued is not None
            outcomes.append(await reserve_direction_slot(session, queued, signal, now=now))
        assert outcomes == [True, True, True, False]
