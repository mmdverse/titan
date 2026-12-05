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
        for hours in range(8, 2, -1):
            opened = now - timedelta(hours=hours)
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="1h",
                    open_time=opened,
                    close_time=opened + timedelta(hours=1),
                    open=Decimal("105"),
                    high=Decimal("106"),
                    low=Decimal("104"),
                    close=Decimal("105"),
                    volume=Decimal("100"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )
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
        assert "نتیجه معامله: <b>نامشخص</b>" in payload["text"]
        assert "این پیام فقط برخورد قیمت" in payload["text"]


@pytest.mark.asyncio
async def test_active_signal_keeps_tracking_targets_after_entry_deadline(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    async with database.session() as session:
        contract = await _contract(session, symbol="AFTER-DEADLINE-SWAP-USDT")
        row = await _persist_candidate(
            session,
            contract,
            SetupCandidate(
                timeframe="1h",
                setup="TREND_PULLBACK",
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
                reasons=["test"],
                indicators={},
            ),
        )
        assert row is not None
        for hours, high in [(0, "103"), (1, "106")]:
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="1h",
                    open_time=now + timedelta(hours=hours),
                    close_time=now + timedelta(hours=hours + 1),
                    open=Decimal("100.5"),
                    high=Decimal(high),
                    low=Decimal("100"),
                    close=Decimal("102"),
                    volume=Decimal("1000"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )
    result = await update_short_term_lifecycle(database, now=now + timedelta(hours=2))
    assert any(event["status"] == "TP1_HIT" for event in result["transitions"])
    async with database.session() as session:
        stored = await session.get(ShortTermSignal, row.id)
        assert stored is not None and stored.status == "TP1_HIT"


@pytest.mark.asyncio
async def test_delayed_candles_do_not_expire_signal_before_entry_can_be_checked(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    start = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=4)
    now = start + timedelta(hours=4)
    async with database.session() as session:
        contract = await _contract(session, symbol="LATE-CANDLES-SWAP-USDT")
        row = await _persist_candidate(
            session,
            contract,
            SetupCandidate(
                timeframe="1h",
                setup="BREAKOUT",
                direction="LONG",
                score=80,
                signal_time=start,
                expires_at=start + timedelta(hours=2),
                entry_low=100,
                entry_high=101,
                stop_loss=90,
                tp1=105,
                tp2=110,
                tp3=115,
                risk_reward=2,
                reasons=["test"],
                indicators={},
            ),
        )
        assert row is not None
        await session.flush()
        signal_id, contract_id = row.id, contract.id
    result = await update_short_term_lifecycle(database, now=now)
    assert result["expired"] == 0
    async with database.session() as session:
        saved = await session.get(ShortTermSignal, signal_id)
        assert saved is not None and saved.status == "NEW"
        for hour, low, high in [(0, "100", "103"), (1, "102", "104"), (2, "102", "106")]:
            opened = start + timedelta(hours=hour)
            session.add(
                MarketCandle(
                    contract_id=contract_id,
                    timeframe="1h",
                    open_time=opened,
                    close_time=opened + timedelta(hours=1),
                    open=Decimal(low),
                    high=Decimal(high),
                    low=Decimal(low),
                    close=Decimal(high),
                    volume=Decimal("100"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )
    result = await update_short_term_lifecycle(database, now=now)
    assert any(
        event["signal_id"] == signal_id and event["status"] == "TP1_HIT" for event in result["transitions"]
    )


@pytest.mark.asyncio
async def test_missing_first_candle_does_not_prove_signal_expired(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    start = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=4)
    async with database.session() as session:
        contract = await _contract(session, symbol="MISSING-CANDLE-SWAP-USDT")
        row = await _persist_candidate(
            session,
            contract,
            SetupCandidate(
                timeframe="1h",
                setup="BREAKOUT",
                direction="LONG",
                score=80,
                signal_time=start,
                expires_at=start + timedelta(hours=2),
                entry_low=100,
                entry_high=101,
                stop_loss=90,
                tp1=105,
                tp2=110,
                tp3=115,
                risk_reward=2,
                reasons=["test"],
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
                open_time=start + timedelta(hours=1),
                close_time=start + timedelta(hours=2),
                open=Decimal("105"),
                high=Decimal("106"),
                low=Decimal("104"),
                close=Decimal("105"),
                volume=Decimal("100"),
                is_closed=True,
                quality_flags=[],
                source="test",
            )
        )
    result = await update_short_term_lifecycle(database, now=start + timedelta(hours=4))
    assert result["expired"] == 0
    async with database.session() as session:
        saved = await session.get(ShortTermSignal, signal_id)
        assert saved is not None and saved.status == "NEW"


@pytest.mark.asyncio
async def test_expired_signal_is_not_sent_or_retried(settings, database) -> None:
    from tests.unit.test_expanded_engines import _contract
    from titan.db.models import TelegramDelivery
    from titan.modules.notifications.telegram import notify_short_term_signal, retry_failed_deliveries

    now = datetime.now(tz=UTC)
    async with database.session() as session:
        contract = await _contract(session, symbol="STALE-DELIVERY-SWAP-USDT")
        row = await _persist_candidate(
            session,
            contract,
            SetupCandidate(
                timeframe="5m",
                setup="BREAKOUT",
                direction="LONG",
                score=80,
                signal_time=now - timedelta(hours=1),
                expires_at=now - timedelta(minutes=5),
                entry_low=100,
                entry_high=101,
                stop_loss=90,
                tp1=105,
                tp2=110,
                tp3=115,
                risk_reward=2,
                reasons=["test"],
                indicators={},
            ),
        )
        assert row is not None
        await session.flush()
        delivery = TelegramDelivery(
            dedupe_key=f"short-term:{row.id}:123",
            chat_id="123",
            message_type="SHORT_TERM_SIGNAL",
            payload={"signal_id": row.id, "_text": "test"},
            status="FAILED",
            attempts=1,
        )
        session.add(delivery)
        await session.flush()
        result = await notify_short_term_signal(session, settings, row.id)
        assert result == {"status": "FILTERED", "reason": "entry_opportunity_expired_or_not_new"}
        retry = await retry_failed_deliveries(session, settings)
        assert retry["attempted"] == 0
        assert delivery.status == "CANCELLED"


@pytest.mark.asyncio
async def test_entry_history_is_not_lost_when_more_than_80_newer_bars_exist(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    start = datetime.now(tz=UTC).replace(second=0, microsecond=0) - timedelta(minutes=110)
    async with database.session() as session:
        contract = await _contract(session, symbol="HISTORY-WINDOW-SWAP-USDT")
        row = await _persist_candidate(
            session,
            contract,
            SetupCandidate(
                timeframe="1m",
                setup="BREAKOUT",
                direction="LONG",
                score=80,
                signal_time=start,
                expires_at=start + timedelta(minutes=2),
                entry_low=100,
                entry_high=101,
                stop_loss=90,
                tp1=105,
                tp2=110,
                tp3=115,
                risk_reward=2,
                reasons=["test"],
                indicators={},
            ),
        )
        assert row is not None
        for minute in range(100):
            opened = start + timedelta(minutes=minute)
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="1m",
                    open_time=opened,
                    close_time=opened + timedelta(minutes=1),
                    open=Decimal("100"),
                    high=Decimal("106") if minute == 2 else Decimal("102"),
                    low=Decimal("100"),
                    close=Decimal("101"),
                    volume=Decimal("100"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )
    result = await update_short_term_lifecycle(database, now=start + timedelta(minutes=110))
    assert result["activated"] == 1
    assert any(event["status"] == "TP1_HIT" for event in result["transitions"])


@pytest.mark.asyncio
async def test_active_checkpoint_processes_next_batch_without_replaying_old_bars(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    start = datetime.now(tz=UTC).replace(second=0, microsecond=0) - timedelta(minutes=200)
    async with database.session() as session:
        contract = await _contract(session, symbol="CHECKPOINT-SWAP-USDT")
        row = await _persist_candidate(
            session,
            contract,
            SetupCandidate(
                timeframe="1m",
                setup="BREAKOUT",
                direction="LONG",
                score=80,
                signal_time=start,
                expires_at=start + timedelta(minutes=2),
                entry_low=100,
                entry_high=101,
                stop_loss=90,
                tp1=105,
                tp2=110,
                tp3=115,
                risk_reward=2,
                reasons=["test"],
                indicators={},
            ),
        )
        assert row is not None
        await session.flush()
        signal_id = row.id
        for minute in range(160):
            opened = start + timedelta(minutes=minute)
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="1m",
                    open_time=opened,
                    close_time=opened + timedelta(minutes=1),
                    open=Decimal("100"),
                    high=Decimal("106") if minute == 100 else Decimal("102"),
                    low=Decimal("100"),
                    close=Decimal("101"),
                    volume=Decimal("100"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )
    first = await update_short_term_lifecycle(database, now=start + timedelta(minutes=200))
    assert first["activated"] == 1 and first["targets"] == 0
    second = await update_short_term_lifecycle(database, now=start + timedelta(minutes=200))
    assert any(
        event["signal_id"] == signal_id and event["status"] == "TP1_HIT" for event in second["transitions"]
    )
    third = await update_short_term_lifecycle(database, now=start + timedelta(minutes=200))
    assert third["targets"] == 0 and third["stopped"] == 0
    async with database.session() as session:
        stored = await session.get(ShortTermSignal, signal_id)
        assert stored is not None and stored.status == "TP1_HIT"
        assert (
            stored.context["lifecycle_checkpoint_v1"]["next_open"]
            == (start + timedelta(minutes=160)).isoformat()
        )


@pytest.mark.asyncio
async def test_active_checkpoint_waits_for_gap_before_processing_target(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    start = datetime.now(tz=UTC).replace(second=0, microsecond=0) - timedelta(minutes=10)
    async with database.session() as session:
        contract = await _contract(session, symbol="ACTIVE-GAP-SWAP-USDT")
        row = await _persist_candidate(
            session,
            contract,
            SetupCandidate(
                timeframe="1m",
                setup="BREAKOUT",
                direction="LONG",
                score=80,
                signal_time=start,
                expires_at=start + timedelta(minutes=2),
                entry_low=100,
                entry_high=101,
                stop_loss=90,
                tp1=105,
                tp2=110,
                tp3=115,
                risk_reward=2,
                reasons=["test"],
                indicators={},
            ),
        )
        assert row is not None
        await session.flush()
        signal_id, contract_id = row.id, contract.id
        for minute in (0, 2):
            opened = start + timedelta(minutes=minute)
            session.add(
                MarketCandle(
                    contract_id=contract_id,
                    timeframe="1m",
                    open_time=opened,
                    close_time=opened + timedelta(minutes=1),
                    open=Decimal("100"),
                    high=Decimal("106") if minute == 2 else Decimal("102"),
                    low=Decimal("100"),
                    close=Decimal("101"),
                    volume=Decimal("100"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )
    first = await update_short_term_lifecycle(database, now=start + timedelta(minutes=10))
    assert first["activated"] == 1 and first["targets"] == 0
    async with database.session() as session:
        session.add(
            MarketCandle(
                contract_id=contract_id,
                timeframe="1m",
                open_time=start + timedelta(minutes=1),
                close_time=start + timedelta(minutes=2),
                open=Decimal("100"),
                high=Decimal("102"),
                low=Decimal("100"),
                close=Decimal("101"),
                volume=Decimal("100"),
                is_closed=True,
                quality_flags=[],
                source="test",
            )
        )
    second = await update_short_term_lifecycle(database, now=start + timedelta(minutes=10))
    assert any(
        event["signal_id"] == signal_id and event["status"] == "TP1_HIT" for event in second["transitions"]
    )


@pytest.mark.asyncio
async def test_lifecycle_outbox_survives_dispatch_error_and_does_not_repeat(settings, database, monkeypatch):
    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract
    from titan.db.models import ShortTermLifecycleEvent
    from titan.modules.notifications import lifecycle_outbox

    start = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    async with database.session() as session:
        contract = await _contract(session, symbol="OUTBOX-SWAP-USDT")
        row = await _persist_candidate(
            session,
            contract,
            SetupCandidate(
                timeframe="1h",
                setup="BREAKOUT",
                direction="LONG",
                score=80,
                signal_time=start,
                expires_at=start + timedelta(hours=1),
                entry_low=100,
                entry_high=101,
                stop_loss=90,
                tp1=105,
                tp2=110,
                tp3=115,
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
                open_time=start,
                close_time=start + timedelta(hours=1),
                open=Decimal("100"),
                high=Decimal("106"),
                low=Decimal("100"),
                close=Decimal("104"),
                volume=Decimal("100"),
                is_closed=True,
                quality_flags=[],
                source="test",
            )
        )
    await update_short_term_lifecycle(database, now=start + timedelta(hours=2))
    async with database.session() as session:
        event = await session.scalar(select(ShortTermLifecycleEvent))
        assert event is not None and event.dispatch_status == "PENDING" and event.status == "TP1_HIT"

    async def broken(*args, **kwargs):
        raise RuntimeError("temporary failure")

    monkeypatch.setattr(lifecycle_outbox, "notify_short_term_transition", broken)
    with pytest.raises(RuntimeError, match="temporary"):
        await lifecycle_outbox.dispatch_pending_lifecycle_events(database, settings)
    async with database.session() as session:
        event = await session.scalar(select(ShortTermLifecycleEvent))
        assert event is not None and event.dispatch_status == "PENDING"

    calls = []

    async def recovered(*args, **kwargs):
        calls.append(kwargs["status"])
        return {"status": "PROCESSED", "deliveries": []}

    monkeypatch.setattr(lifecycle_outbox, "notify_short_term_transition", recovered)
    await lifecycle_outbox.dispatch_pending_lifecycle_events(database, settings)
    await lifecycle_outbox.dispatch_pending_lifecycle_events(database, settings)
    assert calls == ["TP1_HIT"]


@pytest.mark.asyncio
async def test_waiting_rows_do_not_starve_other_signals(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    now = datetime.now(tz=UTC).replace(microsecond=0) - timedelta(hours=4)
    async with database.session() as session:
        contract = await _contract(session, symbol="FAIR-QUEUE-SWAP-USDT")
        for hour in (0, 1):
            await _persist_candidate(
                session,
                contract,
                SetupCandidate(
                    timeframe="1h",
                    setup="BREAKOUT",
                    direction="LONG",
                    score=80,
                    signal_time=now + timedelta(hours=hour),
                    expires_at=now + timedelta(hours=hour + 1),
                    entry_low=100,
                    entry_high=101,
                    stop_loss=90,
                    tp1=105,
                    tp2=110,
                    tp3=115,
                    risk_reward=2,
                    reasons=["test"],
                    indicators={},
                ),
            )
    await update_short_term_lifecycle(database, limit=1)
    await update_short_term_lifecycle(database, limit=1)
    async with database.session() as session:
        from sqlalchemy import select

        rows = list((await session.scalars(select(ShortTermSignal))).all())
        assert len(rows) == 2
        assert all("lifecycle_checkpoint_v1" in row.context for row in rows)
