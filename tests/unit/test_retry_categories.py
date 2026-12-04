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
                message_type="SHORT_TERM_OUTCOME",
                payload={"_text": "mock", "reply_to_message_id": 3},
                status="FAILED",
                attempts=1,
            )
        )
        await session.flush()
        result = await telegram.retry_failed_deliveries(session, settings)
        assert result == {"attempted": 1, "sent": 1}
        assert called[0]["reply_to_by_chat"] == {707: 3}
