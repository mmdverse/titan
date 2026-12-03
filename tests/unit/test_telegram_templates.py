from __future__ import annotations

import respx
from httpx import Response
from sqlalchemy import select

from titan.db.models import TelegramDelivery
from titan.modules.notifications.telegram import _deliver, _origin_reply_map
from titan.modules.notifications.templates import floor_message, signal_message, signal_outcome


def test_persian_signal_templates_are_short_and_structured() -> None:
    long = signal_message(
        direction="LONG",
        symbol="BTC-SWAP-USDT",
        entry=95000,
        target=96200,
        stop=94500,
        score=85,
        score_scale=100,
    )
    short = signal_message(
        direction="SHORT",
        symbol="BTC-SWAP-USDT",
        entry=95000,
        target=93800,
        stop=95500,
        score=0.85,
        score_scale=1,
    )
    assert "🟢 موقعیت لانگ" in long
    assert "ارز: <b>BTC/USDT</b>" in long
    assert "نقطه ورود" in long and "نقطه خروج (TP)" in long and "حد ضرر (SL)" in long
    assert "8.5 از ۱۰" in long
    assert "🔴 موقعیت شورت" in short
    assert "8.5 از ۱۰" in short


def test_floor_message_templates_are_persian_by_stage() -> None:
    near = floor_message(
        symbol="BTC-SWAP-USDT",
        timeframe="15m",
        stage="APPROACHING",
        current_price=95000,
        floor_low=94500,
        floor_high=94550,
        distance=0.53,
        score=80,
        floor_type="STRUCTURAL_FLOOR",
    )
    probable = floor_message(
        symbol="ETH-SWAP-USDT",
        timeframe="5m",
        stage="PROBABLE_FLOOR",
        current_price=3200,
        floor_low=3150,
        floor_high=3160,
        distance=1.25,
        score=90,
        floor_type="POTENTIAL_REVERSAL",
        reasons=["Liquidity sweep below the prior 20-bar low", "Bullish rejection close with rising RSI"],
    )
    assert "🔻 هشدار نزدیک‌شدن به کف قیمت" in near
    assert "تایم‌فریم: ۱۵ دقیقه" in near
    assert "وضعیت: نزدیک‌شدن به سطح" in near
    assert "🟡 احتمال تشکیل کف قیمت" in probable
    assert "جمع‌آوری نقدینگی" in probable
    assert "هنوز برگشت قیمت تأیید نشده است" in probable
    assert "Liquidity sweep" not in probable


def test_signal_outcome_templates_cover_tp_stop_expiry_and_invalidation() -> None:
    tp1 = signal_outcome(direction="LONG", symbol="BTC-SWAP-USDT", event="TP1_HIT", exit_price=96200)
    tp2 = signal_outcome(direction="SHORT", symbol="ETH-SWAP-USDT", event="TP2_HIT", exit_price=3000)
    tp3 = signal_outcome(direction="LONG", symbol="BTC-SWAP-USDT", event="TP3_HIT", exit_price=97000)
    stop = signal_outcome(direction="LONG", symbol="BTC-SWAP-USDT", event="STOPPED", exit_price=94500)
    expired = signal_outcome(direction="SHORT", symbol="ETH-SWAP-USDT", event="EXPIRED", exit_price=None)
    invalid = signal_outcome(direction="SHORT", symbol="ETH-SWAP-USDT", event="INVALIDATED", exit_price=None)
    assert "حد سود اول فعال شد" in tp1 and "قیمت خروج: <b>96,200</b>" in tp1
    assert "حد سود دوم فعال شد" in tp2 and "شورت" in tp2
    assert "حد سود سوم فعال شد" in tp3
    assert "حد ضرر فعال شد" in stop and "نتیجه: <b>ناموفق</b>" in stop
    assert "سیگنال منقضی شد" in expired
    assert "سیگنال باطل شد" in invalid


async def test_telegram_delivery_replies_to_original_and_dedupes(settings, database) -> None:
    configured = settings.model_copy(
        update={
            "telegram_enabled": True,
            "telegram_bot_token": "test-token",
            "telegram_chat_ids": [12345],
        }
    )
    route = respx.post("https://api.telegram.org/bottest-token/sendMessage").mock(
        side_effect=[
            Response(200, json={"ok": True, "result": {"message_id": 910}}),
            Response(200, json={"ok": True, "result": {"message_id": 911}}),
        ]
    )
    async with respx.mock:
        async with database.session() as session:
            original = await _deliver(
                session,
                configured,
                dedupe_key="short-term:signal-1",
                message_type="SHORT_TERM_SIGNAL",
                text="<b>سیگنال</b>",
                payload={"signal_id": "signal-1"},
                chat_ids=[12345],
            )
            original_delivery = await session.scalar(
                select(TelegramDelivery).where(TelegramDelivery.message_type == "SHORT_TERM_SIGNAL")
            )
            assert original_delivery is not None
            reply_map = _origin_reply_map([original_delivery], [12345])
            outcome = await _deliver(
                session,
                configured,
                dedupe_key="short-term-event:signal-1:TP1_HIT",
                message_type="SHORT_TERM_OUTCOME",
                text="<b>حد سود فعال شد</b>",
                payload={"signal_id": "signal-1", "status": "TP1_HIT"},
                chat_ids=[12345],
                reply_to_by_chat=reply_map,
            )
            duplicate = await _deliver(
                session,
                configured,
                dedupe_key="short-term-event:signal-1:TP1_HIT",
                message_type="SHORT_TERM_OUTCOME",
                text="<b>حد سود فعال شد</b>",
                payload={"signal_id": "signal-1", "status": "TP1_HIT"},
                chat_ids=[12345],
                reply_to_by_chat=reply_map,
            )
        assert original["deliveries"][0]["status"] == "SENT"
        assert outcome["deliveries"][0]["status"] == "SENT"
        assert duplicate["deliveries"][0]["status"] == "DUPLICATE"
        assert route.call_count == 2
        assert route.calls[1].request.read()
        import json

        reply_payload = json.loads(route.calls[1].request.content)
        assert reply_payload["reply_to_message_id"] == 910
        assert original_delivery.telegram_message_id == "910"
