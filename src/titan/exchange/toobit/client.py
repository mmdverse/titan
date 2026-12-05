import asyncio
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from titan.core.config import Settings
from titan.core.logging import get_logger
from titan.exchange.toobit.rate_limit import (
    PRIORITY_BULK,
    PRIORITY_CRITICAL,
    PRIORITY_NORMAL,
    AsyncTokenBucket,  # noqa: F401  (re-exported for backward compatibility)
    SharedToobitRateLimiter,
)
from titan.exchange.toobit.schemas import Candle, OrderBook

INTERVAL_MS: dict[str, int] = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "6h": 21_600_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
    "1w": 604_800_000,
}
SUPPORTED_TIMEFRAMES = ("1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d")


class ToobitError(RuntimeError):
    pass


class RetryableToobitError(ToobitError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def _infer_priority(path: str, params: dict[str, Any]) -> int:
    if path in {"/quote/v1/openInterest", "/quote/v1/depth"} or "history" in path:
        return PRIORITY_BULK
    if path == "/quote/v1/klines":
        # Only 1m shares the interactive/normal lane; 3m/5m are derived locally from 1m
        # and any HTTP catch-up fallback must yield to fresh 1m closes via PRIORITY_BULK.
        return PRIORITY_NORMAL if params.get("interval") == "1m" else PRIORITY_BULK
    if path == "/quote/v1/contract/ticker/24hr" and params.get("symbol"):
        return PRIORITY_CRITICAL
    return PRIORITY_NORMAL


def utc_from_ms(value: int | str | float) -> datetime:
    return datetime.fromtimestamp(float(value) / 1000.0, tz=UTC)


def decimal_or_none(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


class PriorityHttpLimiter:
    """Bounded HTTP concurrency with strict priority lanes and a reserved interactive slot.

    A plain FIFO Semaphore lets a 1,500-request candle backfill sit ahead of a pre-delivery
    guard check for tens of seconds while the caller holds a short DB transaction. Bulk
    traffic may use at most ``limit - 1`` slots so CRITICAL/NORMAL requests start within
    one in-flight HTTP round-trip instead of waiting behind the backfill queue.
    """

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self.limit = limit
        self.bulk_limit = max(1, limit - 1) if limit > 1 else 1
        self._in_flight = 0
        self._bulk_in_flight = 0
        self._waiters: dict[int, deque[asyncio.Future[None]]] = {
            PRIORITY_CRITICAL: deque(),
            PRIORITY_NORMAL: deque(),
            PRIORITY_BULK: deque(),
        }

    @staticmethod
    def _lane(priority: int) -> int:
        return min(max(priority, PRIORITY_CRITICAL), PRIORITY_BULK)

    def _can_start(self, lane: int) -> bool:
        if self._in_flight >= self.limit:
            return False
        return not (lane >= PRIORITY_BULK and self._bulk_in_flight >= self.bulk_limit)

    def _grant(self, lane: int) -> None:
        self._in_flight += 1
        if lane >= PRIORITY_BULK:
            self._bulk_in_flight += 1

    def _wake_next(self) -> None:
        for lane in (PRIORITY_CRITICAL, PRIORITY_NORMAL, PRIORITY_BULK):
            queue = self._waiters[lane]
            while queue:
                waiter = queue[0]
                if waiter.done():
                    queue.popleft()
                    continue
                if not self._can_start(lane):
                    break
                queue.popleft()
                self._grant(lane)
                waiter.set_result(None)

    async def acquire(self, priority: int = PRIORITY_NORMAL) -> None:
        lane = self._lane(priority)
        queued_ahead = any(self._waiters[p] for p in range(PRIORITY_CRITICAL, lane + 1))
        if not queued_ahead and self._can_start(lane):
            self._grant(lane)
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters[lane].append(waiter)
        self._wake_next()
        try:
            await waiter
        except BaseException:
            if waiter.done() and not waiter.cancelled():
                self.release(lane)
            else:
                waiter.cancel()
            raise

    def release(self, priority: int = PRIORITY_NORMAL) -> None:
        lane = self._lane(priority)
        self._in_flight -= 1
        if lane >= PRIORITY_BULK:
            self._bulk_in_flight -= 1
        self._wake_next()

    @asynccontextmanager
    async def slot(self, priority: int = PRIORITY_NORMAL) -> AsyncIterator[None]:
        lane = self._lane(priority)
        await self.acquire(lane)
        try:
            yield
        finally:
            self.release(lane)


class ToobitPublicClient:
    """Toobit public market-data client. There are deliberately no private/order methods."""

    def __init__(self, settings: Settings, http_client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.base_url = settings.toobit_rest_url.rstrip("/")
        self._owns_http = http_client is None
        self.http = http_client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(settings.toobit_timeout_seconds),
            headers={"Accept": "application/json", "User-Agent": "TITAN/0.1 public-market-data"},
            follow_redirects=False,
        )
        self.bucket = SharedToobitRateLimiter(
            settings.redis_url,
            global_per_minute=settings.toobit_requests_per_minute,
            low_priority_per_minute=settings.toobit_low_priority_per_minute,
        )
        self.semaphore = PriorityHttpLimiter(settings.toobit_max_concurrency)
        self.log = get_logger("toobit")
        self.metrics: dict[str, int | float | None] = {
            "requests": 0,
            "retries": 0,
            "errors": 0,
            "last_latency_ms": None,
            "rate_limit_remaining": None,
        }

    async def close(self) -> None:
        await self.bucket.close()
        if self._owns_http:
            await self.http.aclose()

    async def __aenter__(self) -> "ToobitPublicClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def request(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        weight: int = 1,
        priority: int | None = None,
    ) -> Any:
        clean_params = {key: value for key, value in (params or {}).items() if value is not None}
        resolved_priority = _infer_priority(path, clean_params) if priority is None else priority
        await self.bucket.acquire(weight, priority=resolved_priority)
        for attempt in range(self.settings.toobit_max_retries + 1):
            started = time.perf_counter()
            try:
                async with self.semaphore.slot(resolved_priority):
                    response = await self.http.get(path, params=clean_params)
                    latency_ms = (time.perf_counter() - started) * 1000
                    self.metrics["requests"] = int(self.metrics["requests"] or 0) + 1
                    self.metrics["last_latency_ms"] = round(latency_ms, 3)
                    remaining = response.headers.get("x-api-limit-status")
                    if remaining is not None:
                        try:
                            self.metrics["rate_limit_remaining"] = int(remaining)
                        except ValueError:
                            pass
                    if response.status_code == 429 or response.status_code >= 500:
                        retry_after = None
                        reset = response.headers.get("x-api-limit-reset-timestamp")
                        if reset:
                            try:
                                retry_after = max(0.0, int(reset) / 1000 - time.time())
                            except ValueError:
                                pass
                        raise RetryableToobitError(
                            f"Toobit HTTP {response.status_code} on {path}", retry_after=retry_after
                        )
                    if response.status_code >= 400:
                        self.metrics["errors"] = int(self.metrics["errors"] or 0) + 1
                        raise ToobitError(
                            f"Toobit HTTP {response.status_code} on {path}: {response.text[:200]}"
                        )
                    payload = response.json()
                    if isinstance(payload, dict) and payload.get("code") not in (None, 0, 200, "0", "200"):
                        detail = payload.get("msg") or payload.get("message")
                        raise ToobitError(f"Toobit API error {payload.get('code')}: {detail}")
                    return payload
            except (RetryableToobitError, httpx.TimeoutException, httpx.NetworkError) as exc:
                self.metrics["errors"] = int(self.metrics["errors"] or 0) + 1
                if attempt >= self.settings.toobit_max_retries:
                    raise ToobitError(str(exc)) from exc
                self.metrics["retries"] = int(self.metrics["retries"] or 0) + 1
                retry_after = exc.retry_after if isinstance(exc, RetryableToobitError) else None
                delay = retry_after if retry_after is not None else min(10.0, 0.4 * (2**attempt))
                self.log.warning(
                    "toobit_retry",
                    path=path,
                    attempt=attempt + 1,
                    delay_seconds=round(delay, 3),
                    error=str(exc),
                )
                await asyncio.sleep(delay)
        raise ToobitError("unreachable retry state")

    async def server_time(self) -> datetime:
        payload = await self.request("/api/v1/time")
        return utc_from_ms(payload["serverTime"])

    async def exchange_info(self) -> dict[str, Any]:
        return await self.request("/api/v1/exchangeInfo")

    async def tickers(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return await self.request(
            "/quote/v1/contract/ticker/24hr",
            params={"symbol": symbol, "realtimeInterval": "24h"},
            weight=1 if symbol else 40,
        )

    async def book_tickers(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return await self.request("/quote/v1/contract/ticker/bookTicker", params={"symbol": symbol})

    async def mark_prices(self, symbol: str | None = None) -> list[dict[str, Any]]:
        payload = await self.request("/quote/v1/markPrice", params={"symbol": symbol})
        return payload if isinstance(payload, list) else [payload]

    async def funding_rates(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return await self.request("/api/v1/futures/fundingRate", params={"symbol": symbol})

    async def funding_history(
        self,
        symbol: str,
        *,
        from_id: int | None = None,
        end_id: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return await self.request(
            "/api/v1/futures/historyFundingRate",
            params={"symbol": symbol, "fromId": from_id, "endId": end_id, "limit": limit},
        )

    async def open_interest(self, symbol: str, *, priority: int = PRIORITY_BULK) -> list[dict[str, Any]]:
        payload = await self.request("/quote/v1/openInterest", params={"symbol": symbol}, priority=priority)
        return payload.get("openInterestList", [])

    async def long_short_ratio(
        self,
        symbol: str,
        *,
        period: str = "1h",
        limit: int = 30,
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> list[dict[str, Any]]:
        return await self.request(
            "/quote/v1/globalLongShortAccountRatio",
            params={
                "symbol": symbol,
                "period": period,
                "limit": limit,
                "startTime": start_time,
                "endTime": end_time,
            },
        )

    async def index_prices(self, symbol: str | None = None) -> dict[str, Any]:
        return await self.request("/quote/v1/index", params={"symbol": symbol})

    async def order_book(self, symbol: str, limit: int = 20) -> OrderBook:
        weight = 10 if limit >= 1000 else 5 if limit >= 500 else 1
        payload = await self.request(
            "/quote/v1/depth", params={"symbol": symbol, "limit": limit}, weight=weight
        )
        bids = tuple(
            (Decimal(str(price)), Decimal(str(quantity))) for price, quantity in payload.get("b", [])
        )
        asks = tuple(
            (Decimal(str(price)), Decimal(str(quantity))) for price, quantity in payload.get("a", [])
        )
        timestamp = payload.get("t")
        return OrderBook(
            symbol=symbol,
            exchange_time=utc_from_ms(timestamp) if timestamp else None,
            bids=bids,
            asks=asks,
        )

    async def klines(
        self,
        symbol: str,
        interval: str,
        *,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = 1000,
        server_now: datetime | None = None,
        priority: int | None = None,
    ) -> list[Candle]:
        if interval not in INTERVAL_MS:
            raise ValueError(f"unsupported Toobit interval: {interval}")
        if not 1 <= limit <= 1000:
            raise ValueError("Toobit kline limit must be between 1 and 1000")
        rows = await self.request(
            "/quote/v1/klines",
            params={
                "symbol": symbol,
                "interval": interval,
                "startTime": start_time,
                "endTime": end_time,
                "limit": limit,
            },
            priority=priority,
        )
        if not isinstance(rows, list):
            raise ToobitError(f"unexpected kline payload for {symbol} {interval}")
        now = server_now or datetime.now(tz=UTC)
        candles: list[Candle] = []
        for row in rows:
            if not isinstance(row, list) or len(row) < 6:
                raise ToobitError(f"malformed kline row for {symbol} {interval}")
            open_time = utc_from_ms(row[0])
            close_time = open_time + timedelta(milliseconds=INTERVAL_MS[interval])
            candles.append(
                Candle(
                    symbol=symbol,
                    timeframe=interval,
                    open_time=open_time,
                    close_time=close_time,
                    open=Decimal(str(row[1])),
                    high=Decimal(str(row[2])),
                    low=Decimal(str(row[3])),
                    close=Decimal(str(row[4])),
                    volume=Decimal(str(row[5])),
                    quote_volume=decimal_or_none(row[7] if len(row) > 7 else None),
                    trade_count=int(row[8]) if len(row) > 8 and row[8] is not None else None,
                    taker_buy_base_volume=decimal_or_none(row[9] if len(row) > 9 else None),
                    taker_buy_quote_volume=decimal_or_none(row[10] if len(row) > 10 else None),
                    is_closed=now >= close_time,
                )
            )
        return candles
