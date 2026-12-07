import pytest
from sqlalchemy import select

from titan.db.models import NotificationSetting, TelegramDelivery
from titan.modules.notifications import telegram


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("category", "message_type"),
    [
        ("TRADE_SIGNALS", "SIGNAL"),
        ("TRADE_SIGNALS", "SHORT_TERM_SIGNAL"),
        ("TRADE_SIGNALS", "SHORT_TERM_WARNING"),
        ("TRADE_SIGNALS", "SHORT_TERM_OUTCOME"),
        ("TRADE_SIGNALS", "PAPER_TRADE"),
        ("FLOOR_ALERTS", "FLOOR_ALERT"),
        ("ATL_ALERTS", "ATL_ALERT"),
        ("MARKET_ANOMALIES", "MARKET_ANOMALY"),
        ("MARKET_ANOMALIES", "MARKET_CONDITION"),
    ],
)
async def test_retry_does_not_send_when_its_category_is_disabled(
    database, settings, monkeypatch, category, message_type
):
    called = []

    async def fake_deliver(*args, **kwargs):
        called.append(kwargs)
        return {"status": "PROCESSED", "deliveries": [{"status": "SENT"}]}

    monkeypatch.setattr(telegram, "_deliver", fake_deliver)
    async with database.session() as session:
        session.add(
            NotificationSetting(
                category=category,
                enabled=False,
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=[707],
            )
        )
        session.add(
            TelegramDelivery(
                dedupe_key="retry:707",
                chat_id="707",
                message_type=message_type,
                payload={"_text": "mock"},
                status="FAILED",
                attempts=1,
            )
        )
        await session.flush()
        await telegram.retry_failed_deliveries(session, settings)
        row = await session.scalar(select(TelegramDelivery))
        assert row.status == "CANCELLED"
        assert not called


@pytest.mark.asyncio
async def test_retry_still_sends_enabled_category(database, settings, monkeypatch):
    called = []

    async def fake_deliver(*args, **kwargs):
        called.append(kwargs)
        return {"status": "PROCESSED", "deliveries": [{"status": "SENT"}]}

    monkeypatch.setattr(telegram, "_deliver", fake_deliver)
    async with database.session() as session:
        session.add(
            NotificationSetting(
                category="TRADE_SIGNALS",
                enabled=True,
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=[707],
            )
        )
        session.add(
            TelegramDelivery(
                dedupe_key="retry:707",
                chat_id="707",
                message_type="PAPER_TRADE",
                payload={"_text": "mock", "reply_to_message_id": 3},
                status="FAILED",
                attempts=1,
            )
        )
        await session.flush()
        result = await telegram.retry_failed_deliveries(session, settings)
        assert result == {"attempted": 1, "sent": 1}
        assert called[0]["reply_to_by_chat"] == {707: 3}


@pytest.mark.asyncio
async def test_missing_reply_is_retained_without_retry_and_other_failures_still_retry(
    database, settings, monkeypatch
):
    from titan.modules.notifications import telegram

    calls = []

    async def fake_deliver(*args, **kwargs):
        calls.append(kwargs["dedupe_key"])
        return {"deliveries": [{"status": "SENT"}]}

    monkeypatch.setattr(telegram, "_deliver", fake_deliver)
    async with database.session() as session:
        for i in range(35):
            session.add(TelegramDelivery(
                dedupe_key=f"missing-{i}:123", chat_id="123", message_type="SHORT_TERM_OUTCOME",
                payload={"_text": "test", "reply_to_message_id": 7}, status="FAILED", attempts=1,
                error="Telegram HTTP 400: reply_not_found",
            ))
        session.add(TelegramDelivery(
            dedupe_key="transient:123", chat_id="123", message_type="MARKET_CONDITION",
            payload={"_text": "test", "reply_to_message_id": 7}, status="FAILED", attempts=1,
            error="temporary network error",
        ))
        await session.flush()
        result = await telegram.retry_failed_deliveries(session, settings, limit=1)
        assert result == {"attempted": 1, "sent": 1}
        assert calls == ["transient"]
        rows = (await session.scalars(select(TelegramDelivery).where(
            TelegramDelivery.error == "Telegram HTTP 400: reply_not_found"
        ))).all()
        assert len(rows) == 35 and all(row.status == "FAILED" and row.attempts == 1 for row in rows)


@pytest.mark.asyncio
async def test_legacy_outcome_retry_rebuilds_uncertain_text_and_requires_original(
    database, settings, monkeypatch
):
    from datetime import UTC, datetime

    from tests.unit.test_entry_policy_24h import _candidate
    from tests.unit.test_expanded_engines import _contract
    from titan.modules.short_term.service import SetupCandidate, _persist_candidate

    calls = []

    async def fake_deliver(*args, **kwargs):
        calls.append(kwargs)
        return {"deliveries": [{"status": "SENT"}]}

    monkeypatch.setattr(telegram, "_deliver", fake_deliver)
    async with database.session() as session:
        contract = await _contract(session, symbol="OLD-RETRY-SWAP-USDT")
        signal = await _persist_candidate(session, contract, _candidate(datetime.now(UTC)))
        await session.flush()
        session.add(TelegramDelivery(
            dedupe_key=f"short-term:{signal.id}:123", chat_id="123", message_type="SHORT_TERM_SIGNAL",
            payload={"signal_id": signal.id}, status="SENT", attempts=1, telegram_message_id="42"
        ))
        good = TelegramDelivery(
            dedupe_key=f"short-term-event:{signal.id}:TP1_HIT:123", chat_id="123",
            message_type="SHORT_TERM_OUTCOME", status="FAILED", attempts=1, error="network",
            payload={"signal_id": signal.id, "status": "TP1_HIT", "_text": "old success claim",
                     "reply_to_message_id": 42},
        )
        bad = TelegramDelivery(
            dedupe_key=f"short-term-event:{signal.id}:TP2_HIT:999", chat_id="999",
            message_type="SHORT_TERM_OUTCOME", status="FAILED", attempts=1, error="network",
            payload={"signal_id": signal.id, "status": "TP2_HIT", "_text": "old success claim"},
        )
        session.add_all([good, bad])
        await session.flush()
        result = await telegram.retry_failed_deliveries(session, settings)
        assert result == {"attempted": 1, "sent": 1}
        assert len(calls) == 1 and calls[0]["reply_to_by_chat"] == {123: 42}
        assert "نتیجه معامله: <b>نامشخص</b>" in calls[0]["text"]
        assert "old success claim" not in calls[0]["text"]
        assert bad.status == "CANCELLED"
