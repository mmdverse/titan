import asyncio
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from titan.core.config import Settings
from titan.core.logging import get_logger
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


class AsyncTokenBucket:
    """Async request-weight limiter; capacity is kept below Toobit's documented ceiling."""

    def __init__(self, capacity: int, refill_per_minute: int):
        self.capacity = float(capacity)
        self.tokens = float(capacity)
        self.refill_per_second = refill_per_minute / 60.0
        self.updated_at = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, weight: int) -> None:
        if weight > self.capacity:
            raise ValueError("request weight exceeds limiter capacity")
        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self.updated_at)
                self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_second)
                self.updated_at = now
                if self.tokens >= weight:
                    self.tokens -= weight
                    return
                delay = (weight - self.tokens) / self.refill_per_second
            await asyncio.sleep(max(delay, 0.001))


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
        self.bucket = AsyncTokenBucket(
            settings.toobit_requests_per_minute,
            settings.toobit_requests_per_minute,
        )
        self.semaphore = asyncio.Semaphore(settings.toobit_max_concurrency)
        self.log = get_logger("toobit")
        self.metrics: dict[str, int | float | None] = {
            "requests": 0,
            "retries": 0,
            "errors": 0,
            "last_latency_ms": None,
            "rate_limit_remaining": None,
        }

    async def close(self) -> None:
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
    ) -> Any:
        clean_params = {key: value for key, value in (params or {}).items() if value is not None}
        await self.bucket.acquire(weight)
        async with self.semaphore:
            for attempt in range(self.settings.toobit_max_retries + 1):
                started = time.perf_counter()
                try:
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

    async def open_interest(self, symbol: str) -> list[dict[str, Any]]:
        payload = await self.request("/quote/v1/openInterest", params={"symbol": symbol})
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
