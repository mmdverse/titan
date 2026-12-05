"""Shared Toobit request-weight limiter (Redis Lua) with a conservative local fallback.

Toobit enforces a single IP-wide REQUEST_WEIGHT ceiling (3000/min). The worker loop and the
Telegram bot thread each own a ``ToobitPublicClient``; independent local buckets previously
allowed up to 4800/min combined. When ``TITAN_REDIS_URL`` is set, both clients share one atomic
Redis token bucket plus a P2 sub-budget so bulk OI / higher-TF / depth traffic can never starve
P0/P1 lifecycle and primary-timeframe ingestion.
"""

import asyncio
import time
from typing import Any

from redis.exceptions import RedisError

from titan.core.logging import get_logger

# Priority classes: 0 = active lifecycle price checks, 1 = primary TFs / snapshot, 2 = bulk/OI/depth.
PRIORITY_CRITICAL = 0
PRIORITY_NORMAL = 1
PRIORITY_BULK = 2

_LUA_ACQUIRE = """
local global_key = KEYS[1]
local low_key = KEYS[2]
local global_cap = tonumber(ARGV[1])
local global_rate = tonumber(ARGV[2])
local low_cap = tonumber(ARGV[3])
local low_rate = tonumber(ARGV[4])
local weight = tonumber(ARGV[5])
local is_low = tonumber(ARGV[6])

local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000.0 + math.floor(tonumber(t[2]) / 1000.0)

local function refill(key, cap, rate)
    local tokens = cap
    local ts = now
    local existing = redis.call('HMGET', key, 'tokens', 'ts')
    if existing[1] then
        tokens = tonumber(existing[1])
        ts = tonumber(existing[2])
        local elapsed = now - ts
        if elapsed > 0 then
            tokens = math.min(cap, tokens + (elapsed / 1000.0) * rate)
        end
    end
    return tokens, ts
end

local g_tokens, g_ts = refill(global_key, global_cap, global_rate)
local l_tokens, l_ts = 0, now
if is_low == 1 then
    l_tokens, l_ts = refill(low_key, low_cap, low_rate)
end

local g_wait = 0.0
if g_tokens < weight then
    g_wait = (weight - g_tokens) / global_rate * 1000.0
end
local l_wait = 0.0
if is_low == 1 and l_tokens < weight then
    l_wait = (weight - l_tokens) / low_rate * 1000.0
end

local wait_ms = math.max(g_wait, l_wait)
if wait_ms <= 0 then
    g_tokens = g_tokens - weight
    if is_low == 1 then
        l_tokens = l_tokens - weight
    end
end

-- Persist refilled (and possibly deducted) state atomically; idle keys expire after 2 minutes.
redis.call('HMSET', global_key, 'tokens', string.format('%.6f', g_tokens), 'ts', string.format('%.3f', g_ts))
redis.call('PEXPIRE', global_key, 120000)
if is_low == 1 then
    redis.call('HMSET', low_key, 'tokens', string.format('%.6f', l_tokens), 'ts', string.format('%.3f', l_ts))
    redis.call('PEXPIRE', low_key, 120000)
end

if wait_ms <= 0 then
    return {1, 0}
end
return {0, math.max(1, math.ceil(wait_ms))}
"""


class AsyncTokenBucket:
    """In-process async request-weight limiter (used when Redis is unavailable)."""

    def __init__(self, capacity: int, refill_per_minute: int):
        self.capacity = float(capacity)
        self.tokens = float(capacity)
        self.refill_per_second = refill_per_minute / 60.0
        self.updated_at = time.monotonic()
        self._lock = asyncio.Lock()

    def try_acquire(self, weight: int) -> float:
        """Return 0.0 when granted, otherwise seconds until enough tokens refill."""
        if weight > self.capacity:
            raise ValueError("request weight exceeds limiter capacity")
        now = time.monotonic()
        elapsed = max(0.0, now - self.updated_at)
        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_second)
        self.updated_at = now
        if self.tokens >= weight:
            self.tokens -= weight
            return 0.0
        return (weight - self.tokens) / self.refill_per_second

    async def acquire(self, weight: int) -> None:
        if weight > self.capacity:
            raise ValueError("request weight exceeds limiter capacity")
        while True:
            async with self._lock:
                delay = self.try_acquire(weight)
                if delay <= 0.0:
                    return
            await asyncio.sleep(max(delay, 0.001))


class SharedToobitRateLimiter:
    def __init__(
        self,
        redis_url: str | None,
        *,
        global_per_minute: int = 2400,
        low_priority_per_minute: int = 900,
        namespace: str = "titan:toobit:weight",
    ):
        self.redis_url = redis_url
        self.global_per_minute = global_per_minute
        self.low_priority_per_minute = min(low_priority_per_minute, global_per_minute)
        self.namespace = namespace
        self._redis: Any = None
        self._redis_retry_at = 0.0
        # Lua EVAL is sub-millisecond; serializing it per client instance keeps at most 1
        # pooled Redis connection in flight even when 1,500+ candle tasks call acquire()
        # concurrently (previously exhausted max_connections=16 -> false "outage" cooldown).
        self._eval_lock = asyncio.Lock()
        self.log = get_logger("toobit-rate-limit")
        # Conservative fallback: half of each budget per client instance so worker + bot <= ceiling.
        self._local_global = AsyncTokenBucket(
            max(global_per_minute // 2, 60), max(global_per_minute // 2, 60)
        )
        self._local_low = AsyncTokenBucket(
            max(self.low_priority_per_minute // 2, 30),
            max(self.low_priority_per_minute // 2, 30),
        )
        if redis_url:
            from redis.asyncio import Redis

            # A 1.0s socket timeout fires during brief event-loop stalls on a 1-vCPU host,
            # causing needless connection churn and mid-transaction HTTP stalls. 3s read /
            # 2s connect + periodic health checks keep pooled connections warm without masking
            # a real Redis outage (15s local-bucket cooldown below).
            self._redis = Redis.from_url(
                redis_url,
                decode_responses=True,
                socket_timeout=3.0,
                socket_connect_timeout=2.0,
                health_check_interval=30,
                max_connections=16,
            )

    async def _acquire_local(self, weight: int, priority: int) -> None:
        if priority >= PRIORITY_BULK:
            await asyncio.gather(self._local_global.acquire(weight), self._local_low.acquire(weight))
        else:
            await self._local_global.acquire(weight)

    async def acquire(self, weight: int, *, priority: int = PRIORITY_NORMAL) -> None:
        if weight <= 0:
            return
        if priority >= PRIORITY_BULK and weight > self.low_priority_per_minute:
            raise ValueError("bulk request weight exceeds low-priority bucket capacity")
        if self._redis is None or time.monotonic() < self._redis_retry_at:
            await self._acquire_local(weight, priority)
            return

        is_low = 1 if priority >= PRIORITY_BULK else 0
        while True:
            try:
                async with self._eval_lock:
                    if time.monotonic() < self._redis_retry_at:
                        await self._acquire_local(weight, priority)
                        return
                    allowed, wait_ms = await self._redis.eval(
                        _LUA_ACQUIRE,
                        2,
                        f"{self.namespace}:global",
                        f"{self.namespace}:low",
                        self.global_per_minute,
                        self.global_per_minute / 60.0,
                        self.low_priority_per_minute,
                        self.low_priority_per_minute / 60.0,
                        weight,
                        is_low,
                    )
            except (RedisError, OSError) as exc:
                self._redis_retry_at = time.monotonic() + 15.0
                self.log.warning(
                    "toobit_redis_limiter_fallback",
                    error=str(exc),
                    fallback_global_per_minute=int(self._local_global.capacity),
                )
                await self._acquire_local(weight, priority)
                return
            if int(allowed) == 1:
                return
            # Bound each sleep so task cancellation on shutdown stays prompt and avoid herd wakeup.
            delay = min(max(int(wait_ms) / 1000.0, 0.005), 5.0)
            await asyncio.sleep(delay)

    def estimated_local_wait(self, weight: int, *, priority: int = PRIORITY_NORMAL) -> float:
        if priority >= PRIORITY_BULK:
            # Peek without mutating: approximate using current token levels.
            g_wait = max(0.0, weight - self._local_global.tokens) / self._local_global.refill_per_second
            l_wait = max(0.0, weight - self._local_low.tokens) / self._local_low.refill_per_second
            return max(g_wait, l_wait)
        return max(0.0, weight - self._local_global.tokens) / self._local_global.refill_per_second

    async def close(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None


__all__ = [
    "PRIORITY_BULK",
    "PRIORITY_CRITICAL",
    "PRIORITY_NORMAL",
    "AsyncTokenBucket",
    "SharedToobitRateLimiter",
]
