from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tests.unit.test_entry_policy_24h import _bar, _candidate
from tests.unit.test_expanded_engines import _contract
from titan.db.models import MarketTicker, ShortTermSelectionCandidate
from titan.modules.short_term.delivery_guard import check_candidate_for_delivery
from titan.modules.short_term.selection import enqueue_candidate, reserve_direction_slot
from titan.modules.short_term.service import _persist_candidate, update_short_term_lifecycle


@pytest.mark.asyncio
async def test_delivery_guard_requires_complete_history_and_accepts_prior_entry_touch(database):
    now = datetime.now(UTC).replace(second=30, microsecond=0)
    start = now.replace(second=0) - timedelta(minutes=2)
    async with database.session() as session:
        contract = await _contract(session, symbol="GUARD-SWAP-USDT")
        signal = await _persist_candidate(session, contract, _candidate(start))
        assert signal is not None
        await session.flush()
        session.add(_bar(contract.id, start, 102, 103, 102, 103))
        session.add(
            MarketTicker(
                contract_id=contract.id,
                observed_at=now,
                last_price=Decimal("102"),
                is_stale=False,
                quality_flags=[],
            )
        )
        await session.flush()
        assert await check_candidate_for_delivery(session, signal, now=now) == "DEFER"
        session.add(_bar(contract.id, start + timedelta(minutes=1), 102, 103, 102, 103))
        await session.flush()
        assert await check_candidate_for_delivery(session, signal, now=now) == "VALID"
        bar = _bar(contract.id, start, 100, 103, 102, 101)
        # Update the existing bar rather than duplicate its key.
        from sqlalchemy import select

        from titan.db.models import MarketCandle

        original = await session.scalar(
            select(MarketCandle).where(
                MarketCandle.contract_id == contract.id, MarketCandle.open_time == start
            )
        )
        assert original is not None
        original.low = bar.low
        await session.flush()
        assert await check_candidate_for_delivery(session, signal, now=now) == "VALID"
        original.low = Decimal("89")
        await session.flush()
        assert await check_candidate_for_delivery(session, signal, now=now) == "INVALID"


@pytest.mark.asyncio
async def test_queued_signal_is_not_marked_filled_before_delivery(database):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    start = now - timedelta(minutes=2)
    async with database.session() as session:
        contract = await _contract(session, symbol="QUEUE-FILL-SWAP-USDT")
        signal = await _persist_candidate(session, contract, _candidate(start))
        assert signal is not None
        signal.context = {**signal.context, "selection_queue_v1": True}
        await session.flush()
        signal_id = signal.id
        session.add(_bar(contract.id, start, 100, 102, 101, 101))
    result = await update_short_term_lifecycle(database, now=now)
    assert result["activated"] == 0
    async with database.session() as session:
        from titan.db.models import ShortTermSignal

        assert (await session.get(ShortTermSignal, signal_id)).status == "NEW"


@pytest.mark.asyncio
async def test_rolling_limit_blocks_fourth_direction_across_windows(database):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    async with database.session() as session:
        signals = []
        queued = []
        for i in range(4):
            contract = await _contract(session, symbol=f"RATE-{i}-SWAP-USDT")
            signal = await _persist_candidate(session, contract, _candidate(now))
            assert signal is not None
            await session.flush()
            await enqueue_candidate(session, signal)
            record = await session.get(ShortTermSelectionCandidate, signal.id)
            signals.append(signal)
            queued.append(record)
        for i in range(3):
            assert await reserve_direction_slot(session, queued[i], signals[i], now=now)
        assert not await reserve_direction_slot(
            session, queued[3], signals[3], now=now + timedelta(minutes=4)
        )
        assert await reserve_direction_slot(session, queued[3], signals[3], now=now + timedelta(minutes=5))


@pytest.mark.asyncio
async def test_selected_queue_dispatches_once_with_valid_data(database, settings, monkeypatch):
    from titan.db.models import ShortTermSignal
    from titan.modules.notifications import telegram
    from titan.modules.short_term.selection import close_due_windows, dispatch_selected

    now = datetime.now(UTC)
    start = now.replace(second=0, microsecond=0) - timedelta(minutes=2)
    async with database.session() as session:
        contract = await _contract(session, symbol="DISPATCH-SWAP-USDT")
        signal = await _persist_candidate(session, contract, _candidate(start))
        assert signal is not None
        signal.context = {**signal.context, "selection_queue_v1": True}
        await session.flush()
        signal_id = signal.id
        start_window = await enqueue_candidate(session, signal)
        session.add(_bar(contract.id, start, 102, 103, 102, 103))
        session.add(_bar(contract.id, start + timedelta(minutes=1), 102, 103, 102, 103))
        session.add(
            MarketTicker(
                contract_id=contract.id,
                observed_at=now - timedelta(seconds=1),
                last_price=Decimal("102"),
                is_stale=False,
                quality_flags=[],
            )
        )
    async with database.session() as session:
        assert await close_due_windows(session, now=start_window + timedelta(minutes=5)) == [signal_id]
    calls = []

    async def fake_notify(session, settings, signal_id):
        calls.append(signal_id)
        signal = await session.get(ShortTermSignal, signal_id)
        signal.notified_at = datetime.now(UTC)
        return {"status": "PROCESSED", "deliveries": [{"status": "SENT"}]}

    monkeypatch.setattr(telegram, "notify_short_term_signal", fake_notify)
    result = await dispatch_selected(database, settings)
    assert result["results"] == ["PROCESSED"]
    assert (await dispatch_selected(database, settings))["examined"] == 0
    assert calls == [signal_id]


@pytest.mark.asyncio
async def test_live_guard_refreshes_bounded_candles_without_writing_and_fails_closed(database):
    from types import SimpleNamespace

    from sqlalchemy import func, select

    from titan.db.models import MarketCandle

    now = datetime.now(UTC).replace(second=30, microsecond=0)
    start = now.replace(second=0) - timedelta(minutes=2)

    class FakeClient:
        mode = "valid"
        calls = []

        async def klines(self, symbol, interval, **kwargs):
            self.calls.append((symbol, interval, kwargs))
            if self.mode == "error":
                raise RuntimeError("rate limit")
            output = []
            for i in range(3):
                if self.mode == "gap" and i == 1:
                    continue
                t = start + timedelta(minutes=i)
                low = Decimal("89") if self.mode == "invalid" and i == 2 else Decimal("102")
                output.append(
                    SimpleNamespace(
                        open_time=t,
                        close_time=t + timedelta(minutes=1),
                        open=Decimal("102"),
                        high=Decimal("103"),
                        low=low,
                        close=Decimal("102"),
                        is_closed=i < 2,
                    )
                )
            return output

    async with database.session() as session:
        contract = await _contract(session, symbol="LIVE-SWAP-USDT")
        signal = await _persist_candidate(session, contract, _candidate(start))
        assert signal is not None
        await session.flush()
        client = FakeClient()
        session.info["short_term_market_client"] = client
        assert await check_candidate_for_delivery(session, signal, now=now) == "VALID"
        assert client.calls[0][2]["limit"] == 61
        assert await session.scalar(select(func.count()).select_from(MarketCandle)) == 0
        for mode, expected in [("gap", "DEFER"), ("error", "DEFER"), ("invalid", "INVALID")]:
            client.mode = mode
            assert await check_candidate_for_delivery(session, signal, now=now) == expected


@pytest.mark.asyncio
async def test_selected_real_dispatch_uses_live_data_and_fake_telegram(database, settings, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy import select

    from titan.db.models import ShortTermSignal, TelegramDelivery
    from titan.modules.notifications import telegram
    from titan.modules.short_term.selection import close_due_windows, dispatch_selected

    settings.telegram_enabled = True
    settings.telegram_bot_token = "fake"
    settings.telegram_chat_ids = [712345]
    now = datetime.now(UTC)
    start = now.replace(second=0, microsecond=0) - timedelta(minutes=1)

    class LiveClient:
        calls = 0

        async def klines(self, symbol, interval, **kwargs):
            self.calls += 1
            return [
                SimpleNamespace(
                    open_time=start + timedelta(minutes=i),
                    close_time=start + timedelta(minutes=i + 1),
                    open=Decimal("102"),
                    high=Decimal("103"),
                    low=Decimal("100"),
                    close=Decimal("102"),
                    is_closed=i == 0,
                )
                for i in range(2)
            ]

    sent = []

    class Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True, "result": {"message_id": 123}}

    class FakeHTTP:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, *, json):
            sent.append(json)
            return Response()

    async with database.session() as session:
        contract = await _contract(session, symbol="LIVE-DISPATCH-SWAP-USDT")
        signal = await _persist_candidate(session, contract, _candidate(start))
        assert signal is not None
        signal.context = {**signal.context, "selection_queue_v1": True}
        await session.flush()
        signal_id = signal.id
        window = await enqueue_candidate(session, signal)
    async with database.session() as session:
        await close_due_windows(session, now=window + timedelta(minutes=5))
    monkeypatch.setattr(telegram.httpx, "AsyncClient", FakeHTTP)
    live = LiveClient()
    result = await dispatch_selected(database, settings, client=live)
    assert result["results"] == ["PROCESSED"]
    # Phase-1b live guard verification is reused in Phase 2 instead of repeating exchange
    # HTTP while holding candidate/signal row locks and the contract advisory lock.
    assert len(sent) == 1 and live.calls == 1
    assert (await dispatch_selected(database, settings, client=live))["examined"] == 0
    async with database.session() as session:
        signal = await session.get(ShortTermSignal, signal_id)
        delivery = await session.scalar(
            select(TelegramDelivery).where(TelegramDelivery.message_type == "SHORT_TERM_SIGNAL")
        )
        assert signal.notified_at is not None and delivery.status == "SENT"


@pytest.mark.asyncio
async def test_failed_selected_delivery_retries_only_with_fresh_live_data(database, settings, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy import select

    from titan.db.models import ShortTermSignal, TelegramDelivery
    from titan.modules.notifications import telegram
    from titan.modules.short_term.selection import close_due_windows, dispatch_selected

    settings.telegram_enabled = True
    settings.telegram_bot_token = "fake"
    settings.telegram_chat_ids = [812345]
    now = datetime.now(UTC)
    start = now.replace(second=0, microsecond=0) - timedelta(minutes=1)

    class LiveClient:
        valid = True

        async def klines(self, symbol, interval, **kwargs):
            if not self.valid:
                raise RuntimeError("unavailable")
            return [
                SimpleNamespace(
                    open_time=start + timedelta(minutes=i),
                    close_time=start + timedelta(minutes=i + 1),
                    open=Decimal("102"),
                    high=Decimal("103"),
                    low=Decimal("102"),
                    close=Decimal("102"),
                    is_closed=i == 0,
                )
                for i in range(2)
            ]

    calls = []

    class Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True, "result": {"message_id": 123}}

    class FakeHTTP:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, *, json):
            calls.append(json)
            if len(calls) == 1:
                raise RuntimeError("simulated connection error")
            return Response()

    async with database.session() as session:
        contract = await _contract(session, symbol="RETRY-LIVE-SWAP-USDT")
        signal = await _persist_candidate(session, contract, _candidate(start))
        assert signal is not None
        signal.context = {**signal.context, "selection_queue_v1": True}
        await session.flush()
        signal_id = signal.id
        window = await enqueue_candidate(session, signal)
    async with database.session() as session:
        await close_due_windows(session, now=window + timedelta(minutes=5))
    monkeypatch.setattr(telegram.httpx, "AsyncClient", FakeHTTP)
    live = LiveClient()
    await dispatch_selected(database, settings, client=live)
    assert len(calls) == 1
    live.valid = False
    async with database.session() as session:
        session.info["short_term_market_client"] = live
        assert (await telegram.retry_failed_deliveries(session, settings))["sent"] == 0
    assert len(calls) == 1
    live.valid = True
    async with database.session() as session:
        session.info["short_term_market_client"] = live
        assert (await telegram.retry_failed_deliveries(session, settings))["sent"] == 1
    assert len(calls) == 2
    async with database.session() as session:
        signal = await session.get(ShortTermSignal, signal_id)
        delivery = await session.scalar(
            select(TelegramDelivery).where(TelegramDelivery.message_type == "SHORT_TERM_SIGNAL")
        )
        assert signal.notified_at is not None and delivery.status == "SENT"


@pytest.mark.asyncio
async def test_undelivered_queue_does_not_starve_active_lifecycle(database):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    start = now - timedelta(minutes=2)
    async with database.session() as session:
        for i in range(4):
            contract = await _contract(session, symbol=f"STARVE-{i}-SWAP-USDT")
            signal = await _persist_candidate(session, contract, _candidate(start))
            assert signal is not None
            if i < 3:
                signal.context = {**signal.context, "selection_queue_v1": True}
            else:
                signal.status = "ACTIVE"
                signal.context = {
                    **signal.context,
                    "lifecycle_checkpoint_v1": {"next_open": start.isoformat()},
                }
                session.add(_bar(contract.id, start, 101, 106, 101, 105))
    result = await update_short_term_lifecycle(database, now=now, limit=1)
    assert result["checked"] == 1 and result["targets"] == 1


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_prior_entry_touch_is_not_fill_or_invalidation_but_target_and_stop_are(direction):
    from dataclasses import replace
    from types import SimpleNamespace

    from titan.modules.short_term.delivery_guard import _check_range

    candidate = _candidate(datetime.now(UTC))
    if direction == "SHORT":
        candidate = replace(candidate, direction="SHORT", stop_loss=110, tp1=95, tp2=92, tp3=88)
    touch = SimpleNamespace(open=100, high=102, low=99, close=101, quality_flags=[])
    target = SimpleNamespace(
        open=100,
        high=106 if direction == "LONG" else 102,
        low=99 if direction == "LONG" else 94,
        close=101,
        quality_flags=[],
    )
    stop = SimpleNamespace(
        open=100,
        high=102 if direction == "LONG" else 111,
        low=89 if direction == "LONG" else 99,
        close=101,
        quality_flags=[],
    )
    assert _check_range(touch, candidate) == "VALID"
    assert _check_range(target, candidate) == "INVALID"
    assert _check_range(stop, candidate) == "INVALID"


async def test_dispatch_selected_releases_db_transaction_before_live_http(database, settings, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from titan.exchange.toobit.rate_limit import PRIORITY_CRITICAL
    from titan.modules.notifications import telegram
    from titan.modules.short_term.selection import close_due_windows, dispatch_selected

    now = datetime.now(UTC)
    start = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
    released: list[AsyncSession] = []
    http_tx_states: list[tuple[int | None, bool | None]] = []
    orig_rollback = AsyncSession.rollback

    async def spy_rollback(self):
        if self.info.get("short_term_market_client") is not None and self.in_transaction():
            released.append(self)
        return await orig_rollback(self)

    class GuardClient:
        async def klines(self, symbol, interval, **kwargs):
            assert kwargs.get("priority") == PRIORITY_CRITICAL
            assert len(released) == 1
            http_tx_states.append((id(released[0]), released[0].in_transaction()))
            return [
                SimpleNamespace(
                    open_time=start + timedelta(minutes=i),
                    close_time=start + timedelta(minutes=i + 1),
                    open=Decimal("102"),
                    high=Decimal("103"),
                    low=Decimal("102"),
                    close=Decimal("102"),
                    is_closed=i == 0,
                )
                for i in range(2)
            ]

    class OkHTTP:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, *, json):
            return SimpleNamespace(
                status_code=200,
                raise_for_status=lambda: None,
                json=lambda: {"ok": True, "result": {"message_id": 321}},
            )

    monkeypatch.setattr(AsyncSession, "rollback", spy_rollback)
    monkeypatch.setattr(telegram.httpx, "AsyncClient", OkHTTP)
    async with database.session() as session:
        contract = await _contract(session, symbol="NOTX-LIVE-SWAP-USDT")
        signal = await _persist_candidate(session, contract, _candidate(start))
        assert signal is not None
        signal.context = {**signal.context, "selection_queue_v1": True}
        await session.flush()
        window = await enqueue_candidate(session, signal)
    async with database.session() as session:
        await close_due_windows(session, now=window + timedelta(minutes=5))

    result = await dispatch_selected(database, settings, client=GuardClient())
    assert result["examined"] == 1
    # First klines call runs in the pre-delivery check session with NO open transaction.
    assert http_tx_states and http_tx_states[0][1] is False
