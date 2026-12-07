from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from titan.db.models import MarketCandle, ShortTermSignal
from titan.modules.short_term.service import (
    SetupCandidate,
    _persist_candidate,
    scan_short_term_market,
    update_short_term_lifecycle,
)


def candidate(now):
    return SetupCandidate(
        timeframe="1h",
        setup="BREAKOUT",
        direction="LONG",
        score=80,
        signal_time=now,
        expires_at=now + timedelta(hours=3),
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


@pytest.mark.asyncio
async def test_uncertain_delivery_bar_does_not_silently_claim_a_fill(database):
    from tests.unit.test_expanded_engines import _contract

    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    async with database.session() as session:
        contract = await _contract(session, symbol="UNCERTAIN-SWAP-USDT")
        row = await _persist_candidate(session, contract, candidate(now))
        assert row is not None
        row.notified_at = now + timedelta(minutes=30)
        for hour, high in ((0, 106), (1, 106)):
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="1h",
                    open_time=now + timedelta(hours=hour),
                    close_time=now + timedelta(hours=hour + 1),
                    open=Decimal("101"),
                    high=Decimal(high),
                    low=Decimal("100"),
                    close=Decimal("104"),
                    volume=Decimal("100"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )
        await session.flush()
        signal_id = row.id
    result = await update_short_term_lifecycle(database, now=now + timedelta(hours=3))
    assert result["targets"] == 1
    async with database.session() as session:
        stored = await session.get(ShortTermSignal, signal_id)
        assert stored is not None and stored.status == "TP1_HIT"
        assert stored.context["lifecycle_uncertain_entry"] == "DELIVERY_WITHIN_TOUCH_BAR"


@pytest.mark.asyncio
async def test_new_signals_committed_and_dispatched(database, settings, monkeypatch):
    """Validated signals are persisted then sent to Telegram immediately."""

    from tests.unit.test_expanded_engines import _contract
    from titan.modules.notifications import telegram
    from titan.modules.short_term import service

    now = datetime.now(tz=UTC)
    async with database.session() as session:
        await _contract(session, symbol="FIRST-SWAP-USDT")
        from titan.db.models import Contract

        first = await session.scalar(__import__("sqlalchemy").select(Contract))
        session.add(
            Contract(
                exchange_id=first.exchange_id,
                symbol="SECOND-SWAP-USDT",
                internal_symbol="SECOND",
                base_asset="SECOND",
                quote_asset="USDT",
                settle_asset="USDT",
                is_active=True,
                is_crypto=True,
                contract_type="PERPETUAL",
                trading_status="TRADING",
            )
        )
    events = []
    sent_ids: list[str] = []

    async def fake_scan(session, contract, settings_row, **kwargs):
        events.append(f"scan:{contract.symbol}")
        row = await _persist_candidate(session, contract, candidate(now))
        assert row is not None
        await session.flush()
        return {"symbol": contract.symbol, "signal_ids": [row.id], "signals_created": 1}

    async def fake_notify(session, settings_arg, signal_id):
        sent_ids.append(signal_id)
        events.append("notify")
        return {"status": "SENT", "signal_id": signal_id}

    monkeypatch.setattr(service, "scan_contract_short_term", fake_scan)
    monkeypatch.setattr(telegram, "notify_short_term_signal", fake_notify)
    result = await scan_short_term_market(database, settings, now=now)
    assert result["signals_created"] == 2
    assert len(result["notifications"]) == 2
    assert all(item["status"] == "SENT" for item in result["notifications"])
    assert len(sent_ids) == 2
    assert events == [
        "scan:FIRST-SWAP-USDT",
        "notify",
        "scan:SECOND-SWAP-USDT",
        "notify",
    ]

