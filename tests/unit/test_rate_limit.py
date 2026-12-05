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
    assert _infer_priority("/quote/v1/klines", {"interval": "3m"}) == PRIORITY_NORMAL
    assert _infer_priority("/quote/v1/klines", {"interval": "5m"}) == PRIORITY_NORMAL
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
async def test_token_bucket_rejects_weight_above_capacity() -> None:
    bucket = AsyncTokenBucket(10, 60)
    with pytest.raises(ValueError):
        await bucket.acquire(11)
