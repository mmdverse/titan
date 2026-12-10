"""Per-minute trade-flow aggregation from live ticks (hunter_tick_stats rows).

Historical tick data does not exist (Toobit cannot re-fetch it), so this aggregator
is the forward-only source of order-flow features: taker buy/sell pressure, trade
speed, VWAP, and 1m OHLC — all derived from the ``trade`` stream with the same
provisional → final lifecycle as ``LiveCandleBook``.

Pure state — no I/O; finalized rows are returned to the caller (the Hunter data
service queues them for the flush job).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from titan.hunter.data.events import TradeTick

BUCKET_MS = 60_000
DEFAULT_GRACE = timedelta(seconds=2)


def _dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


class _Bucket:
    __slots__ = (
        "open_ms", "symbol", "open", "high", "low", "close",
        "base_volume", "quote_volume", "taker_buy_quote",
        "trade_count", "buy_trades", "sell_trades",
    )

    def __init__(self, open_ms: int, tick: TradeTick) -> None:
        self.open_ms = open_ms
        self.symbol = tick.symbol
        self.open = tick.price
        self.high = tick.price
        self.low = tick.price
        self.close = tick.price
        self.base_volume = tick.qty
        self.quote_volume = tick.price * tick.qty
        self.taker_buy_quote = (tick.price * tick.qty) if tick.taker_buy else Decimal("0")
        self.trade_count = 1
        self.buy_trades = 1 if tick.taker_buy else 0
        self.sell_trades = 0 if tick.taker_buy else 1

    def update(self, tick: TradeTick) -> None:
        if tick.price > self.high:
            self.high = tick.price
        if tick.price < self.low:
            self.low = tick.price
        self.close = tick.price
        self.base_volume += tick.qty
        quote = tick.price * tick.qty
        self.quote_volume += quote
        if tick.taker_buy:
            self.taker_buy_quote += quote
            self.buy_trades += 1
        else:
            self.sell_trades += 1
        self.trade_count += 1

    def to_row(self) -> dict[str, object]:
        vwap = (self.quote_volume / self.base_volume) if self.base_volume > 0 else None
        return {
            "symbol": self.symbol,
            "bucket_time": _dt(self.open_ms),
            "trade_count": self.trade_count,
            "buy_trades": self.buy_trades,
            "sell_trades": self.sell_trades,
            "base_volume": self.base_volume,
            "quote_volume": self.quote_volume,
            "taker_buy_quote_volume": self.taker_buy_quote,
            "vwap": vwap,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
        }


class TickStatsAggregator:
    """Bounded live state: one forming 1m bucket per symbol (only for traded minutes)."""

    def __init__(self) -> None:
        self._buckets: dict[str, _Bucket] = {}
        self._finalized: dict[str, int] = {}  # symbol → last finalized bucket open_ms
        self.stats = {"ticks": 0, "buckets_finalized": 0, "late_ticks": 0}

    def on_trade(self, tick: TradeTick) -> list[dict[str, object]]:
        """Apply one tick; return rows finalized by bucket rollover."""
        self.stats["ticks"] += 1
        open_ms = (int(tick.ts.timestamp() * 1000) // BUCKET_MS) * BUCKET_MS
        bucket = self._buckets.get(tick.symbol)
        if bucket is None:
            if open_ms <= self._finalized.get(tick.symbol, -1):
                self.stats["late_ticks"] += 1  # arrived after its bucket finalized
                return []
            self._buckets[tick.symbol] = _Bucket(open_ms, tick)
            return []
        if open_ms == bucket.open_ms:
            bucket.update(tick)
            return []
        if open_ms > bucket.open_ms:
            row = bucket.to_row()
            self._finalized[tick.symbol] = bucket.open_ms
            self._buckets[tick.symbol] = _Bucket(open_ms, tick)
            self.stats["buckets_finalized"] += 1
            return [row]
        self.stats["late_ticks"] += 1
        return []

    def finalize_due(self, now: datetime, *, grace: timedelta = DEFAULT_GRACE) -> list[dict[str, object]]:
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        cutoff_ms = int((now - grace).timestamp() * 1000)
        rows: list[dict[str, object]] = []
        for symbol in list(self._buckets):
            bucket = self._buckets[symbol]
            if bucket.open_ms + BUCKET_MS <= cutoff_ms:
                rows.append(bucket.to_row())
                self.stats["buckets_finalized"] += 1
                self._finalized[symbol] = bucket.open_ms
                del self._buckets[symbol]
        return rows

    def snapshot_stats(self) -> dict[str, object]:
        return {**self.stats, "forming_buckets": len(self._buckets)}
