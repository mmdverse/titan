from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from tests.unit.test_entry_policy_24h import _candidate
from tests.unit.test_expanded_engines import _contract
from titan.db.models import ShortTermLifecycleEvent, TelegramDelivery
from titan.modules.notifications import lifecycle_outbox
from titan.modules.short_term.service import SetupCandidate, _persist_candidate


@pytest.mark.asyncio
async def test_delivered_origin_priority_ahead_of_old_suppressed_backlog(database, settings, monkeypatch):
    now = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=1)
    async with database.session() as session:
        ids = []
        for i in range(4):
            contract = await _contract(session, symbol=f"PRIORITY-{i}-SWAP-USDT")
            row = await _persist_candidate(session, contract, _candidate(now))
            await session.flush()
            ids.append(row.id)
            session.add(ShortTermLifecycleEvent(
                signal_id=row.id, previous_status="ACTIVE", status="TP1_HIT", dispatch_status="PENDING"
            ))
        session.add(TelegramDelivery(
            dedupe_key="priority-origin:123", chat_id="123", message_type="SHORT_TERM_SIGNAL",
            payload={"signal_id": ids[-1]}, status="SENT", attempts=1, telegram_message_id="1234"
        ))
    calls = []

    async def fake_notify(session, settings, **kwargs):
        calls.append(kwargs["signal_id"])
        return {"status": "PROCESSED"}

    monkeypatch.setattr(lifecycle_outbox, "notify_short_term_transition", fake_notify)
    result = await lifecycle_outbox.dispatch_pending_lifecycle_events(database, settings, limit=1)
    assert result["examined"] == 1
    assert calls == [ids[-1]]
    async with database.session() as session:
        event = await session.scalar(select(ShortTermLifecycleEvent).where(
            ShortTermLifecycleEvent.signal_id == ids[-1]
        ))
        assert event.dispatch_status == "DISPATCHED"


@pytest.mark.asyncio
async def test_recent_delivered_outcomes_precede_old_delivered_backlog(database, settings, monkeypatch):
    now = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=1)
    async with database.session() as session:
        ids = []
        for i in range(2):
            contract = await _contract(session, symbol=f"RECENT-{i}-SWAP-USDT")
            row = await _persist_candidate(session, contract, _candidate(now))
            await session.flush()
            ids.append(row.id)
            session.add(ShortTermLifecycleEvent(
                signal_id=row.id, previous_status="ACTIVE", status="TP1_HIT", dispatch_status="PENDING"
            ))
            session.add(TelegramDelivery(
                dedupe_key=f"recent-{i}:123", chat_id="123", message_type="SHORT_TERM_SIGNAL",
                payload={"signal_id": row.id}, status="SENT", attempts=1, telegram_message_id="1234",
                sent_at=now - timedelta(days=10 if i == 0 else 0),
            ))
    calls = []

    async def fake_notify(session, settings, **kwargs):
        calls.append(kwargs["signal_id"])
        return {"status": "PROCESSED"}

    monkeypatch.setattr(lifecycle_outbox, "notify_short_term_transition", fake_notify)
    await lifecycle_outbox.dispatch_pending_lifecycle_events(database, settings, limit=1)
    assert calls == [ids[1]]
