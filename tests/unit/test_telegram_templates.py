from __future__ import annotations

import respx
from httpx import Response
from sqlalchemy import select

from titan.db.models import TelegramDelivery
from titan.modules.notifications.telegram import _deliver, _origin_reply_map
from titan.modules.notifications.templates import (
    atl_message,
    floor_message,
    price,
    signal_message,
    signal_outcome,
)


def _signal(**overrides):
    values = {
        "direction": "LONG",
        "symbol": "BTC-SWAP-USDT",
        "timeframe": "5m",
        "entry_low": 95000,
        "entry_high": 95100,
        "targets": [95400, 95800, 96300],
        "stop": 94700,
        "risk_reward": 2.5,
        "score": 0.85,
        "issued_at": "2026-12-02T12:00:00+00:00",
        "expires_at": "2026-12-02T12:05:00+00:00",
        "tick_size": "0.01",
        "score_scale": 1,
    }
    values.update(overrides)
    return signal_message(**values)


def test_price_format_does_not_strip_integer_placeholders() -> None:
    assert price(1_000_000) == "1,000,000"
    assert price(95_000) == "95,000"
    assert price("0.012300") == "0.0123"


def test_signal_templates_include_only_real_fields_and_available_targets() -> None:
    long = _signal()
    short = _signal(direction="SHORT", targets=[93800, None, None], score=None, expires_at=None)
    assert "🟢 لانگ بگیر" in long
    assert "ارز: <b>BTC/USDT</b>" in long
    assert "تایم‌فریم: ۵ دقیقه" in long
    assert "محدوده ورودت: <b>95,000 – 95,100</b>" in long
    assert "تارگت ۱ (TP1)" in long and "تارگت ۳ (TP3)" in long
    assert "نسبت سود به ضرر (R:R): <b>۱:2.5</b>" in long
    assert "امتیاز سیگنال: <b>8.5 از ۱۰</b>" in long
    assert "زمان صدور:" in long and "مهلت ورود تا:" in long
    assert "به‌وقت تهران" in long
    assert "🔴 شورت بگیر" in short
    assert "تارگت ۱ (TP1)" in short
    assert "تارگت ۲ (TP2)" not in short
    assert "امتیاز سیگنال" not in short and "مهلت ورود تا" not in short
    precise = _signal(
        entry_low="1.234", entry_high="1.234", targets=["1.567", None, None], stop="1.111", tick_size="0.001"
    )
    assert "محدوده ورودت: <b>1.234</b>" in precise
    assert "TP1): <b>1.567</b>" in precise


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
    assert "🔻 قیمت داره به کف نزدیک می‌شه" in near
    assert "تایم‌فریم: ۱۵ دقیقه" in near
    assert "وضعیت: قیمت به سطح نزدیکه" in near
    assert "🟡 شاید قیمت داره کف می‌سازه" in probable
    assert "چرا این سطح رو دیدم" in probable
    assert "جمع‌آوری نقدینگی" in probable


def test_atl_template_distinguishes_partial_history_and_uses_contract_tick_precision() -> None:
    message = atl_message(
        event_type="ATL_CONFIRMED",
        symbol="XYZ-SWAP-USDT",
        current_price="0.1234",
        previous_atl="0.125",
        new_atl="0.123",
        history_first_at="2024-01-01 UTC",
        history_complete=False,
        timeframe="1m",
        tick_size="0.001",
    )
    assert "پایین‌ترین قیمت جدید توی داده‌های موجود ثبت شد" in message
    assert "کف تاریخی قبلی: <b>0.125</b>" in message
    assert "کف تاریخی جدید: <b>0.123</b>" in message
    assert "پایین‌ترین قیمت در داده‌های موجود از" in message
    assert "برگشت صعودی نیست" in message


def test_signal_outcome_templates_cover_tp_stop_expiry_and_invalidation() -> None:
    tp1 = signal_outcome(direction="LONG", symbol="BTC-SWAP-USDT", event="TP1_HIT", exit_price=96200)
    tp2 = signal_outcome(direction="SHORT", symbol="ETH-SWAP-USDT", event="TP2_HIT", exit_price=3000)
    tp3 = signal_outcome(direction="LONG", symbol="BTC-SWAP-USDT", event="TP3_HIT", exit_price=97000)
    stop = signal_outcome(direction="LONG", symbol="BTC-SWAP-USDT", event="STOPPED", exit_price=94500)
    expired = signal_outcome(direction="SHORT", symbol="ETH-SWAP-USDT", event="EXPIRED", exit_price=None)
    invalid = signal_outcome(direction="SHORT", symbol="ETH-SWAP-USDT", event="INVALIDATED", exit_price=None)
    assert "تارگت اول خورد" in tp1 and "قیمت برخورد: <b>96,200</b>" in tp1
    assert "تارگت دوم خورد" in tp2 and "شورت" in tp2
    assert "تارگت سوم خورد" in tp3
    assert "حد بگایی (SL) خورد" in stop
    assert "مهلت سیگنال تموم شد" in expired
    assert "سیگنال دیگه معتبر نیست" in invalid
    final_loss = signal_outcome(
        direction="LONG",
        symbol="BTC-SWAP-USDT",
        event="STOP_LOSS",
        exit_price=94500,
        realized_pnl="-12.5",
        final=True,
        tick_size="0.1",
    )
    assert "سود/ضرر نهایی: <b>-12.5 USDT</b>" in final_loss
    assert "نتیجه معامله: <b>زیان</b>" in final_loss


async def test_telegram_reply_payload_and_delivery_dedupe(settings, database) -> None:
    configured = settings.model_copy(
        update={"telegram_enabled": True, "telegram_bot_token": "test-token", "telegram_chat_ids": [12345]}
    )
    async with database.session() as session:
        async with respx.mock:
            route = respx.post("https://api.telegram.org/bottest-token/sendMessage").mock(
                return_value=Response(200, json={"ok": True, "result": {"message_id": 900}})
            )
            first = await _deliver(
                session,
                configured,
                dedupe_key="test-event",
                message_type="SIGNAL_OUTCOME",
                text="<b>هدف</b>",
                payload={"signal_id": "s1"},
                chat_ids=[12345],
                reply_to_by_chat={12345: 812},
            )
            second = await _deliver(
                session,
                configured,
                dedupe_key="test-event",
                message_type="SIGNAL_OUTCOME",
                text="<b>هدف</b>",
                payload={"signal_id": "s1"},
                chat_ids=[12345],
                reply_to_by_chat={12345: 812},
            )
        assert first["deliveries"][0]["status"] == "SENT"
        assert second["deliveries"][0]["status"] == "DUPLICATE"
        assert route.call_count == 1
        import json

        payload = json.loads(route.calls[0].request.content)
        assert payload["reply_to_message_id"] == 812
        assert payload["parse_mode"] == "HTML"
        rows = (await session.scalars(select(TelegramDelivery))).all()
        assert rows[0].telegram_message_id == "900"


def test_origin_message_ids_are_mapped_per_chat() -> None:
    from types import SimpleNamespace

    rows = [
        SimpleNamespace(chat_id="100", telegram_message_id="45"),
        SimpleNamespace(chat_id="200", telegram_message_id="88"),
    ]
    assert _origin_reply_map(rows, [200, 300, 100]) == {200: 88, 100: 45}


def test_uncertain_outcome_is_not_claimed_as_trade_success() -> None:
    for status in ("TP3_HIT", "STOPPED"):
        text = signal_outcome(
            direction="SHORT",
            symbol="BTC-SWAP-USDT",
            event=status,
            exit_price=100,
            uncertain_entry=True,
        )
        assert "نتیجه معامله: <b>نامشخص</b>" in text
        assert "این پیام فقط برخورد قیمت" in text
        assert "نتیجه معامله: <b>موفق</b>" not in text
        assert "نتیجه معامله: <b>ناموفق</b>" not in text


def test_telegram_http_error_is_classified_without_leaking_body_or_url() -> None:
    from titan.modules.notifications.telegram import _telegram_http_error

    error = _telegram_http_error(
        Response(400, json={"description": "Bad Request: can't parse entities SECRET"})
    )
    assert error == "Telegram HTTP 400: parse_entities"
    assert "SECRET" not in error
    assert _telegram_http_error(Response(400, json={"description": "Bad Request: unknown SECRET"})) == (
        "Telegram HTTP 400: unclassified"
    )
    assert _telegram_http_error(Response(500, content=b"not json")) == "Telegram HTTP 500: unclassified"


async def test_delivery_records_safe_telegram_response_class(settings, database) -> None:
    configured = settings.model_copy(
        update={"telegram_enabled": True, "telegram_bot_token": "test-token", "telegram_chat_ids": [12345]}
    )
    async with database.session() as session:
        async with respx.mock:
            respx.post("https://api.telegram.org/bottest-token/sendMessage").mock(
                return_value=Response(
                    400, json={"description": "Bad Request: message to be replied not found"}
                )
            )
            result = await _deliver(
                session,
                configured,
                dedupe_key="debug-failure",
                message_type="SHORT_TERM_OUTCOME",
                text="test",
                payload={},
                chat_ids=[12345],
                reply_to_by_chat={12345: 812},
            )
        row = await session.scalar(select(TelegramDelivery))
        assert result["deliveries"][0]["status"] == "FAILED"
        assert row is not None and row.error == "Telegram HTTP 400: reply_not_found"
        assert "test-token" not in row.error


async def test_telegram_429_long_backoff_defers_to_outbox_without_sleeping_in_tx(settings, database) -> None:
    from time import monotonic

    from titan.modules.notifications import telegram
    from titan.modules.notifications.telegram import retry_failed_deliveries

    configured = settings.model_copy(
        update={"telegram_enabled": True, "telegram_bot_token": "test-token", "telegram_chat_ids": [12345]}
    )
    telegram._last_chat_send.clear()
    async with database.session() as session:
        async with respx.mock:
            route = respx.post("https://api.telegram.org/bottest-token/sendMessage").mock(
                return_value=Response(
                    429,
                    json={
                        "description": "Too Many Requests: retry after 30",
                        "parameters": {"retry_after": 30},
                    },
                )
            )
            started = monotonic()
            result = await _deliver(
                session,
                configured,
                dedupe_key="rl-429",
                message_type="TEST",
                text="test",
                payload={},
                chat_ids=[12345],
            )
            elapsed = monotonic() - started
        assert elapsed < 2.0
        assert route.call_count == 1
        assert result["deliveries"][0] == {
            "chat_id": 12345,
            "status": "FAILED",
            "error": "Telegram HTTP 429: rate_limited",
        }
        row = await session.scalar(select(TelegramDelivery))
        assert row is not None and row.status == "FAILED" and row.attempts == 1

    telegram._last_chat_send.clear()
    async with database.session() as session:
        async with respx.mock:
            respx.post("https://api.telegram.org/bottest-token/sendMessage").mock(
                return_value=Response(200, json={"ok": True, "result": {"message_id": 99}})
            )
            retried = await retry_failed_deliveries(session, configured)
        assert retried == {"attempted": 1, "sent": 1}
        row = await session.scalar(select(TelegramDelivery))
        assert row is not None and row.status == "SENT" and row.attempts == 2


def test_signal_friendly_tone_keeps_essential_trade_details() -> None:
    text = _signal(direction="SHORT")
    assert "🔴 شورت بگیر" in text
    assert "محدوده ورودت" in text and "حد بگایی (SL): <b>94,700</b>" in text
    for value in ("TP1", "TP2", "TP3", "95,000", "95,100", "۱:2.5", "به‌وقت تهران"):
        assert value in text


def test_atl_near_warning_never_promises_buy_or_complete_history() -> None:
    text = atl_message(
        event_type="ATL_NEAR",
        symbol="BTC-SWAP-USDT",
        current_price=101,
        previous_atl=100,
        new_atl=100,
        history_first_at=None,
        history_complete=False,
        timeframe="1m",
    )
    assert "داده‌های موجود" in text and "سیگنال خرید نیست" in text
