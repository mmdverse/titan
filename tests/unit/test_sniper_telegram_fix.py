from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import respx
from httpx import Response

from tests.unit.test_expanded_engines import _contract
from titan.db.models import FundingHistory, MarketTicker, NotificationSetting, ShortTermSignal
from titan.modules.notifications.sniper_delivery_cost import estimate_costs
from titan.modules.notifications.telegram import (
    _short_term_text,
    _sniper_delivery_rejection,
    notify_short_term_signal,
)


def make_signal(now, **updates):
    values = dict(
        contract_id=1,
        setup="BREAKOUT_RETEST",
        direction="LONG",
        timeframe="1d",
        status="NEW",
        score=Decimal("5"),
        entry_low=Decimal("100"),
        entry_high=Decimal("100"),
        stop_loss=Decimal("99"),
        tp1=Decimal("110"),
        tp2=Decimal("110"),
        tp3=Decimal("110"),
        risk_reward=Decimal("5"),
        signal_time=now - timedelta(minutes=2),
        data_timestamp=now,
        expires_at=now + timedelta(hours=1),
        reasons=[],
        indicators={"engine": "sniper", "net_rr": 5},
        context={"engine": "sniper", "validation_verdict": "VALIDATED"},
        dedupe_key="t",
    )
    values.update(updates)
    return ShortTermSignal(**values)


def make_ticker(now, **updates):
    values = dict(
        contract_id=1,
        observed_at=now - timedelta(seconds=2),
        exchange_time=now - timedelta(seconds=3),
        bid_price=Decimal("99.85"),
        ask_price=Decimal("99.86"),
        funding_rate=Decimal(".0001"),
        is_stale=False,
    )
    values.update(updates)
    return MarketTicker(**values)


def make_funding(now, **updates):
    values = dict(contract_id=1, funding_time=now - timedelta(hours=1), rate=Decimal(".0001"), period="8H")
    values.update(updates)
    return FundingHistory(**values)


def test_sniper_rr_and_validation_fail_closed():
    now = datetime.now(UTC)
    assert _sniper_delivery_rejection(make_signal(now), now) is None
    assert _sniper_delivery_rejection(make_signal(now, risk_reward=3.99), now) == "sniper_invalid_rr"
    assert _sniper_delivery_rejection(make_signal(now, risk_reward=6), now) == "sniper_rr_mismatch"
    assert _sniper_delivery_rejection(make_signal(now, timeframe="1h"), now) == "sniper_not_validated"
    assert (
        _sniper_delivery_rejection(make_signal(now, signal_time=now - timedelta(minutes=16)), now)
        == "sniper_candle_too_old_or_future"
    )
    assert (
        _sniper_delivery_rejection(make_signal(now, signal_time=now + timedelta(seconds=1)), now)
        == "sniper_candle_too_old_or_future"
    )


def test_cost_model_accepts_safe_inputs_and_rejects_deterioration():
    now = datetime.now(UTC)
    row = make_signal(now)
    ticker = make_ticker(now)
    funding = make_funding(now)
    err, estimate = estimate_costs(row, ticker, funding, now)
    assert err is None and estimate is not None and estimate.rr >= 4
    assert estimate.funding_budget == Decimal(".0300")
    assert (
        estimate_costs(row, make_ticker(now, ask_price=Decimal("100")), funding, now)[0]
        == "sniper_entry_not_actionable"
    )
    assert (
        estimate_costs(row, make_ticker(now, observed_at=now - timedelta(minutes=3)), funding, now)[0]
        == "sniper_quote_stale"
    )
    assert estimate_costs(row, ticker, None, now)[0] == "sniper_funding_unavailable"
    assert (
        estimate_costs(row, ticker, make_funding(now, period=None), now)[0]
        == "sniper_funding_period_unavailable"
    )
    assert (
        estimate_costs(row, make_ticker(now, funding_rate=None), funding, now)[0]
        == "sniper_cost_input_missing"
    )
    assert (
        estimate_costs(make_signal(now, tp1=Decimal("104")), ticker, funding, now)[0]
        == "sniper_rr_after_costs_below_4"
    )


def test_message_has_honest_two_times_and_no_confidence():
    now = datetime.now(UTC)
    text = _short_term_text(make_signal(now), "TEST-SWAP-USDT", estimated_rr=Decimal("4.5"))
    assert "زمان آماده‌سازی پیام" in text and "زمان بسته‌شدن کندل مبنا" in text
    assert "امتیاز سیگنال" not in text and "نسبت سود به ضرر برآوردی" in text
    assert "فاندینگ ۲۴ ساعت" in text


@pytest.mark.asyncio
async def test_end_to_end_mock_telegram_with_score_below_55(settings, database):
    now = datetime.now(UTC)
    configured = settings.model_copy(
        update={"telegram_enabled": True, "telegram_bot_token": "test-token", "telegram_chat_ids": [12345]}
    )
    async with database.session() as session:
        contract = await _contract(session, symbol="TEST-SWAP-USDT")
        row = make_signal(now, contract_id=contract.id)
        session.add(row)
        session.add(make_ticker(now, contract_id=contract.id))
        session.add(make_funding(now, contract_id=contract.id))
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
        await session.flush()
        async with respx.mock:
            route = respx.post("https://api.telegram.org/bottest-token/sendMessage").mock(
                return_value=Response(200, json={"ok": True, "result": {"message_id": 900}})
            )
            result = await notify_short_term_signal(session, configured, row.id)
            assert result["deliveries"][0]["status"] == "SENT" and route.call_count == 1
            assert row.notified_at is not None
            assert b"test-token" not in route.calls[0].request.content


@pytest.mark.asyncio
async def test_sniper_missing_cost_data_is_not_sent(settings, database):
    now = datetime.now(UTC)
    configured = settings.model_copy(
        update={"telegram_enabled": True, "telegram_bot_token": "test-token", "telegram_chat_ids": [12345]}
    )
    async with database.session() as session:
        contract = await _contract(session, symbol="MISS-SWAP-USDT")
        row = make_signal(now, contract_id=contract.id)
        session.add(row)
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
        await session.flush()
        result = await notify_short_term_signal(session, configured, row.id)
        assert result == {"status": "FILTERED", "reason": "sniper_quote_unavailable"}
        assert row.notified_at is None


@pytest.mark.asyncio
async def test_stale_failed_sniper_retry_is_cancelled_without_network(settings, database):
    from titan.db.models import TelegramDelivery
    from titan.modules.notifications.telegram import retry_failed_deliveries

    now = datetime.now(UTC)
    configured = settings.model_copy(
        update={"telegram_enabled": True, "telegram_bot_token": "test-token", "telegram_chat_ids": [12345]}
    )
    async with database.session() as session:
        contract = await _contract(session, symbol="RETRY-SWAP-USDT")
        row = make_signal(now, contract_id=contract.id, signal_time=now - timedelta(minutes=16))
        session.add(row)
        await session.flush()
        delivery = TelegramDelivery(
            dedupe_key=f"short-term:{row.id}:12345",
            chat_id="12345",
            message_type="SHORT_TERM_SIGNAL",
            payload={"signal_id": row.id, "_text": "old"},
            status="FAILED",
            attempts=1,
        )
        session.add(delivery)
        await session.flush()
        async with respx.mock(assert_all_called=False) as mock:
            result = await retry_failed_deliveries(session, configured)
        assert len(mock.calls) == 0
        assert result["sent"] == 0
        assert delivery.status == "CANCELLED"
        assert delivery.error == "sniper_candle_too_old_or_future"


def test_cost_estimate_funding_spread_and_nan():
    now = datetime.now(UTC)
    row = make_signal(now)
    base = make_ticker(now)
    funding = make_funding(now, period="4H")
    err, result = estimate_costs(row, base, funding, now)
    assert err is None and result is not None and result.funding_budget == Decimal(".0600")
    assert (
        estimate_costs(row, make_ticker(now, funding_rate=Decimal("NaN")), funding, now)[0]
        == "sniper_cost_input_invalid"
    )
    assert (
        estimate_costs(
            row, make_ticker(now, bid_price=Decimal("100"), ask_price=Decimal("99")), funding, now
        )[0]
        == "sniper_cost_input_invalid"
    )
    assert (
        estimate_costs(row, base, make_funding(now, funding_time=now - timedelta(days=2)), now)[0]
        == "sniper_funding_unavailable"
    )
