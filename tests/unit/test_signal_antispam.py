from datetime import UTC, datetime, timedelta

import pytest
import respx
from httpx import Response
from sqlalchemy import select

from titan.db.models import NotificationSetting, TelegramDelivery
from titan.modules.notifications import telegram
from titan.modules.short_term.engine import SetupCandidate
from titan.modules.short_term.service import _persist_candidate


def make_candidate(now, timeframe, direction):
    long = direction == "LONG"
    return SetupCandidate(
        timeframe=timeframe,
        setup="BREAKOUT",
        direction=direction,
        score=80,
        signal_time=now,
        expires_at=now + timedelta(hours=1),
        entry_low=99,
        entry_high=101,
        stop_loss=90 if long else 110,
        tp1=105 if long else 95,
        tp2=108 if long else 92,
        tp3=112 if long else 88,
        risk_reward=2,
        reasons=[],
        indicators={},
    )


@pytest.mark.asyncio
async def test_suppress_same_direction_warn_opposite_and_restore_after_end(database, settings, monkeypatch):
    import json

    from tests.unit.test_expanded_engines import _contract

    async def no_wait(seconds):
        pass

    monkeypatch.setattr(telegram.asyncio, "sleep", no_wait)
    configured = settings.model_copy(
        update={"telegram_enabled": True, "telegram_bot_token": "mock-dedup", "telegram_chat_ids": [90001]}
    )
    now = datetime.now(UTC)
    async with database.session() as session:
        contract = await _contract(session, symbol="ANTISPAM-SWAP-USDT")
        original = await _persist_candidate(session, contract, make_candidate(now, "1m", "SHORT"))
        same = await _persist_candidate(session, contract, make_candidate(now, "3m", "SHORT"))
        opposite = await _persist_candidate(session, contract, make_candidate(now, "5m", "LONG"))
        assert original and same and opposite
        session.add(
            NotificationSetting(
                category="TRADE_SIGNALS",
                enabled=True,
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=[90001],
            )
        )
        await session.flush()
        async with respx.mock:
            route = respx.post("https://api.telegram.org/botmock-dedup/sendMessage").mock(
                side_effect=[
                    Response(200, json={"ok": True, "result": {"message_id": 401}}),
                    Response(200, json={"ok": True, "result": {"message_id": 402}}),
                    Response(200, json={"ok": True, "result": {"message_id": 403}}),
                ]
            )
            first = await telegram.notify_short_term_signal(session, configured, original.id)
            duplicate = await telegram.notify_short_term_signal(session, configured, same.id)
            warning = await telegram.notify_short_term_signal(session, configured, opposite.id)
            await telegram.notify_short_term_signal(session, configured, opposite.id)
            assert first["deliveries"][0]["status"] == "SENT"
            assert duplicate["deliveries"][0]["status"] == "SUPPRESSED_DUPLICATE"
            assert warning["deliveries"][0]["status"] == "OPPOSITE_WARNING"
            assert route.call_count == 2
            body = json.loads(route.calls[1].request.content)
            assert body["reply_to_message_id"] == 401
            assert "سیگنال ورود جدید نیست" in body["text"]
            original.status = "STOPPED"
            await session.flush()
            resumed = await telegram.notify_short_term_signal(session, configured, same.id)
            assert resumed["deliveries"][0]["status"] == "SENT"
            assert route.call_count == 3
        assert same.notified_at is not None and opposite.notified_at is None
        deliveries = list((await session.scalars(select(TelegramDelivery))).all())
        assert sum(d.message_type == "SHORT_TERM_WARNING" and d.status == "SENT" for d in deliveries) == 1


@pytest.mark.asyncio
async def test_per_recipient_previous_signal_and_expired_previous(database, settings, monkeypatch):
    from tests.unit.test_expanded_engines import _contract

    async def no_wait(seconds):
        pass

    monkeypatch.setattr(telegram.asyncio, "sleep", no_wait)
    now = datetime.now(UTC)
    configured = settings.model_copy(
        update={
            "telegram_enabled": True,
            "telegram_bot_token": "mock-scope",
            "telegram_chat_ids": [90002, 90003],
        }
    )
    async with database.session() as session:
        contract = await _contract(session, symbol="PER-CHAT-SWAP-USDT")
        previous = await _persist_candidate(session, contract, make_candidate(now, "1m", "SHORT"))
        same = await _persist_candidate(session, contract, make_candidate(now, "3m", "SHORT"))
        assert previous and same
        previous.status = "ACTIVE"
        session.add(
            NotificationSetting(
                category="TRADE_SIGNALS",
                enabled=True,
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=[90002, 90003],
            )
        )
        await session.flush()
        session.add(
            TelegramDelivery(
                dedupe_key=f"short-term:{previous.id}:90002",
                chat_id="90002",
                message_type="SHORT_TERM_SIGNAL",
                payload={"signal_id": previous.id},
                status="SENT",
                attempts=1,
                telegram_message_id=None,
                sent_at=now,
            )
        )
        await session.flush()
        async with respx.mock:
            route = respx.post("https://api.telegram.org/botmock-scope/sendMessage").mock(
                return_value=Response(200, json={"ok": True, "result": {"message_id": 502}})
            )
            result = await telegram.notify_short_term_signal(session, configured, same.id)
            assert route.call_count == 1
            assert {item["chat_id"]: item["status"] for item in result["deliveries"]} == {
                90002: "SUPPRESSED_DUPLICATE",
                90003: "SENT",
            }
        previous.status = "NEW"
        previous.expires_at = now - timedelta(seconds=1)
        await session.flush()
        existing = await telegram._existing_signal_deliveries(session, same, [90002])
        assert existing == {}


@pytest.mark.asyncio
async def test_disabled_category_cancels_retry_without_network(database, settings):
    now = datetime.now(UTC)
    configured = settings.model_copy(
        update={"telegram_enabled": True, "telegram_bot_token": "mock-off", "telegram_chat_ids": [90005]}
    )
    async with database.session() as session:
        session.add(
            NotificationSetting(
                category="TRADE_SIGNALS",
                enabled=False,
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=[90005],
            )
        )
        for typ in ("SHORT_TERM_SIGNAL", "SHORT_TERM_WARNING"):
            session.add(
                TelegramDelivery(
                    dedupe_key=f"off:{typ}:90005",
                    chat_id="90005",
                    message_type=typ,
                    payload={"_text": "test", "signal_id": "missing"},
                    status="FAILED",
                    attempts=1,
                    sent_at=now,
                )
            )
        await session.flush()
        async with respx.mock(assert_all_called=False) as mock:
            route = mock.post("https://api.telegram.org/botmock-off/sendMessage").mock(
                return_value=Response(200, json={"ok": True, "result": {"message_id": 1}})
            )
            await telegram.retry_failed_deliveries(session, configured)
            assert route.call_count == 0
        rows = list((await session.scalars(select(TelegramDelivery))).all())
        assert all(row.status == "CANCELLED" for row in rows)
