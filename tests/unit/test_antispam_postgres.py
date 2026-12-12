"""Opt-in concurrency test; use only a disposable local PostgreSQL database."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from titan.core.config import Settings
from titan.db.models import Contract, Exchange, NotificationSetting, ShortTermSignal, TelegramDelivery
from titan.db.session import Database
from titan.modules.notifications import telegram
from titan.modules.sniper.live import SniperCandidate as SetupCandidate
from titan.modules.sniper.scanner import _persist_candidate


@pytest.mark.asyncio
async def test_concurrent_signals_for_one_asset_send_one_message(monkeypatch):
    url = os.getenv("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    config = Settings(
        environment="test",
        database_url=url,
        telegram_enabled=True,
        telegram_bot_token="mock",
        telegram_chat_ids=[712345],
    )
    db = Database(config)
    now = datetime.now(UTC)
    try:
        async with db.session() as session:
            ex = Exchange(code=f"X{uuid4().hex[:20]}", name="test", rest_url="https://example.com")
            session.add(ex)
            await session.flush()
            contract = Contract(
                exchange_id=ex.id,
                symbol=f"S{uuid4().hex[:20]}",
                internal_symbol=f"I{uuid4().hex[:20]}",
                base_asset="TEST",
                quote_asset="USDT",
                settle_asset="USDT",
                contract_type="PERPETUAL",
                trading_status="TRADING",
                is_active=True,
                is_crypto=True,
            )
            session.add(contract)
            await session.flush()
            ids = []
            for tf in ("1m", "3m"):
                signal = await _persist_candidate(
                    session,
                    contract,
                    SetupCandidate(
                        timeframe=tf,
                        setup="BREAKOUT",
                        direction="SHORT",
                        score=80,
                        signal_time=now,
                        expires_at=now + timedelta(hours=1),
                        entry_low=99,
                        entry_high=101,
                        stop_loss=110,
                        tp1=95,
                        tp2=92,
                        tp3=88,
                        risk_reward=2,
                        reasons=[],
                        indicators={},
                    ),
                )
                assert signal is not None
                await session.flush()
                ids.append(signal.id)
            session.add(
                NotificationSetting(
                    category="TRADE_SIGNALS",
                    enabled=True,
                    sensitivity="BALANCED",
                    min_score=55,
                    timeframes=[],
                    stages=[],
                    chat_ids=[712345],
                )
            )
            await session.flush()
            await telegram.get_notification_settings(session, config)
        # A retry must skip a busy contract rather than wait while holding other locks.
        async with db.session() as holder:
            locked = await holder.get(ShortTermSignal, ids[0])
            assert locked is not None
            assert await telegram._existing_signal_deliveries(holder, locked, [712345]) == {}
            async with db.session() as contender:
                waiting = await contender.get(ShortTermSignal, ids[1])
                assert waiting is not None
                assert (
                    await asyncio.wait_for(
                        telegram._existing_signal_deliveries(contender, waiting, [712345], wait=False), 1
                    )
                    is None
                )
        calls = []

        async def fake_deliver(session, settings, *, dedupe_key, message_type, text, payload, chat_ids, **kw):
            calls.append(payload["signal_id"])
            await asyncio.sleep(0.1)
            for chat in chat_ids:
                session.add(
                    TelegramDelivery(
                        dedupe_key=f"{dedupe_key}:{chat}",
                        chat_id=str(chat),
                        message_type=message_type,
                        payload=payload,
                        status="SENT",
                        attempts=1,
                        telegram_message_id="42",
                        sent_at=datetime.now(UTC),
                    )
                )
            await session.flush()
            return {
                "status": "PROCESSED",
                "deliveries": [{"chat_id": chat, "status": "SENT"} for chat in chat_ids],
            }

        monkeypatch.setattr(telegram, "_deliver", fake_deliver)

        async def notify(signal_id):
            async with db.session() as session:
                return await telegram.notify_short_term_signal(session, config, signal_id)

        result = await asyncio.gather(*(notify(signal_id) for signal_id in ids))
        assert len(calls) == 1
        assert sorted(r["deliveries"][0]["status"] for r in result) == ["SENT", "SUPPRESSED_DUPLICATE"]
    finally:
        await db.dispose()
