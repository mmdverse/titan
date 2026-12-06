from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import respx
from httpx import Response
from sqlalchemy import func, select, text

from titan.core.config import Settings
from titan.db.models import (
    Contract,
    Exchange,
    MarketCandle,
    NotificationSetting,
    ShortTermSelectionCandidate,
    ShortTermSelectionWindow,
    ShortTermSignal,
    ShortTermSignalSubscription,
    TelegramDelivery,
)
from titan.db.session import Database
from titan.modules.notifications import telegram
from titan.modules.notifications.bot import TelegramCommandBot
from titan.modules.short_term.engine import SetupCandidate
from titan.modules.short_term.interactive import (
    aware,
    dispatch_interactive_events,
    ensure_subscriptions,
    evaluate_live_entry_price,
    evaluate_subscription_bars,
    monitor_interactive_signals,
    parse_signal_callback,
    resolve_user_decision,
    signal_keyboard,
    sweep_expired_decisions,
)
from titan.modules.short_term.service import _persist_candidate, update_short_term_lifecycle


def _candidate(now: datetime, direction: str = "LONG") -> SetupCandidate:
    long = direction == "LONG"
    return SetupCandidate(
        timeframe="5m",
        setup="BREAKOUT",
        direction=direction,
        score=82,
        signal_time=now - timedelta(minutes=5),
        expires_at=now + timedelta(hours=24),
        entry_low=99.0,
        entry_high=101.0,
        stop_loss=96.0 if long else 104.0,
        tp1=106.0 if long else 94.0,
        tp2=111.0 if long else 89.0,
        tp3=116.0 if long else 84.0,
        risk_reward=2.5,
        reasons=[],
        indicators={},
    )


async def _mk_contract(session, symbol: str = "IGATE-SWAP-USDT") -> Contract:
    exchange = await session.scalar(select(Exchange).where(Exchange.code == "toobit"))
    if exchange is None:
        exchange = Exchange(code="toobit", name="Toobit", rest_url="https://example.com")
        session.add(exchange)
        await session.flush()
    row = Contract(
        exchange_id=exchange.id,
        symbol=symbol,
        internal_symbol=symbol.replace("-", "/"),
        base_asset="IGATE",
        quote_asset="USDT",
        settle_asset="USDT",
        contract_type="PERPETUAL",
        trading_status="TRADING",
        is_active=True,
        is_crypto=True,
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.01"),
        min_quantity=Decimal("0.01"),
    )
    session.add(row)
    await session.flush()
    return row


def _tg_settings(settings: Settings, chats: list[int]) -> Settings:
    return settings.model_copy(
        update={
            "telegram_enabled": True,
            "telegram_bot_token": "igate-secret-token",
            "telegram_chat_ids": chats,
            "telegram_admin_chat_ids": [chats[0]],
        }
    )


class FakeExchangeClient:
    def __init__(
        self, now: datetime, *, price: float = 100.0, prior_high: float = 101.5, prior_low: float = 98.5
    ):
        self.now = now
        self.price = price
        self.prior_high = prior_high
        self.prior_low = prior_low
        self.klines_calls = 0
        self.ticker_calls = 0
        self.fail = False
        self.bars: list[SimpleNamespace] = []

    async def klines(self, symbol, interval, **kwargs):
        self.klines_calls += 1
        if self.fail:
            raise RuntimeError("exchange down")
        if self.bars:
            return self.bars
        end = minute_floor(self.now)
        if "start_time" in kwargs and kwargs["start_time"] is not None:
            start = datetime.fromtimestamp(int(kwargs["start_time"]) / 1000, tz=UTC)
        else:
            start = end - timedelta(minutes=5)
        count = int((end - start).total_seconds() // 60) + 1
        return [
            SimpleNamespace(
                open_time=start + timedelta(minutes=i),
                close_time=start + timedelta(minutes=i + 1),
                open=Decimal("100"),
                high=Decimal(str(self.prior_high)),
                low=Decimal(str(self.prior_low)),
                close=Decimal(str(self.price)),
                is_closed=start + timedelta(minutes=i + 1) <= self.now,
            )
            for i in range(count)
        ]

    async def tickers(self, symbol=None):
        self.ticker_calls += 1
        if self.fail:
            raise RuntimeError("exchange down")
        return [{"s": symbol, "c": str(self.price), "t": int(self.now.timestamp() * 1000)}]


def minute_floor(value: datetime) -> datetime:
    return value.replace(second=0, microsecond=0)


async def _seed_offered_signal(
    database: Database,
    now: datetime,
    chats: list[int],
    *,
    symbol: str = "IGATE-SWAP-USDT",
    direction: str = "LONG",
    first_offered_at: datetime | None = None,
) -> tuple[str, int]:
    offered = first_offered_at or now
    async with database.session() as session:
        contract = await _mk_contract(session, symbol=symbol)
        contract_id = contract.id
        signal = await _persist_candidate(
            session, contract, _candidate(now, direction), interactive_gate=True
        )
        assert signal is not None
        await session.flush()
        signal.context = {
            **signal.context,
            "selection_queue_v1": True,
            "first_offered_at": offered.isoformat(),
        }
        bar_start = minute_floor(now - timedelta(minutes=5))
        for i in range(6):
            ot = bar_start + timedelta(minutes=i)
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="1m",
                    open_time=ot,
                    close_time=ot + timedelta(minutes=1),
                    open=Decimal("100"),
                    high=Decimal("101.5"),
                    low=Decimal("98.5"),
                    close=Decimal("100"),
                    volume=Decimal("10"),
                    is_closed=True,
                )
            )
        # Use an isolated historical 5m window so we never mark the live wall-clock window
        # CLOSED (which selection tests running in the same minute legitimately enqueue into).
        wstart = (now - timedelta(days=30)).replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
        if await session.get(ShortTermSelectionWindow, wstart) is None:
            session.add(ShortTermSelectionWindow(window_start=wstart, status="CLOSED"))
            await session.flush()
        session.add(
            ShortTermSelectionCandidate(
                signal_id=signal.id,
                window_start=wstart,
                discovered_at=offered,
                state="DISPATCHED",
                dispatch_at=offered,
            )
        )
        for chat in chats:
            session.add(
                TelegramDelivery(
                    dedupe_key=f"short-term:{signal.id}:{chat}",
                    chat_id=str(chat),
                    message_type="SHORT_TERM_SIGNAL",
                    payload={"signal_id": signal.id},
                    status="SENT",
                    attempts=1,
                    telegram_message_id=str(1000 + chat),
                    sent_at=offered,
                )
            )
        await session.flush()
        signal_id = signal.id
    configured = Settings(
        environment="test",
        database_url="sqlite+aiosqlite:///:memory:",
        admin_api_key="k",
        telegram_enabled=True,
        telegram_bot_token="x",
        telegram_chat_ids=chats,
    )
    async with database.session() as session:
        signal = await session.get(ShortTermSignal, signal_id)
        assert signal is not None
        await ensure_subscriptions(session, configured, signal, chats, first_offered_at=offered)
    return signal_id, contract_id


# ---------------------------------------------------------------------------
# 1) Pure live-entry guard & bar progression
# ---------------------------------------------------------------------------


def test_live_guard_long_boundaries() -> None:
    base = {
        "direction": "LONG",
        "entry_low": 99.0,
        "entry_high": 101.0,
        "stop_loss": 96.0,
        "tp1": 106.0,
        "tolerance_bps": 50,
    }
    ok = evaluate_live_entry_price(**base, live_price=100.0)
    assert ok.verdict == "VALID" and ok.effective_rr == pytest.approx(6.0 / 4.0)
    # Exact +0.5% upper boundary allowed; above it rejected.
    wide = {**base, "entry_low": 99.5, "entry_high": 100.5, "stop_loss": 90.0, "tp1": 120.0}
    assert evaluate_live_entry_price(**wide, live_price=Decimal("101.0025")).verdict == "VALID"
    assert evaluate_live_entry_price(**wide, live_price=Decimal("101.0026")).reason_code == "ABOVE_ZONE"
    assert evaluate_live_entry_price(**wide, live_price=Decimal("99.0025")).verdict == "VALID"
    assert evaluate_live_entry_price(**wide, live_price=Decimal("99.0024")).reason_code == "BELOW_ZONE"
    # Tight RR (tp1=106, sl=96) degrades below 1.0 before +50bps is reached:
    assert evaluate_live_entry_price(**base, live_price=Decimal("101.505")).reason_code == "RR_DEGRADED"
    high = evaluate_live_entry_price(**base, live_price=101.0 * 1.0051)
    assert high.verdict == "TOO_LATE" and high.reason_code == "ABOVE_ZONE"
    # Exact -0.5% lower boundary allowed; below it structure is broken.
    assert (
        evaluate_live_entry_price(**{**base, "tp1": 120.0}, live_price=Decimal("98.505")).verdict == "VALID"
    )
    low = evaluate_live_entry_price(**base, live_price=99.0 * 0.9949)
    assert low.verdict == "TOO_LATE" and low.reason_code == "BELOW_ZONE"
    assert evaluate_live_entry_price(**base, live_price=96.0).reason_code == "SL_REACHED"
    assert evaluate_live_entry_price(**base, live_price=106.0).reason_code == "TP1_REACHED"
    rr = evaluate_live_entry_price(**{**base, "tp1": 101.45}, live_price=101.5)
    # price > upper catches first; test RR degradation inside zone with tight tp1:
    rr = evaluate_live_entry_price(
        **{**base, "entry_low": 100.0, "entry_high": 100.5, "tp1": 100.9}, live_price=100.4
    )
    assert rr.verdict == "TOO_LATE" and rr.reason_code == "RR_DEGRADED"
    assert evaluate_live_entry_price(**base, live_price=0).verdict == "DEFER"


def test_live_guard_short_symmetry() -> None:
    base = {
        "direction": "SHORT",
        "entry_low": 99.0,
        "entry_high": 101.0,
        "stop_loss": 104.0,
        "tp1": 94.0,
        "tolerance_bps": 50,
    }
    ok = evaluate_live_entry_price(**base, live_price=100.0)
    assert ok.verdict == "VALID" and ok.effective_rr == pytest.approx(1.5)
    assert evaluate_live_entry_price(**base, live_price=104.0).reason_code == "SL_REACHED"
    assert evaluate_live_entry_price(**base, live_price=94.0).reason_code == "TP1_REACHED"
    assert evaluate_live_entry_price(**base, live_price=101.6).reason_code == "ABOVE_ZONE"
    assert evaluate_live_entry_price(**base, live_price=98.4).reason_code == "BELOW_ZONE"


def test_forming_bar_wick_expansion_and_sl_first_and_time_stop() -> None:
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    forming = [(t0, t0 + timedelta(minutes=1), 107.0, 99.5, 106.5, False)]
    step1 = evaluate_subscription_bars(
        direction="LONG",
        stop_loss=96.0,
        targets=(106.0, 111.0, 116.0),
        entry_price=100.0,
        highest_tp=0,
        current_status="ENTERED",
        cursor=t0,
        bars=forming,
        now=t0 + timedelta(seconds=15),
        expires_at=t0 + timedelta(hours=24),
    )
    assert step1.events == (("TP1_HIT", 106.0),)
    assert step1.cursor == t0  # forming bar not yet closed; re-evaluated next poll
    # Same forming bar later expands to TP2: only TP2 emitted (no duplicate TP1).
    expanded = [(t0, t0 + timedelta(minutes=1), 112.0, 99.5, 111.5, True)]
    step2 = evaluate_subscription_bars(
        direction="LONG",
        stop_loss=96.0,
        targets=(106.0, 111.0, 116.0),
        entry_price=100.0,
        highest_tp=step1.highest_tp,
        current_status=step1.status,
        cursor=step1.cursor,
        bars=expanded,
        now=t0 + timedelta(minutes=1, seconds=5),
        expires_at=t0 + timedelta(hours=24),
    )
    assert step2.events == (("TP2_HIT", 111.0),)
    assert step2.cursor == t0 + timedelta(minutes=1)
    # Both SL and TP3 in one bar -> conservative SL first.
    both = [(t0, t0 + timedelta(minutes=1), 117.0, 95.0, 100.0, True)]
    sl = evaluate_subscription_bars(
        direction="LONG",
        stop_loss=96.0,
        targets=(106.0, 111.0, 116.0),
        entry_price=100.0,
        highest_tp=0,
        current_status="ENTERED",
        cursor=t0,
        bars=both,
        now=t0 + timedelta(seconds=30),
        expires_at=t0 + timedelta(hours=24),
    )
    assert sl.closed and sl.events == (("STOPPED", 96.0),)
    # 24h expiry with no touch -> TIME_STOP at last seen close.
    quiet = [(t0, t0 + timedelta(minutes=1), 101.0, 99.0, 100.5, True)]
    ts = evaluate_subscription_bars(
        direction="LONG",
        stop_loss=96.0,
        targets=(106.0, 111.0, 116.0),
        entry_price=100.0,
        highest_tp=0,
        current_status="ENTERED",
        cursor=t0,
        bars=quiet,
        now=t0 + timedelta(hours=24, seconds=1),
        expires_at=t0 + timedelta(hours=24),
    )
    assert ts.closed and ts.events == (("TIME_STOP", 100.5),)


def test_callback_parser() -> None:
    sid = str(uuid4())
    assert parse_signal_callback(f"st:in:{sid}") == ("enter", sid)
    assert parse_signal_callback(f"st:skip:{sid}") == ("skip", sid)
    assert parse_signal_callback("cb:menu") is None
    assert parse_signal_callback("st:in:bad") is None
    assert len(signal_keyboard(sid)["inline_keyboard"][0][0]["callback_data"]) <= 64


# ---------------------------------------------------------------------------
# 2) End-to-end async DB + Telegram HTTP flows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_offer_delivery_attaches_keyboard_and_unconfirmed_costs_zero_http(
    database, settings, monkeypatch
):
    configured = _tg_settings(settings, [91001])
    now = datetime.now(UTC).replace(microsecond=0)

    async def no_wait(_s):
        return None

    monkeypatch.setattr(telegram.asyncio, "sleep", no_wait)
    async with database.session() as session:
        session.add(
            NotificationSetting(
                category="TRADE_SIGNALS", enabled=True, min_score=Decimal("60"), chat_ids=[91001]
            )
        )
        contract = await _mk_contract(session)
        signal = await _persist_candidate(session, contract, _candidate(now), interactive_gate=True)
        assert signal is not None
        await session.flush()
        signal_id = signal.id

    with respx.mock(assert_all_called=True) as router:
        send = router.post("https://api.telegram.org/botigate-secret-token/sendMessage").mock(
            return_value=Response(200, json={"ok": True, "result": {"message_id": 4242}})
        )
        async with database.session() as session:
            result = await telegram.notify_short_term_signal(session, configured, signal_id)
        assert result["deliveries"] == [{"chat_id": 91001, "status": "SENT"}]
        payload = send.calls[0].request.read().decode()
        assert f"st:in:{signal_id}" in payload and f"st:skip:{signal_id}" in payload

    async with database.session() as session:
        sub = await session.get(ShortTermSignalSubscription, (signal_id, "91001"))
        assert sub is not None and sub.decision == "AWAITING"
        assert (aware(sub.decision_deadline) - aware(sub.created_at)).total_seconds() == pytest.approx(
            900, abs=5
        )

    # Unconfirmed interactive signals are ignored by both legacy lifecycle and live monitor.
    legacy = await update_short_term_lifecycle(database, now=now + timedelta(minutes=10))
    assert legacy["checked"] == 0
    fake_client = FakeExchangeClient(now)
    monitored = await monitor_interactive_signals(database, fake_client, now=now)  # type: ignore[arg-type]
    assert monitored == {"symbols": 0, "checked": 0, "transitions": 0}
    assert fake_client.klines_calls == 0


@pytest.mark.asyncio
async def test_per_chat_skip_enter_and_single_symbol_monitor_with_edit_and_reply(database, settings):
    configured = _tg_settings(settings, [92001, 92002])
    now = datetime.now(UTC).replace(microsecond=0)
    signal_id, _cid = await _seed_offered_signal(database, now, [92001, 92002])

    # User 1 skips: their message is deleted, signal stays NEW because user 2 is awaiting.
    with respx.mock:
        r_skip = await resolve_user_decision(
            database,
            configured,
            FakeExchangeClient(now),  # type: ignore[arg-type]
            signal_id=signal_id,
            chat_id=92001,
            action="skip",
            now=now + timedelta(minutes=1),
        )
    assert r_skip["outcome"] == "SKIPPED" and r_skip["delete"] is True
    async with database.session() as session:
        sig = await session.get(ShortTermSignal, signal_id)
        assert sig is not None and sig.status == "NEW"

    # User 2 enters at live price 100.25 (inside [99, 101]).
    client = FakeExchangeClient(now + timedelta(minutes=1), price=100.25)
    r_enter = await resolve_user_decision(
        database,
        configured,
        client,  # type: ignore[arg-type]
        signal_id=signal_id,
        chat_id=92002,
        action="enter",
        now=now + timedelta(minutes=1),
    )
    assert r_enter["outcome"] == "ENTERED" and r_enter["delete"] is False
    assert "100.25" in str(r_enter["edit_text"]) and "ورودت ثبت شد" in str(r_enter["edit_text"])

    # Double-click is idempotent and does not re-hit exchange HTTP.
    calls_before = client.klines_calls
    r_again = await resolve_user_decision(
        database,
        configured,
        client,  # type: ignore[arg-type]
        signal_id=signal_id,
        chat_id=92002,
        action="enter",
        now=now + timedelta(minutes=1),
    )
    assert r_again["outcome"] == "ALREADY_ENTERED" and client.klines_calls == calls_before

    # One symbol monitored -> TP1 bar -> outbox event -> edit original + threaded reply.
    entry_min = minute_floor(now + timedelta(minutes=1))
    client.bars = [
        SimpleNamespace(
            open_time=entry_min,
            close_time=entry_min + timedelta(minutes=1),
            open=Decimal("100.2"),
            high=Decimal("106.5"),
            low=Decimal("99.8"),
            close=Decimal("106.2"),
            is_closed=False,
        )
    ]
    mon = await monitor_interactive_signals(
        database,
        client,
        now=now + timedelta(minutes=1, seconds=20),  # type: ignore[arg-type]
    )
    assert mon["symbols"] == 1 and mon["transitions"] == 1

    checked_out_during_http: list[int] = []

    def _assert_no_db_conn(request):
        pool = database.engine.pool
        if hasattr(pool, "checkedout"):
            checked_out_during_http.append(pool.checkedout())
        if request.url.path.endswith("editMessageText"):
            return Response(200, json={"ok": True, "result": {"message_id": 1000 + 92002}})
        return Response(200, json={"ok": True, "result": {"message_id": 5555}})

    with respx.mock(assert_all_called=True) as router:
        edit = router.post("https://api.telegram.org/botigate-secret-token/editMessageText").mock(
            side_effect=_assert_no_db_conn
        )
        send = router.post("https://api.telegram.org/botigate-secret-token/sendMessage").mock(
            side_effect=_assert_no_db_conn
        )
        dispatched = await dispatch_interactive_events(database, configured)
    if checked_out_during_http:
        assert checked_out_during_http == [0, 0], "DB connection checked out during Telegram HTTP!"
    assert dispatched["examined"] == 1
    import json as _json

    edit_body = _json.loads(edit.calls[0].request.read().decode())
    assert edit_body["message_id"] == 1000 + 92002
    assert edit_body["reply_markup"] == {"inline_keyboard": []}
    assert "TP1: 106 ✅" in edit_body["text"]
    reply_body = _json.loads(send.calls[0].request.read().decode())
    assert reply_body["reply_to_message_id"] == 1000 + 92002
    assert "تارگت ۱" in reply_body["text"] and "100.25" in reply_body["text"]

    # Second dispatch is a no-op (no duplicate alerts).
    with respx.mock(assert_all_called=False):
        again = await dispatch_interactive_events(database, configured)
    assert again["examined"] == 0


@pytest.mark.asyncio
async def test_too_late_defer_and_15_minute_sweep_deletes_message(database, settings):
    configured = _tg_settings(settings, [93001])
    now = datetime.now(UTC).replace(microsecond=0)
    sid_late, _ = await _seed_offered_signal(database, now, [93001], symbol="LATE-SWAP-USDT")

    # Price pumped above entry_high * 1.005 -> TOO_LATE popup + delete; signal closes.
    pumped = FakeExchangeClient(now + timedelta(minutes=1), price=102.0, prior_high=102.0, prior_low=99.5)
    late = await resolve_user_decision(
        database,
        configured,
        pumped,  # type: ignore[arg-type]
        signal_id=sid_late,
        chat_id=93001,
        action="enter",
        now=now + timedelta(minutes=1),
    )
    assert late["outcome"] == "TOO_LATE" and late["show_alert"] is True and late["delete"] is True
    async with database.session() as session:
        sig = await session.get(ShortTermSignal, sid_late)
        assert sig is not None and sig.status == "CLOSED"

    # Exchange outage -> DEFER keeps subscription AWAITING.
    sid_defer, _ = await _seed_offered_signal(database, now, [93001], symbol="DEFER-SWAP-USDT")
    down = FakeExchangeClient(now + timedelta(minutes=1))
    down.fail = True
    deferred = await resolve_user_decision(
        database,
        configured,
        down,  # type: ignore[arg-type]
        signal_id=sid_defer,
        chat_id=93001,
        action="enter",
        now=now + timedelta(minutes=1),
    )
    assert deferred["outcome"] == "DEFER" and deferred["delete"] is False

    # Before 15m deadline: sweep does nothing.
    early = await sweep_expired_decisions(database, configured, now=now + timedelta(minutes=14))
    assert early["examined"] == 0
    # At/after 15m deadline: deleteMessage on both sides + EXPIRED_TIMEOUT + signal CLOSED.
    with respx.mock(assert_all_called=True) as router:
        delete_route = router.post("https://api.telegram.org/botigate-secret-token/deleteMessage").mock(
            return_value=Response(200, json={"ok": True, "result": True})
        )
        swept = await sweep_expired_decisions(database, configured, now=now + timedelta(minutes=15))
    assert swept["expired"] == 1 and swept["telegram_deleted"] == 1
    assert delete_route.called
    async with database.session() as session:
        sig = await session.get(ShortTermSignal, sid_defer)
        sub = await session.get(ShortTermSignalSubscription, (sid_defer, "93001"))
        assert sig is not None and sig.status == "CLOSED"
        assert sub is not None and sub.decision == "EXPIRED_TIMEOUT"


@pytest.mark.asyncio
async def test_outbox_retry_never_sends_initial_offer_after_15m_window(database, settings, monkeypatch):
    configured = _tg_settings(settings, [94001])
    now = datetime.now(UTC).replace(microsecond=0)

    async def no_wait(_s):
        return None

    monkeypatch.setattr(telegram.asyncio, "sleep", no_wait)
    async with database.session() as session:
        contract = await _mk_contract(session, symbol="RETRY15-SWAP-USDT")
        signal = await _persist_candidate(session, contract, _candidate(now), interactive_gate=True)
        assert signal is not None
        await session.flush()
        signal.context = {
            **signal.context,
            "first_offered_at": (now - timedelta(minutes=16)).isoformat(),
        }
        session.add(
            TelegramDelivery(
                dedupe_key=f"short-term:{signal.id}:94001",
                chat_id="94001",
                message_type="SHORT_TERM_SIGNAL",
                payload={"signal_id": signal.id, "_text": "stale offer"},
                status="FAILED",
                attempts=1,
                created_at=now - timedelta(minutes=16),
            )
        )
    with respx.mock(assert_all_called=False):
        async with database.session() as session:
            result = await telegram.retry_failed_deliveries(session, configured)
    assert result["sent"] == 0
    async with database.session() as session:
        row = await session.scalar(select(TelegramDelivery))
        assert row is not None and row.status == "CANCELLED"
        assert "15-minute" in str(row.error)


@pytest.mark.asyncio
async def test_skipped_interactive_signal_does_not_suppress_or_warn_opposite(database, settings, monkeypatch):
    configured = _tg_settings(settings, [95001])
    now = datetime.now(UTC).replace(microsecond=0)

    async def no_wait(_s):
        return None

    monkeypatch.setattr(telegram.asyncio, "sleep", no_wait)
    sid_long, cid = await _seed_offered_signal(database, now, [95001], direction="LONG")
    await resolve_user_decision(
        database,
        configured,
        FakeExchangeClient(now),  # type: ignore[arg-type]
        signal_id=sid_long,
        chat_id=95001,
        action="skip",
        now=now + timedelta(seconds=30),
    )
    async with database.session() as session:
        session.add(
            NotificationSetting(
                category="TRADE_SIGNALS", enabled=True, min_score=Decimal("60"), chat_ids=[95001]
            )
        )
        contract = await session.get(Contract, cid)
        assert contract is not None
        short_sig = await _persist_candidate(
            session, contract, _candidate(now, "SHORT"), interactive_gate=True
        )
        assert short_sig is not None
        await session.flush()
        short_id = short_sig.id
    with respx.mock(assert_all_called=True) as router:
        send = router.post("https://api.telegram.org/botigate-secret-token/sendMessage").mock(
            return_value=Response(200, json={"ok": True, "result": {"message_id": 777}})
        )
        async with database.session() as session:
            res = await telegram.notify_short_term_signal(session, configured, short_id)
    # Sent normally as a fresh offer, NOT suppressed as an opposite warning.
    assert res["deliveries"] == [{"chat_id": 95001, "status": "SENT"}]
    assert res["warnings"] == [] and send.call_count == 1


@pytest.mark.asyncio
async def test_bot_allows_non_admin_recipient_signal_buttons_and_rejects_strangers(database, settings):
    configured = _tg_settings(settings, [96001, 96002])
    configured = configured.model_copy(update={"telegram_admin_chat_ids": [96001]})
    now = datetime.now(UTC).replace(microsecond=0)
    signal_id, _ = await _seed_offered_signal(database, now, [96002])
    bot = TelegramCommandBot(configured, database, FakeExchangeClient(now), None)  # type: ignore[arg-type]

    with respx.mock(assert_all_called=True) as router:
        answer = router.post("https://api.telegram.org/botigate-secret-token/answerCallbackQuery").mock(
            return_value=Response(200, json={"ok": True, "result": True})
        )
        delete = router.post("https://api.telegram.org/botigate-secret-token/deleteMessage").mock(
            return_value=Response(200, json={"ok": True, "result": True})
        )
        await bot.handle_callback_query(
            {
                "id": "cq-nonadmin",
                "data": f"st:skip:{signal_id}",
                "message": {"chat": {"id": 96002}, "message_id": 1000 + 96002},
            }
        )
        assert answer.called and delete.called
        # Stranger chat is rejected before any DB mutation.
        await bot.handle_callback_query(
            {
                "id": "cq-stranger",
                "data": f"st:skip:{signal_id}",
                "message": {"chat": {"id": 999999}, "message_id": 1000 + 96002},
            }
        )
    await bot._client.aclose()


@pytest.mark.asyncio
async def test_sweep_closes_undeliverable_orphan_interactive_signals(database, settings):
    configured = _tg_settings(settings, [94501])
    now = datetime.now(UTC).replace(microsecond=0)
    async with database.session() as session:
        contract = await _mk_contract(session, symbol="ORPHAN-SWAP-USDT")
        cand = _candidate(now - timedelta(minutes=15))
        sig = await _persist_candidate(session, contract, cand, interactive_gate=True)
        assert sig is not None
        await session.flush()
        sid = sig.id
    # Before 15m: still NEW. After 16m with zero subscriptions: EXPIRED (not stuck NEW forever).
    early = await sweep_expired_decisions(database, configured, now=now)
    assert early["orphans_closed"] == 0
    late = await sweep_expired_decisions(database, configured, now=now + timedelta(minutes=16))
    assert late["orphans_closed"] == 1
    async with database.session() as session:
        row = await session.get(ShortTermSignal, sid)
        assert row is not None and row.status == "EXPIRED"


@pytest.mark.asyncio
async def test_postgres_interactive_migration_indexes_and_concurrent_click_idempotency():
    url = os.getenv("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    config = Settings(
        environment="test",
        database_url=url,
        admin_api_key="k",
        telegram_enabled=True,
        telegram_bot_token="igate-secret-token",
        telegram_chat_ids=[97001],
    )
    db = Database(config)
    now = datetime.now(UTC).replace(microsecond=0)
    sid: str | None = None
    try:
        async with db.session() as session:
            indexes = (
                await session.scalars(
                    text(
                        "SELECT indexname FROM pg_indexes WHERE tablename = 'short_term_signal_subscriptions'"
                    )
                )
            ).all()
            assert "ix_st_sub_awaiting_deadline" in set(indexes)
        sid, _ = await _seed_offered_signal(db, now, [97001], symbol=f"PG{uuid4().hex[:8].upper()}-SWAP-USDT")
        client = FakeExchangeClient(now, price=100.1)
        # Two simultaneous clicks race through Phase 2 HTTP; only one may claim AWAITING.
        r1, r2 = await asyncio.gather(
            resolve_user_decision(
                db,
                config,
                client,
                signal_id=sid,
                chat_id=97001,
                action="enter",
                now=now,  # type: ignore[arg-type]
            ),
            resolve_user_decision(
                db,
                config,
                client,
                signal_id=sid,
                chat_id=97001,
                action="enter",
                now=now,  # type: ignore[arg-type]
            ),
        )
        outcomes = sorted([r1["outcome"], r2["outcome"]])
        assert outcomes == ["ALREADY_ENTERED", "ENTERED"]
        async with db.session() as session:
            entered = await session.scalar(
                select(func.count())
                .select_from(ShortTermSignalSubscription)
                .where(
                    ShortTermSignalSubscription.signal_id == sid,
                    ShortTermSignalSubscription.decision == "ENTERED",
                )
            )
            assert entered == 1
    finally:
        if sid is not None:
            wstart = (now - timedelta(days=30)).replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
            async with db.session() as session:
                await session.execute(
                    text("DELETE FROM short_term_selection_candidates WHERE signal_id = :sid"),
                    {"sid": sid},
                )
                await session.execute(text("DELETE FROM short_term_signals WHERE id = :sid"), {"sid": sid})
                await session.execute(
                    text("DELETE FROM short_term_selection_windows WHERE window_start = :ws"),
                    {"ws": wstart},
                )
        await db.dispose()


@pytest.mark.asyncio
async def test_timeout_deletion_retries_after_failure_and_survives_restart(database, settings, monkeypatch):
    from titan.modules.short_term import interactive

    now = datetime.now(UTC).replace(microsecond=0)
    configured = _tg_settings(settings, [94002])
    sid, _ = await _seed_offered_signal(database, now, [94002], symbol="TIMEOUT-RETRY-SWAP-USDT")
    calls = []

    async def fake_delete(_settings, chat, message):
        calls.append((chat, message))
        return "RETRY" if len(calls) == 1 else "DELETED"

    monkeypatch.setattr(interactive, "delete_telegram_message", fake_delete)
    first = await sweep_expired_decisions(database, configured, now=now + timedelta(minutes=15))
    assert first["expired"] == 1 and first["retry"] == 1 and first["telegram_deleted"] == 0
    async with database.session() as session:
        sub = await session.get(ShortTermSignalSubscription, (sid, "94002"))
        assert sub is not None and sub.decision == "EXPIRED_TIMEOUT"
        assert sub.context["timeout_delete_pending"] is True
    # A new invocation models restart: pending state lives in PostgreSQL, not process memory.
    second = await sweep_expired_decisions(database, configured, now=now + timedelta(minutes=16))
    assert second["telegram_deleted"] == 1 and len(calls) == 2
    async with database.session() as session:
        sub = await session.get(ShortTermSignalSubscription, (sid, "94002"))
        assert sub is not None and sub.context["timeout_delete_pending"] is False
        assert sub.context["timeout_delete_result"] == "DELETED"
    third = await sweep_expired_decisions(database, configured, now=now + timedelta(minutes=17))
    assert third["examined"] == 0 and len(calls) == 2


@pytest.mark.asyncio
async def test_timeout_does_not_delete_an_entered_subscription(database, settings, monkeypatch):
    from titan.modules.short_term import interactive

    now = datetime.now(UTC).replace(microsecond=0)
    configured = _tg_settings(settings, [94003])
    sid, _ = await _seed_offered_signal(database, now, [94003], symbol="TIMEOUT-ENTERED-SWAP-USDT")
    async with database.session() as session:
        sub = await session.get(ShortTermSignalSubscription, (sid, "94003"))
        assert sub is not None
        sub.decision = "ENTERED"
        sub.monitor_status = "ENTERED"

    async def forbidden_delete(*_args):
        raise AssertionError("entered signal must not be deleted")

    monkeypatch.setattr(interactive, "delete_telegram_message", forbidden_delete)
    result = await sweep_expired_decisions(database, configured, now=now + timedelta(minutes=16))
    assert result["examined"] == 0


@pytest.mark.asyncio
async def test_delete_forbidden_is_not_misreported_as_message_absent(settings):
    configured = _tg_settings(settings, [94004])
    with respx.mock(assert_all_called=True) as router:
        router.post("https://api.telegram.org/botigate-secret-token/deleteMessage").mock(
            return_value=Response(
                400, json={"ok": False, "description": "Bad Request: message can't be deleted"}
            )
        )
        assert await telegram.delete_telegram_message(configured, 94004, 1) == "RETRY"
    with respx.mock(assert_all_called=True) as router:
        router.post("https://api.telegram.org/botigate-secret-token/deleteMessage").mock(
            return_value=Response(
                400, json={"ok": False, "description": "Bad Request: message to delete not found"}
            )
        )
        assert await telegram.delete_telegram_message(configured, 94004, 1) == "NOT_FOUND"


@pytest.mark.asyncio
async def test_timeout_retry_persists_in_disposable_postgres(monkeypatch):
    from titan.modules.short_term import interactive

    url = os.getenv("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    settings = Settings(environment="test", database_url=url)
    configured = _tg_settings(settings, [94005])
    db = Database(settings)
    now = datetime.now(UTC).replace(microsecond=0)
    tag = uuid4().hex[:10]
    try:
        sid, _ = await _seed_offered_signal(db, now, [94005], symbol=f"RETRY-{tag}-SWAP-USDT")
        outcomes = iter(("RETRY", "DELETED"))

        async def fake_delete(*_args):
            return next(outcomes)

        monkeypatch.setattr(interactive, "delete_telegram_message", fake_delete)
        first = await sweep_expired_decisions(db, configured, now=now + timedelta(minutes=15))
        assert first["expired"] == 1 and first["retry"] == 1
        async with db.session() as session:
            sub = await session.get(ShortTermSignalSubscription, (sid, "94005"))
            assert sub is not None and sub.context["timeout_delete_pending"] is True
        second = await sweep_expired_decisions(db, configured, now=now + timedelta(minutes=16))
        assert second["telegram_deleted"] == 1
        async with db.session() as session:
            sub = await session.get(ShortTermSignalSubscription, (sid, "94005"))
            assert sub is not None and sub.context["timeout_delete_pending"] is False
    finally:
        await db.dispose()


def test_friendly_keyboard_keeps_callback_identifiers_and_deadline():
    from titan.modules.short_term.interactive import offer_text

    signal_id = str(uuid4())
    buttons = signal_keyboard(signal_id)["inline_keyboard"][0]
    assert [item["callback_data"] for item in buttons] == [f"st:in:{signal_id}", f"st:skip:{signal_id}"]
    assert [item["text"] for item in buttons] == ["✅ وارد میشم", "❌ وارد نمیشم"]
    text = offer_text("پایه", datetime(2026, 12, 6, 15, tzinfo=UTC))
    assert "این پیام کلاً پاک می‌شه" in text and "به‌وقت تهران" in text
