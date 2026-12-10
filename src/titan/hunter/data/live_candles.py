"""Forming-candle state built from trade ticks — no waiting for candle close.

Buckets ticks into per-(symbol, timeframe) forming candles with an explicit
``provisional`` → ``final`` lifecycle. Timeframes aggregate directly from ticks,
so even intervals the WS kline stream does not offer (e.g. ``3m``) exist live.

Finalization rules (deliberate, documented):
- A bucket is finalized when ``close_time + grace`` <= now (grace absorbs network
  jitter so the last trades of a bar are not lost), or immediately when a trade
  belonging to a newer bucket arrives (rollover) — snappy bar-close detection.
- Ticks for already-finalized buckets are counted as ``late_ticks`` and ignored:
  settled bars are never mutated (no lookahead contamination).
- Trade ids are globally increasing on Toobit; per-symbol monotonic dedupe drops
  the ~60-trade replay backlog re-sent on every reconnect.

This class is pure state — it returns finalized candles and never does I/O.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from titan.hunter.data.events import CandleUpdate, TradeTick

# Mission timeframe matrix (section 3). Independent; no exclusive priority.
TIMEFRAME_MS: dict[str, int] = {
    "1m": 60_000,
    "3m": 3 * 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "30m": 30 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "12h": 12 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
}

DEFAULT_GRACE = timedelta(seconds=2)


def _dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


class _Forming:
    __slots__ = (
        "symbol",
        "timeframe",
        "open_ms",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
        "taker_buy_quote",
        "trade_count",
        "updated_at",
    )

    def __init__(self, symbol: str, timeframe: str, open_ms: int, tick: TradeTick) -> None:
        self.symbol = symbol
        self.timeframe = timeframe
        self.open_ms = open_ms
        self.open = tick.price
        self.high = tick.price
        self.low = tick.price
        self.close = tick.price
        self.volume = tick.qty
        self.quote_volume = tick.price * tick.qty
        self.taker_buy_quote = (tick.price * tick.qty) if tick.taker_buy else Decimal("0")
        self.trade_count = 1
        self.updated_at = tick.received_at

    def update(self, tick: TradeTick) -> None:
        if tick.price > self.high:
            self.high = tick.price
        if tick.price < self.low:
            self.low = tick.price
        self.close = tick.price
        self.volume += tick.qty
        quote = tick.price * tick.qty
        self.quote_volume += quote
        if tick.taker_buy:
            self.taker_buy_quote += quote
        self.trade_count += 1
        self.updated_at = tick.received_at

    def to_candle(self, kind: str) -> CandleUpdate:
        tf_ms = TIMEFRAME_MS[self.timeframe]
        return CandleUpdate(
            symbol=self.symbol,
            timeframe=self.timeframe,
            open_time=_dt(self.open_ms),
            close_time=_dt(self.open_ms + tf_ms),
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume=self.volume,
            quote_volume=self.quote_volume,
            taker_buy_quote_volume=self.taker_buy_quote,
            trade_count=self.trade_count,
            kind=kind,  # type: ignore[arg-type]
            updated_at=self.updated_at,
        )


class LiveCandleBook:
    """Bounded live candle state: one forming bucket per (symbol, timeframe)."""

    def __init__(self, timeframes: tuple[str, ...] | list[str]) -> None:
        unknown = [tf for tf in timeframes if tf not in TIMEFRAME_MS]
        if unknown:
            raise ValueError(f"unsupported timeframes: {unknown}")
        if not timeframes:
            raise ValueError("at least one timeframe is required")
        self.timeframes = tuple(timeframes)
        self._forming: dict[tuple[str, str], _Forming] = {}
        self._last_trade_id: dict[str, int] = {}
        self.stats = {
            "ticks_applied": 0,
            "deduped_dropped": 0,
            "late_ticks": 0,
            "rollover_finalized": 0,
            "clock_finalized": 0,
        }

    def on_trade(self, tick: TradeTick) -> list[CandleUpdate]:
        """Apply one trade tick; return any candles finalized by bucket rollover."""
        try:
            trade_id = int(tick.trade_id)
        except (TypeError, ValueError):
            trade_id = None
        if trade_id is not None:
            last = self._last_trade_id.get(tick.symbol)
            if last is not None and trade_id <= last:
                self.stats["deduped_dropped"] += 1
                return []
            self._last_trade_id[tick.symbol] = trade_id

        ts_ms = int(tick.ts.timestamp() * 1000)
        finalized: list[CandleUpdate] = []
        self.stats["ticks_applied"] += 1
        for tf in self.timeframes:
            tf_ms = TIMEFRAME_MS[tf]
            open_ms = (ts_ms // tf_ms) * tf_ms
            key = (tick.symbol, tf)
            forming = self._forming.get(key)
            if forming is None:
                self._forming[key] = _Forming(tick.symbol, tf, open_ms, tick)
            elif open_ms == forming.open_ms:
                forming.update(tick)
            elif open_ms > forming.open_ms:
                # Rollover: the old bucket can no longer grow in-order → finalize now.
                finalized.append(forming.to_candle("final"))
                self.stats["rollover_finalized"] += 1
                self._forming[key] = _Forming(tick.symbol, tf, open_ms, tick)
            else:
                self.stats["late_ticks"] += 1
        return finalized

    def finalize_due(self, now: datetime, *, grace: timedelta = DEFAULT_GRACE) -> list[CandleUpdate]:
        """Finalize every forming bucket whose bar has closed (plus grace)."""
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        cutoff_ms = int((now - grace).timestamp() * 1000)
        finalized: list[CandleUpdate] = []
        for key in list(self._forming):
            forming = self._forming[key]
            tf_ms = TIMEFRAME_MS[forming.timeframe]
            if forming.open_ms + tf_ms <= cutoff_ms:
                finalized.append(forming.to_candle("final"))
                self.stats["clock_finalized"] += 1
                del self._forming[key]
        return finalized

    def provisional(self, symbol: str, timeframe: str) -> CandleUpdate | None:
        forming = self._forming.get((symbol, timeframe))
        return forming.to_candle("provisional") if forming else None

    def snapshot_stats(self) -> dict[str, object]:
        return {
            **self.stats,
            "forming_buckets": len(self._forming),
            "tracked_symbols": len(self._last_trade_id),
        }
