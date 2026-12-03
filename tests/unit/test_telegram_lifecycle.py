from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from titan.db.models import MarketCandle, ShortTermSignal
from titan.modules.short_term.engine import SetupCandidate
from titan.modules.short_term.service import _persist_candidate, update_short_term_lifecycle


@pytest.mark.asyncio
async def test_multiple_targets_are_recorded_as_separate_ordered_transitions(database) -> None:
    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    async with database.session() as session:
        from tests.unit.test_expanded_engines import _contract

        contract = await _contract(session, symbol="TP-STEPS-SWAP-USDT")
        row = await _persist_candidate(
            session,
            contract,
            SetupCandidate(
                timeframe="1h",
                setup="TREND_PULLBACK",
                direction="LONG",
                score=85,
                signal_time=now,
                expires_at=now + timedelta(hours=6),
                entry_low=100,
                entry_high=101,
                stop_loss=99,
                tp1=104,
                tp2=107,
                tp3=110,
                risk_reward=2,
                reasons=["test"],
                indicators={},
            ),
        )
        assert row is not None
        session.add(
            MarketCandle(
                contract_id=contract.id,
                timeframe="1h",
                open_time=now,
                close_time=now + timedelta(hours=1),
                open=Decimal("100.5"),
                high=Decimal("111"),
                low=Decimal("100.2"),
                close=Decimal("110.5"),
                volume=Decimal("1000"),
                is_closed=True,
                quality_flags=[],
                source="test",
            )
        )
    lifecycle = await update_short_term_lifecycle(database, now=now + timedelta(hours=1))
    events = [event for event in lifecycle["transitions"] if event["signal_id"] == row.id]
    assert [event["status"] for event in events] == ["TP1_HIT", "TP2_HIT", "TP3_HIT"]
    assert [event["previous_status"] for event in events] == ["ACTIVE", "TP1_HIT", "TP2_HIT"]
    async with database.session() as session:
        stored = await session.get(ShortTermSignal, row.id)
        assert stored is not None and stored.status == "TP3_HIT"


@pytest.mark.asyncio
async def test_expired_signal_transition_is_persisted_for_reply_notification(database) -> None:
    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    async with database.session() as session:
        from tests.unit.test_expanded_engines import _contract

        contract = await _contract(session, symbol="EXPIRED-SWAP-USDT")
        row = await _persist_candidate(
            session,
            contract,
            SetupCandidate(
                timeframe="1h",
                setup="TREND_PULLBACK",
                direction="SHORT",
                score=80,
                signal_time=now - timedelta(hours=8),
                expires_at=now - timedelta(hours=2),
                entry_low=100,
                entry_high=101,
                stop_loss=102,
                tp1=97,
                tp2=94,
                tp3=91,
                risk_reward=2,
                reasons=["test"],
                indicators={},
            ),
        )
        assert row is not None
    lifecycle = await update_short_term_lifecycle(database, now=now)
    assert any(
        event["signal_id"] == row.id and event["previous_status"] == "NEW" and event["status"] == "EXPIRED"
        for event in lifecycle["transitions"]
    )


@pytest.mark.asyncio
async def test_tp_notification_is_reply_to_the_persisted_original_and_deduped(settings, database) -> None:
    import json

    import respx
    from httpx import Response

    from titan.db.models import NotificationSetting, TelegramDelivery
    from titan.modules.notifications.telegram import notify_short_term_transition

    configured = settings.model_copy(
        update={"telegram_enabled": True, "telegram_bot_token": "reply-test", "telegram_chat_ids": [12345]}
    )
    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    async with database.session() as session:
        from tests.unit.test_expanded_engines import _contract

        contract = await _contract(session, symbol="REPLY-TEST-SWAP-USDT")
        row = ShortTermSignal(
            contract_id=contract.id,
            setup="TREND_PULLBACK",
            direction="LONG",
            timeframe="1h",
            status="TP1_HIT",
            score=85,
            entry_low=100,
            entry_high=101,
            stop_loss=99,
            tp1=104,
            tp2=107,
            tp3=110,
            risk_reward=2,
            signal_time=now,
            data_timestamp=now,
            expires_at=now + timedelta(hours=6),
            reasons=[],
            indicators={},
            context={},
            dedupe_key="reply-test-signal",
        )
        session.add(row)
        await session.flush()
        session.add(
            NotificationSetting(
                category="TRADE_SIGNALS",
                enabled=True,
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=[12345],
            )
        )
        session.add(
            TelegramDelivery(
                dedupe_key=f"short-term:{row.id}:12345",
                chat_id="12345",
                message_type="SHORT_TERM_SIGNAL",
                payload={"signal_id": row.id},
                status="SENT",
                attempts=1,
                telegram_message_id="910",
            )
        )
        await session.flush()
        async with respx.mock:
            route = respx.post("https://api.telegram.org/botreply-test/sendMessage").mock(
                return_value=Response(200, json={"ok": True, "result": {"message_id": 911}})
            )
            sent = await notify_short_term_transition(
                session, configured, signal_id=row.id, previous_status="ACTIVE", status="TP1_HIT"
            )
            duplicate = await notify_short_term_transition(
                session, configured, signal_id=row.id, previous_status="ACTIVE", status="TP1_HIT"
            )
        assert sent["deliveries"][0]["status"] == "SENT"
        assert duplicate["deliveries"][0]["status"] == "DUPLICATE"
        assert route.call_count == 1
        payload = json.loads(route.calls[0].request.content)
        assert payload["reply_to_message_id"] == 910
        assert payload["parse_mode"] == "HTML"
        assert "حد سود اول فعال شد" in payload["text"]
