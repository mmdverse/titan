from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from tests.unit.test_entry_policy_24h import _bar, _candidate
from tests.unit.test_expanded_engines import _contract
from titan.db.models import MarketCandle, ShortTermSignal
from titan.modules.short_term.service import SetupCandidate, _persist_candidate, update_short_term_lifecycle


@pytest.mark.asyncio
async def test_live_one_minute_lifecycle_catches_target_without_writing_shared_candles(database):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    start = now - timedelta(minutes=3)
    async with database.session() as session:
        contract = await _contract(session, symbol="FAST-LIVE-SWAP-USDT")
        row = await _persist_candidate(session, contract, _candidate(start))
        row.notified_at = start
        await session.flush()
        signal_id = row.id
        contract_id = contract.id

    class Client:
        async def klines(self, symbol, interval, **kwargs):
            assert interval == "1m" and symbol == "FAST-LIVE-SWAP-USDT"
            return [
                _bar(contract_id, start, 100, 103, 102, 101),
                _bar(contract_id, start + timedelta(minutes=1), 101, 106, 101, 105),
                _bar(contract_id, start + timedelta(minutes=2), 104, 106, 105, 105),
            ]

    live = {contract_id: await Client().klines("FAST-LIVE-SWAP-USDT", "1m")}
    result = await update_short_term_lifecycle(
        database, now=now, live_candles=live, only_notified_1m=True
    )
    assert [item["status"] for item in result["transitions"]] == ["TP1_HIT"]
    async with database.session() as session:
        row = await session.get(ShortTermSignal, signal_id)
        assert row.status == "TP1_HIT"
        assert await session.scalar(select(func.count()).select_from(MarketCandle)) == 0
    again = await update_short_term_lifecycle(database, now=now, live_candles=live, only_notified_1m=True)
    assert again["transitions"] == []


@pytest.mark.asyncio
async def test_live_gap_or_failure_never_skips_unknown_history(database):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    start = now - timedelta(minutes=3)
    async with database.session() as session:
        contract = await _contract(session, symbol="FAST-GAP-SWAP-USDT")
        row = await _persist_candidate(session, contract, _candidate(start))
        row.notified_at = start
        await session.flush()
        signal_id = row.id
        contract_id = contract.id

    class Client:
        async def klines(self, symbol, interval, **kwargs):
            return [_bar(contract_id, start + timedelta(minutes=1), 99, 116, 100, 115)]

    live = {contract_id: await Client().klines("FAST-GAP-SWAP-USDT", "1m")}
    result = await update_short_term_lifecycle(
        database, now=now, live_candles=live, only_notified_1m=True
    )
    assert result["transitions"] == []
    async with database.session() as session:
        row = await session.get(ShortTermSignal, signal_id)
        assert row.status == "NEW"
        assert datetime.fromisoformat(row.context["lifecycle_checkpoint_v1"]["next_open"]) == start


@pytest.mark.asyncio
async def test_live_incomplete_bar_does_not_trigger_or_advance_checkpoint(database):
    now = datetime.now(UTC).replace(second=30, microsecond=0)
    start = now.replace(second=0)
    async with database.session() as session:
        contract = await _contract(session, symbol="OPEN-BAR-SWAP-USDT")
        row = await _persist_candidate(session, contract, _candidate(start))
        row.notified_at = start
        await session.flush()
        signal_id = row.id
        bar = _bar(contract.id, start, 99, 116, 100, 115)
        bar.is_closed = False
        contract_id = contract.id
    result = await update_short_term_lifecycle(
        database, now=now, live_candles={contract_id: [bar]}, only_notified_1m=True
    )
    assert result["transitions"] == []
    async with database.session() as session:
        row = await session.get(ShortTermSignal, signal_id)
        assert row.status == "NEW"
        assert datetime.fromisoformat(row.context["lifecycle_checkpoint_v1"]["next_open"]) == start


@pytest.mark.asyncio
async def test_fast_job_prefetches_without_writing_and_ignores_exchange_failure(
    database, settings, monkeypatch
):
    from titan.modules.notifications import lifecycle_outbox
    from titan.modules.short_term import service
    from titan.workers.jobs import run_fast_short_term_lifecycle

    now = datetime.now(UTC).replace(second=0, microsecond=0)
    async with database.session() as session:
        contract = await _contract(session, symbol="FAST-JOB-SWAP-USDT")
        row = await _persist_candidate(session, contract, _candidate(now))
        row.notified_at = now
        await session.flush()
        contract_id = contract.id
    fetched = []
    captured = []

    class Client:
        async def klines(self, symbol, interval, **kwargs):
            fetched.append((symbol, interval, kwargs["limit"]))
            raise RuntimeError("exchange unavailable")

    async def fake_update(database, **kwargs):
        captured.append(kwargs)
        return {"checked": 0, "transitions": []}

    async def fake_dispatch(*args, **kwargs):
        return {"examined": 0, "results": []}

    monkeypatch.setattr(service, "update_short_term_lifecycle", fake_update)
    monkeypatch.setattr(lifecycle_outbox, "dispatch_pending_lifecycle_events", fake_dispatch)
    result = await run_fast_short_term_lifecycle(database, settings, Client())
    assert fetched == [("FAST-JOB-SWAP-USDT", "1m", 80)]
    assert captured[0]["live_candles"] == {contract_id: []}
    assert captured[0]["only_notified_1m"] is True
    assert result["notifications"]["examined"] == 0
