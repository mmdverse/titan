import asyncio
from typing import Any

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from titan.exchange.toobit.client import _infer_priority
from titan.exchange.toobit.rate_limit import (
    PRIORITY_BULK,
    PRIORITY_CRITICAL,
    PRIORITY_NORMAL,
    AsyncTokenBucket,
    SharedToobitRateLimiter,
)


def test_endpoint_priority_inference() -> None:
    assert _infer_priority("/quote/v1/klines", {"interval": "1m"}) == PRIORITY_NORMAL
    # 3m/5m are derived locally from 1m; HTTP catch-up fallbacks yield to fresh 1m closes.
    assert _infer_priority("/quote/v1/klines", {"interval": "3m"}) == PRIORITY_BULK
    assert _infer_priority("/quote/v1/klines", {"interval": "5m"}) == PRIORITY_BULK
    assert _infer_priority("/quote/v1/klines", {"interval": "15m"}) == PRIORITY_BULK
    assert _infer_priority("/quote/v1/klines", {"interval": "1h"}) == PRIORITY_BULK
    assert _infer_priority("/quote/v1/openInterest", {"symbol": "BTC-SWAP-USDT"}) == PRIORITY_BULK
    assert _infer_priority("/quote/v1/depth", {"symbol": "BTC-SWAP-USDT"}) == PRIORITY_BULK
    assert _infer_priority("/quote/v1/contract/ticker/24hr", {"symbol": "BTC-SWAP-USDT"}) == PRIORITY_CRITICAL
    assert _infer_priority("/quote/v1/contract/ticker/24hr", {}) == PRIORITY_NORMAL


@pytest.mark.asyncio
async def test_local_fallback_splits_global_budget_and_caps_bulk(monkeypatch) -> None:
    limiter = SharedToobitRateLimiter(None, global_per_minute=2400, low_priority_per_minute=900)
    # Per-instance local fallback gets half of global (1200/min) and half of bulk (450/min).
    assert limiter._local_global.capacity == 1200
    assert limiter._local_low.capacity == 450

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        # Simulate time passing so refill progresses without real waiting.
        limiter._local_global.updated_at -= max(delay, 0.1)
        limiter._local_low.updated_at -= max(delay, 0.1)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    # Drain all 450 bulk tokens in 3 concurrent-ish requests of 150; 4th must wait on bulk bucket.
    for _ in range(3):
        await limiter.acquire(150, priority=PRIORITY_BULK)
    assert not sleeps
    await limiter.acquire(150, priority=PRIORITY_BULK)
    assert len(sleeps) == 1

    # Global still has 1200 - 600 = 600 tokens: P1 can proceed immediately even though P2 waited.
    sleeps.clear()
    await limiter.acquire(100, priority=PRIORITY_NORMAL)
    assert not sleeps


@pytest.mark.asyncio
async def test_redis_limiter_uses_low_subbucket_only_for_bulk_and_retries_on_wait(monkeypatch) -> None:
    limiter = SharedToobitRateLimiter(
        "redis://localhost:6379/0", global_per_minute=2400, low_priority_per_minute=900
    )
    calls: list[tuple[int, int, int]] = []
    responses = [[0, 25], [1, 0]]

    async def fake_eval(script: str, numkeys: int, *args: Any) -> list[int]:
        # args = (global_key, low_key, g_cap, g_rate, l_cap, l_rate, weight, is_low)
        weight = int(args[6])
        is_low = int(args[7])
        calls.append((numkeys, weight, is_low))
        return responses.pop(0)

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(limiter._redis, "eval", fake_eval)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    await limiter.acquire(10, priority=PRIORITY_BULK)
    assert calls == [(2, 10, 1), (2, 10, 1)]
    assert sleeps == [pytest.approx(0.025)]

    calls.clear()
    responses.append([1, 0])
    await limiter.acquire(40, priority=PRIORITY_NORMAL)
    assert calls == [(2, 40, 0)]
    await limiter.close()


@pytest.mark.asyncio
async def test_redis_outage_falls_back_to_local_bucket_with_cooldown(monkeypatch) -> None:
    limiter = SharedToobitRateLimiter(
        "redis://localhost:6379/0", global_per_minute=2400, low_priority_per_minute=900
    )
    eval_calls = 0

    async def failing_eval(*args: Any, **kwargs: Any) -> Any:
        nonlocal eval_calls
        eval_calls += 1
        raise RedisConnectionError("redis down")

    monkeypatch.setattr(limiter._redis, "eval", failing_eval)

    await limiter.acquire(5, priority=PRIORITY_NORMAL)
    await limiter.acquire(5, priority=PRIORITY_NORMAL)
    assert eval_calls == 1  # second call uses cooldown without hitting Redis
    assert limiter._local_global.tokens == pytest.approx(1200 - 10)
    await limiter.close()


@pytest.mark.asyncio
async def test_redis_eval_is_serialized_under_high_concurrency(monkeypatch) -> None:
    limiter = SharedToobitRateLimiter(
        "redis://localhost:6379/0", global_per_minute=2400, low_priority_per_minute=900
    )
    in_flight = 0
    max_in_flight = 0
    calls = 0

    async def contended_eval(*args: Any, **kwargs: Any) -> list[int]:
        nonlocal in_flight, max_in_flight, calls
        in_flight += 1
        calls += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.001)
        in_flight -= 1
        return [1, 0]

    monkeypatch.setattr(limiter._redis, "eval", contended_eval)
    await asyncio.gather(*(limiter.acquire(1, priority=PRIORITY_NORMAL) for _ in range(64)))
    assert calls == 64
    assert max_in_flight == 1
    assert limiter._redis_retry_at == 0.0
    await limiter.close()


@pytest.mark.asyncio
async def test_shared_sync_schedules_1m_before_higher_timeframes(database, settings, monkeypatch) -> None:
    from types import SimpleNamespace

    from tests.unit.test_expanded_engines import _contract
    from titan.modules.market_data import shared

    real_semaphore = asyncio.Semaphore
    monkeypatch.setattr(shared.asyncio, "Semaphore", lambda _n: real_semaphore(1))
    now = __import__("datetime").datetime.now(__import__("datetime").UTC)
    async with database.session() as session:
        await _contract(session, symbol="ORDER-SWAP-USDT")
    started: list[str] = []

    async def fake_sync(session, client, contract, timeframe, **kwargs):
        started.append(timeframe)
        return {"validation": SimpleNamespace(status="PASS", valid_count=3), "inserted": 1, "updated": 0}

    monkeypatch.setattr(shared, "sync_candles", fake_sync)
    await shared.sync_shared_market_candles(
        database, None, settings, timeframes=("1h", "15m", "1m", "5m"), target_bars=100, now=now
    )
    assert started == ["1m", "5m", "15m", "1h"]


@pytest.mark.asyncio
async def test_token_bucket_rejects_weight_above_capacity() -> None:
    bucket = AsyncTokenBucket(10, 60)
    with pytest.raises(ValueError):
        await bucket.acquire(11)


@pytest.mark.asyncio
async def test_priority_http_limiter_reserves_interactive_slot_and_preempts_bulk_queue() -> None:
    from titan.exchange.toobit.client import PriorityHttpLimiter

    limiter = PriorityHttpLimiter(3)
    gate = asyncio.Event()
    bulk_started = 0
    order: list[str] = []

    async def worker(name: str, priority: int, *, count_bulk: bool = False) -> None:
        nonlocal bulk_started
        async with limiter.slot(priority):
            if count_bulk:
                bulk_started += 1
            order.append(name)
            await gate.wait()

    bulk_tasks = [asyncio.create_task(worker(f"bulk-{i}", PRIORITY_BULK, count_bulk=True)) for i in range(6)]
    await asyncio.sleep(0.02)
    # With limit=3, bulk may hold at most 2 slots; 1 slot stays reserved for interactive work.
    assert bulk_started == 2
    assert limiter._in_flight == 2

    normal_task = asyncio.create_task(worker("normal", PRIORITY_NORMAL))
    await asyncio.sleep(0.02)
    assert order == ["bulk-0", "bulk-1", "normal"]
    assert limiter._in_flight == 3

    # Now all 3 slots are busy: CRITICAL must beat both NORMAL and the 4 queued BULK waiters.
    normal2_task = asyncio.create_task(worker("normal2", PRIORITY_NORMAL))
    critical_task = asyncio.create_task(worker("critical", PRIORITY_CRITICAL))
    await asyncio.sleep(0.02)
    assert not critical_task.done() and not normal2_task.done()

    # Cancelling a queued bulk waiter must neither grant nor leak a slot.
    bulk_tasks[-1].cancel()
    await asyncio.gather(bulk_tasks[-1], return_exceptions=True)
    assert limiter._in_flight == 3

    gate.set()
    await asyncio.gather(critical_task, normal_task, normal2_task, *bulk_tasks[:-1])
    assert order[3:] == ["critical", "normal2", "bulk-2", "bulk-3", "bulk-4"]
    assert limiter._in_flight == 0
    assert limiter._bulk_in_flight == 0
