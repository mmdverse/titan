"""Toobit public WebSocket market streams.

Only documented public topics are supported. Streamed klines are provisional: they are useful
for monitoring and for detecting a new bar, while final signal/backtest inputs must come from
closed REST candles. This avoids treating a disconnect or a missed last update as a close.
"""

import asyncio
import json
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection

from titan.core.config import Settings
from titan.core.logging import get_logger
from titan.exchange.toobit.client import INTERVAL_MS, ToobitPublicClient, utc_from_ms
from titan.exchange.toobit.schemas import Candle

WEBSOCKET_KLINE_INTERVALS = frozenset(
    {"1m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d", "1w", "1M"}
)


@dataclass(frozen=True, slots=True)
class Subscription:
    topic: str
    symbols: tuple[str, ...]
    params: dict[str, Any] | None = None

    def messages(self, chunk_size: int = 50) -> list[dict[str, Any]]:
        if not self.symbols:
            # Whole-market topics (e.g. wholeBookTicker) carry no symbol field.
            return [{"topic": self.topic, "event": "sub", "params": self.params or {"binary": False}}]
        messages: list[dict[str, Any]] = []
        for index in range(0, len(self.symbols), chunk_size):
            messages.append(
                {
                    "symbol": ",".join(self.symbols[index : index + chunk_size]),
                    "topic": self.topic,
                    "event": "sub",
                    "params": self.params or {"binary": False},
                }
            )
        return messages


def kline_subscription(symbols: Sequence[str], interval: str) -> Subscription:
    if interval not in WEBSOCKET_KLINE_INTERVALS:
        raise ValueError(f"Toobit WebSocket does not document kline interval {interval}")
    return Subscription(topic=f"kline_{interval}", symbols=tuple(symbols), params={"binary": False})


def realtime_subscription(symbols: Sequence[str]) -> Subscription:
    return Subscription(topic="realtimes", symbols=tuple(symbols), params={"binary": False})


def parse_kline_message(payload: dict[str, Any], *, received_at: datetime | None = None) -> list[Candle]:
    if payload.get("topic") != "kline":
        return []
    params = payload.get("params") or {}
    timeframe = str(payload.get("klineType") or params.get("klineType") or "")
    if timeframe not in INTERVAL_MS:
        return []
    received_at = received_at or datetime.now(tz=UTC)
    send_time = payload.get("sendTime")
    exchange_time = utc_from_ms(send_time) if send_time else received_at
    rows = payload.get("data") or []
    if isinstance(rows, dict):
        rows = [rows]
    candles: list[Candle] = []
    for row in rows:
        symbol = str(row.get("s") or payload.get("symbol") or "")
        if not symbol:
            continue
        open_time = utc_from_ms(row["t"])
        close_time = open_time + timedelta(milliseconds=INTERVAL_MS[timeframe])
        candles.append(
            Candle(
                symbol=symbol,
                timeframe=timeframe,
                open_time=open_time,
                close_time=close_time,
                open=Decimal(str(row["o"])),
                high=Decimal(str(row["h"])),
                low=Decimal(str(row["l"])),
                close=Decimal(str(row["c"])),
                volume=Decimal(str(row["v"])),
                quote_volume=None,
                trade_count=None,
                taker_buy_base_volume=None,
                taker_buy_quote_volume=None,
                is_closed=exchange_time >= close_time,
            )
        )
    return candles


MessageHandler = Callable[[dict[str, Any]], Awaitable[None]]


class ToobitPublicWebSocket:
    """Reconnecting public stream client with explicit heartbeat and bounded backoff."""

    def __init__(
        self,
        settings: Settings,
        subscriptions: Sequence[Subscription],
        handler: MessageHandler,
        *,
        heartbeat_seconds: float = 30.0,
        max_backoff_seconds: float = 60.0,
    ):
        if not subscriptions:
            raise ValueError("at least one WebSocket subscription is required")
        self.settings = settings
        self.url = settings.toobit_ws_url
        self.subscriptions = list(subscriptions)
        self.handler = handler
        self.heartbeat_seconds = heartbeat_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.log = get_logger("toobit-websocket")
        self._stop = asyncio.Event()
        self._connection: ClientConnection | None = None
        self.metrics: dict[str, int | float | None] = {
            "connections": 0,
            "reconnects": 0,
            "messages": 0,
            "errors": 0,
            "last_message_at": None,
        }

    async def stop(self) -> None:
        self._stop.set()
        if self._connection is not None:
            await self._connection.close()

    async def _heartbeat(self, connection: ClientConnection) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(self.heartbeat_seconds)
            if self._stop.is_set():
                return
            timestamp = int(datetime.now(tz=UTC).timestamp() * 1000)
            await connection.send(json.dumps({"ping": timestamp}))

    async def run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            heartbeat_task: asyncio.Task[None] | None = None
            try:
                async with websockets.connect(
                    self.url,
                    open_timeout=self.settings.toobit_timeout_seconds,
                    ping_interval=None,
                    max_size=8 * 1024 * 1024,
                ) as connection:
                    self._connection = connection
                    self.metrics["connections"] = int(self.metrics["connections"] or 0) + 1
                    if attempt:
                        self.metrics["reconnects"] = int(self.metrics["reconnects"] or 0) + 1
                    for subscription in self.subscriptions:
                        for message in subscription.messages():
                            await connection.send(json.dumps(message))
                    heartbeat_task = asyncio.create_task(self._heartbeat(connection))
                    self.log.info("websocket_connected", url=self.url, topics=len(self.subscriptions))
                    attempt = 0
                    async for raw in connection:
                        self.metrics["messages"] = int(self.metrics["messages"] or 0) + 1
                        self.metrics["last_message_at"] = datetime.now(tz=UTC).timestamp()
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8")
                        payload = json.loads(raw)
                        if "pong" in payload:
                            continue
                        await self.handler(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.metrics["errors"] = int(self.metrics["errors"] or 0) + 1
                self.log.warning("websocket_disconnected", error=str(exc))
            finally:
                self._connection = None
                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except asyncio.CancelledError:
                        pass
            if self._stop.is_set():
                break
            delay = min(self.max_backoff_seconds, 0.5 * (2**attempt))
            delay += random.uniform(0, min(1.0, delay / 2))
            attempt += 1
            await asyncio.sleep(delay)


async def reconcile_rest_after_reconnect(
    session: Any,
    rest_client: ToobitPublicClient,
    symbols: Sequence[str],
    timeframe: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Repair persisted candles from authoritative REST data after a disconnect.

    The function is intentionally bounded by the caller's symbol list and the normal collector
    rate limiter. It returns the same validation evidence as a regular incremental sync.
    """
    from sqlalchemy import select

    from titan.db.models import Contract
    from titan.modules.market_data.collector import sync_candles

    observed_at = now or await rest_client.server_time()
    reports: dict[str, Any] = {}
    for symbol in symbols:
        contract = await session.scalar(select(Contract).where(Contract.symbol == symbol))
        if contract is None or not contract.is_active:
            reports[symbol] = {"status": "SKIPPED", "reason": "contract not active or not discovered"}
            continue
        result = await sync_candles(
            session,
            rest_client,
            contract,
            timeframe,
            target_bars=500,
            now=observed_at,
            repair_gaps=True,
            max_gap_repairs=3,
        )
        validation = result["validation"]
        reports[symbol] = {
            "status": validation.status,
            "score": validation.score,
            "inserted": result["inserted"],
            "updated": result["updated"],
            "gap_repairs": result["gap_repairs"],
        }
    return reports


__all__ = [
    "Subscription",
    "ToobitPublicWebSocket",
    "WEBSOCKET_KLINE_INTERVALS",
    "kline_subscription",
    "parse_kline_message",
    "realtime_subscription",
    "reconcile_rest_after_reconnect",
]
