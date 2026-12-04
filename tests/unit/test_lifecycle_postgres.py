"""Explicit opt-in test: points only to a disposable local PostgreSQL database."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from titan.core.config import Settings
from titan.db.models import Contract, Exchange, MarketCandle, ShortTermLifecycleEvent
from titan.db.session import Database
from titan.modules.notifications import lifecycle_outbox
from titan.modules.short_term.engine import SetupCandidate
from titan.modules.short_term.service import _persist_candidate, update_short_term_lifecycle


@pytest.mark.asyncio
async def test_postgres_workers_do_not_duplicate_transition_or_dispatch(monkeypatch):
    url = os.environ.get("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    db = Database(Settings(environment="test", database_url=url))
    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    try:
        async with db.session() as session:
            exchange = Exchange(code=f"T{uuid4().hex[:20]}", name="test", rest_url="https://example.com")
            session.add(exchange)
            await session.flush()
            contract = Contract(
                exchange_id=exchange.id,
                symbol=f"T{uuid4().hex[:20]}",
                internal_symbol=f"I{uuid4().hex[:20]}",
                base_asset="TEST",
                quote_asset="USDT",
                settle_asset="USDT",
                is_active=True,
                is_crypto=True,
                contract_type="PERPETUAL",
                trading_status="TRADING",
            )
            session.add(contract)
            await session.flush()
            row = await _persist_candidate(
                session,
                contract,
                SetupCandidate(
                    timeframe="1h",
                    setup="BREAKOUT",
                    direction="LONG",
                    score=80,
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
                ),
            )
            assert row is not None
            await session.flush()
            signal_id = row.id
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="1h",
                    open_time=now,
                    close_time=now + timedelta(hours=1),
                    open=Decimal("100"),
                    high=Decimal("106"),
                    low=Decimal("99"),
                    close=Decimal("104"),
                    volume=Decimal("100"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )
        await asyncio.gather(
            update_short_term_lifecycle(db, now=now + timedelta(hours=2)),
            update_short_term_lifecycle(db, now=now + timedelta(hours=2)),
        )
        async with db.session() as session:
            events = list(
                (
                    await session.scalars(
                        select(ShortTermLifecycleEvent).where(ShortTermLifecycleEvent.signal_id == signal_id)
                    )
                ).all()
            )
            assert [event.status for event in events] == ["TP1_HIT"]
        calls = []

        async def fake_notify(*args, **kwargs):
            calls.append(kwargs["status"])
            await asyncio.sleep(0.1)
            return {"status": "PROCESSED"}

        monkeypatch.setattr(lifecycle_outbox, "notify_short_term_transition", fake_notify)
        settings = Settings(environment="test", database_url=url)
        await asyncio.gather(
            lifecycle_outbox.dispatch_pending_lifecycle_events(db, settings),
            lifecycle_outbox.dispatch_pending_lifecycle_events(db, settings),
        )
        assert calls == ["TP1_HIT"]
    finally:
        await db.dispose()
