from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from titan.db.models import JobRun, MarketCandle
from titan.workers.jobs import _overdue_market_timeframes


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


def run(observed, frames, *, failed=0, status="SUCCESS"):
    return JobRun(
        job_name="shared-market-data", started_at=observed, status=status,
        details={"result": {"observed_at": observed.isoformat(), "timeframes": frames, "failed": failed}},
    )


@pytest.mark.asyncio
async def test_catches_up_missed_boundaries_after_long_sync(database):
    now = datetime(2026, 1, 1, 12, 14, tzinfo=UTC)
    async with database.session() as session:
        session.add(run(now - timedelta(minutes=8), ["1m", "3m", "5m", "1h"]))
    assert await _overdue_market_timeframes(database, ("1m", "3m", "5m", "1h"), now) == (
        "1m", "3m", "5m"
    )


@pytest.mark.asyncio
async def test_failed_incomplete_or_future_runs_cannot_certify_freshness(database):
    now = datetime(2026, 1, 1, 12, 14, 45, tzinfo=UTC)
    async with database.session() as session:
        session.add(run(now - timedelta(minutes=1), ["1m", "5m"]))
        session.add(run(now - timedelta(seconds=1), ["1m", "5m"], failed=1))
        session.add(run(now + timedelta(minutes=1), ["1m", "5m"]))
    assert await _overdue_market_timeframes(database, ("1m", "5m", "1h"), now) == ("1h", "1m")


@pytest.mark.asyncio
async def test_partial_failure_does_not_discard_other_timeframe_success(database):
    now = datetime(2026, 1, 1, 12, 14, 45, tzinfo=UTC)
    partial = run(now - timedelta(seconds=1), ["1m", "5m"], failed=1)
    partial.details["result"]["failed_timeframes"] = ["1m"]
    async with database.session() as session:
        session.add(partial)
    assert await _overdue_market_timeframes(database, ("1m", "5m"), now) == ("1m",)


@pytest.mark.asyncio
async def test_batch_is_bounded_and_oldest_overdue_timeframes_precede_due(database, settings, monkeypatch):
    from titan.modules.market_data import shared
    from titan.workers import jobs

    now = datetime(2026, 1, 1, 12, 14, tzinfo=UTC)
    async with database.session() as session:
        session.add(run(now - timedelta(hours=2), ["5m", "15m"]))
        session.add(run(now - timedelta(minutes=5), ["1m", "3m", "30m", "1h", "4h", "1d"]))

    async def no_missing(*args):
        return ()

    calls = []

    async def fake_sync(database, client, settings, *, timeframes, target_bars, now):
        calls.append(timeframes)
        return {"timeframes": list(timeframes), "failed": 0}

    monkeypatch.setattr(jobs, "_missing_timeframes", no_missing)
    monkeypatch.setattr(shared, "sync_shared_market_candles", fake_sync)
    await jobs.sync_shared_market_data(database, None, settings, now=now)
    assert calls == [("1m", "5m", "15m")]
    calls.clear()
    await jobs.sync_shared_market_data(database, None, settings, now=now, force_all=True)
    assert len(calls[0]) == 8


@pytest.mark.asyncio
async def test_missing_coverage_ignores_inactive_contract_candles(database):
    from tests.unit.test_expanded_engines import _contract
    from titan.workers.jobs import _missing_timeframes

    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    async with database.session() as session:
        active = await _contract(session, symbol="ACTIVE-TEST-SWAP-USDT")
        inactive = await _contract(session, symbol="INACTIVE-TEST-SWAP-USDT")
        active.is_active = True
        inactive.is_active = False
        session.add(_bar(inactive.id, now, 99, 102, 100, 101))
    assert await _missing_timeframes(database, ("1m",)) == ("1m",)
