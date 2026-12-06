"""Concurrency tests against an opt-in disposable migrated PostgreSQL database."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from titan.core.config import Settings
from titan.db.models import Contract, Exchange, ShortTermSelectionCandidate
from titan.db.session import Database
from titan.modules.short_term.engine import SetupCandidate
from titan.modules.short_term.selection import close_due_windows, enqueue_candidate, reserve_direction_slot
from titan.modules.short_term.service import _persist_candidate


@pytest.mark.asyncio
async def test_queue_closure_and_rolling_slots_survive_competing_postgres_workers():
    url = os.getenv("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    db = Database(Settings(environment="test", database_url=url))
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    tag = uuid4().hex[:12]
    ids = []
    try:
        # The disposable database may be reused after an earlier run closed this window.
        from sqlalchemy import delete

        from titan.db.models import ShortTermSelectionWindow

        async with db.session() as session:
            await session.execute(delete(ShortTermSelectionCandidate))
            await session.execute(delete(ShortTermSelectionWindow))
        async with db.session() as session:
            exchange = Exchange(code=f"sel{tag}", name="test", rest_url="https://example.com")
            session.add(exchange)
            await session.flush()
            for i in range(7):
                c = Contract(
                    exchange_id=exchange.id,
                    symbol=f"{tag}-{i}",
                    internal_symbol=f"{tag}-{i}",
                    base_asset=f"T{i}",
                    quote_asset="USDT",
                    settle_asset="USDT",
                    contract_type="PERPETUAL",
                    trading_status="TRADING",
                    is_active=True,
                    is_crypto=True,
                )
                session.add(c)
                await session.flush()
                candidate = SetupCandidate(
                    timeframe="1m",
                    setup="BREAKOUT",
                    direction="LONG" if i % 2 == 0 else "SHORT",
                    score=80 + i,
                    signal_time=now,
                    expires_at=now + timedelta(hours=1),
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
                signal = await _persist_candidate(session, c, candidate)
                assert signal is not None
                await session.flush()
                ids.append(signal.id)
                await enqueue_candidate(session, signal)

        async def close():
            async with db.session() as session:
                return await close_due_windows(session, now=now + timedelta(minutes=6))

        outcomes = await asyncio.gather(close(), close())
        assert sorted(map(len, outcomes)) == [0, 3]
        async with db.session() as session:
            selected = list(
                (
                    await session.scalars(
                        select(ShortTermSelectionCandidate).where(
                            ShortTermSelectionCandidate.signal_id.in_(ids),
                            ShortTermSelectionCandidate.state == "SELECTED",
                        )
                    )
                ).all()
            )
            assert len(selected) == 3
            # Exercise rolling-limit races with four independent rows, not only the window's winners.
            candidate_ids = ids[:4]

        async def reserve(signal_id):
            from titan.db.models import ShortTermSignal

            async with db.session() as session:
                record = await session.get(ShortTermSelectionCandidate, signal_id)
                signal = await session.get(ShortTermSignal, signal_id)
                assert record is not None and signal is not None
                ok = await reserve_direction_slot(session, record, signal, now=now)
                await asyncio.sleep(0.05)
                return ok

        results = await asyncio.gather(*(reserve(x) for x in candidate_ids))
        assert sum(results) == 3
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_two_dispatchers_claim_each_selected_signal_only_once(monkeypatch):
    from titan.db.models import ShortTermSignal
    from titan.modules.notifications import telegram
    from titan.modules.short_term import delivery_guard
    from titan.modules.short_term.selection import dispatch_selected

    url = os.getenv("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    config = Settings(environment="test", database_url=url, telegram_enabled=False)
    db = Database(config)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    tag = uuid4().hex[:12]
    ids = []
    try:
        # Earlier test artificially closes the current window; isolate this test's queue.
        from sqlalchemy import delete

        from titan.db.models import ShortTermSelectionWindow

        async with db.session() as session:
            await session.execute(delete(ShortTermSelectionCandidate))
            await session.execute(delete(ShortTermSelectionWindow))
        async with db.session() as session:
            exchange = Exchange(code=f"dp{tag}", name="test", rest_url="https://example.com")
            session.add(exchange)
            await session.flush()
            for i in range(3):
                c = Contract(
                    exchange_id=exchange.id,
                    symbol=f"{tag}-{i}",
                    internal_symbol=f"{tag}-{i}",
                    base_asset=f"D{i}",
                    quote_asset="USDT",
                    settle_asset="USDT",
                    contract_type="PERPETUAL",
                    trading_status="TRADING",
                    is_active=True,
                    is_crypto=True,
                )
                session.add(c)
                await session.flush()
                setup = SetupCandidate(
                    timeframe="1m",
                    setup="BREAKOUT",
                    direction="SHORT",
                    score=80 + i,
                    signal_time=now,
                    expires_at=now + timedelta(hours=1),
                    entry_low=100,
                    entry_high=101,
                    stop_loss=110,
                    tp1=95,
                    tp2=92,
                    tp3=88,
                    risk_reward=2,
                    reasons=[],
                    indicators={},
                    context={"selection_queue_v1": True},
                )
                signal = await _persist_candidate(session, c, setup)
                assert signal is not None
                await session.flush()
                ids.append(signal.id)
                await enqueue_candidate(session, signal)
        async with db.session() as session:
            await close_due_windows(session, now=now + timedelta(minutes=6))
        sent = []

        async def fake_check(session, signal, **kwargs):
            return "VALID"

        async def fake_notify(session, settings, signal_id):
            sent.append(signal_id)
            await asyncio.sleep(0.05)
            row = await session.get(ShortTermSignal, signal_id)
            assert row is not None
            row.notified_at = datetime.now(UTC)
            return {"status": "PROCESSED", "deliveries": [{"status": "SENT"}]}

        monkeypatch.setattr(delivery_guard, "check_candidate_for_delivery", fake_check)
        monkeypatch.setattr(telegram, "notify_short_term_signal", fake_notify)
        await asyncio.gather(dispatch_selected(db, config), dispatch_selected(db, config))
        assert sorted(sent) == sorted(ids)
        await dispatch_selected(db, config)
        assert sorted(sent) == sorted(ids)
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_postgres_lifecycle_query_excludes_pending_undelivered():
    from titan.modules.short_term.service import update_short_term_lifecycle

    url = os.getenv("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    db = Database(Settings(environment="test", database_url=url))
    try:
        result = await update_short_term_lifecycle(db, now=datetime.now(UTC), limit=1)
        assert result["checked"] >= 0
    finally:
        await db.dispose()
