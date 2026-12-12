from datetime import UTC, datetime, timedelta

import pytest
import respx
from httpx import Response
from sqlalchemy import select

from titan.db.models import NotificationSetting, TelegramDelivery
from titan.modules.notifications import telegram
from titan.modules.sniper.live import SniperCandidate as SetupCandidate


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
