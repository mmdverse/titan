"""Hunter live data-plane service: WS ingestion → bounded state → flushable rows.

Wires the P0-1 primitives into one long-running component the worker hosts behind
``TITAN_HUNTER_DATA_ENABLED`` (default false — production behavior is unchanged
until explicitly enabled):

- Toobit WS ``trade`` + ``wholeBookTicker`` streams (parsed defensively).
- ``LiveCandleBook`` — forming candles for the full mission TF matrix (live features).
- ``TickStatsAggregator`` — 1m trade-flow rows for ``hunter_tick_stats`` (forward
  research data that can never be recovered historically).
- ``EntryQualityRecorder`` — idle until signals exist (P2+).
- ``EventBus`` fan-out for the P1 prediction layer.

All queues are bounded; under overload the freshest data wins and drops are counted.
DB writes happen only in the scheduled ``hunter-data-flush`` job via :meth:`flush`.
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from titan.core.config import Settings
from titan.core.logging import get_logger
from titan.db.models import Contract, HunterTickStat
from titan.db.session import Database
from titan.hunter.data.bus import EventBus
from titan.hunter.data.events import BookTop, DepthSnapshot, TradeTick
from titan.hunter.data.live_candles import TIMEFRAME_MS, LiveCandleBook
from titan.hunter.data.tick_stats import TickStatsAggregator
from titan.hunter.data.toobit_streams import (
    route_stream_message,
    trade_subscription,
    whole_book_ticker_subscription,
)
from titan.hunter.quality.metrics import EntryQualityRecorder
from titan.modules.market_data.websocket import ToobitPublicWebSocket

MAX_PENDING_ROWS = 4_000
FLUSH_BATCH = 500


class HunterDataService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.log = get_logger("hunter-data")
        self.book = LiveCandleBook(tuple(TIMEFRAME_MS))
        self.flow = TickStatsAggregator()
        self.quality = EntryQualityRecorder()
        self.bus = EventBus()
        self._pending: deque[dict[str, Any]] = deque(maxlen=MAX_PENDING_ROWS)
        self._symbol_ids: dict[str, int] = {}
        self._last_trade_ids: dict[str, int] = {}
        self._ws: ToobitPublicWebSocket | None = None
        self.counters = {
            "events": 0,
            "deduped": 0,
            "unmapped": 0,
            "pending_dropped": 0,
        }

    # ------------------------------------------------------------------ setup

    async def load_symbols(self, database: Database) -> list[str]:
        from sqlalchemy import select

        async with database.session() as session:
            contracts = (
                await session.scalars(
                    select(Contract)
                    .where(
                        Contract.is_active.is_(True),
                        Contract.is_crypto.is_(True),
                        Contract.contract_type == "PERPETUAL",
                    )
                    .order_by(Contract.id)
                )
            ).all()
        limit = self.settings.hunter_data_symbol_limit
        if limit > 0:
            contracts = contracts[:limit]
        self._symbol_ids = {c.symbol: int(c.id) for c in contracts}
        return [c.symbol for c in contracts]

    # ------------------------------------------------------------- ingestion

    async def run(self, database: Database) -> None:
        """Long-running: connect streams and consume until cancelled."""
        symbols = await self.load_symbols(database)
        if not symbols:
            raise RuntimeError("no eligible symbols for the hunter data plane")
        subscriptions = [trade_subscription(symbols), whole_book_ticker_subscription()]
        self._ws = ToobitPublicWebSocket(self.settings, subscriptions, self._handle)
        self.log.info(
            "hunter_data_plane_started",
            symbols=len(symbols),
            timeframes=len(TIMEFRAME_MS),
        )
        await self._ws.run()

    async def _handle(self, payload: dict[str, Any]) -> None:
        received = datetime.now(tz=UTC)
        for event in route_stream_message(payload, received_at=received):
            self.counters["events"] += 1
            if isinstance(event, TradeTick):
                self._on_trade(event)
            elif isinstance(event, BookTop):
                self.bus.publish("book", event)
            elif isinstance(event, DepthSnapshot):
                self.bus.publish("depth", event)

    def _on_trade(self, tick: TradeTick) -> None:
        try:
            trade_id = int(tick.trade_id)
        except (TypeError, ValueError):
            trade_id = None
        if trade_id is not None:
            last = self._last_trade_ids.get(tick.symbol)
            if last is not None and trade_id <= last:
                self.counters["deduped"] += 1
                return
            self._last_trade_ids[tick.symbol] = trade_id
        self.quality.on_price(tick.symbol, tick.ts, tick.price)
        self.bus.publish("trade", tick)
        for candle in self.book.on_trade(tick):
            self.bus.publish(f"candle.final.{candle.timeframe}", candle)
        self._queue_rows(self.flow.on_trade(tick))

    def _queue_rows(self, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            symbol = str(row.get("symbol") or "")
            contract_id = self._symbol_ids.get(symbol)
            if contract_id is None:
                self.counters["unmapped"] += 1
                continue
            record = {k: v for k, v in row.items() if k != "symbol"}
            record["contract_id"] = contract_id
            record["source"] = "hunter-ws"
            if len(self._pending) == self._pending.maxlen:
                self.counters["pending_dropped"] += 1
            self._pending.append(record)

    # ------------------------------------------------------------------ flush

    async def flush(self, database: Database) -> dict[str, Any]:
        """Finalize due buckets and persist drained flow rows (called by the job)."""
        now = datetime.now(tz=UTC)
        self._queue_rows(self.flow.finalize_due(now))
        for candle in self.book.finalize_due(now):
            self.bus.publish(f"candle.final.{candle.timeframe}", candle)
        drained: list[dict[str, Any]] = []
        while self._pending and len(drained) < 5 * FLUSH_BATCH:
            drained.append(self._pending.popleft())
        inserted = await persist_tick_stats(database, drained)
        return {
            "status": "OK",
            "queued": len(drained),
            "inserted": inserted,
            "pending": len(self._pending),
            "flow": self.flow.snapshot_stats(),
            "book": self.book.snapshot_stats(),
            "counters": dict(self.counters),
            "quality_active": self.quality.active_count,
            "ws": self._ws.metrics if self._ws else None,
        }


async def persist_tick_stats(database: Database, rows: list[dict[str, Any]]) -> int:
    """Idempotent upsert of flow rows (ON CONFLICT DO NOTHING, dialect-aware)."""
    if not rows:
        return 0
    inserted = 0
    backend = database.engine.url.get_backend_name()
    async with database.session() as session:
        for start in range(0, len(rows), FLUSH_BATCH):
            batch = rows[start : start + FLUSH_BATCH]
            if backend == "postgresql":
                stmt = pg_insert(HunterTickStat).values(batch)
                stmt = stmt.on_conflict_do_nothing(index_elements=["contract_id", "bucket_time"])
            else:
                stmt = sqlite_insert(HunterTickStat).values(batch)
                stmt = stmt.on_conflict_do_nothing(index_elements=["contract_id", "bucket_time"])
            result = await session.execute(stmt)
            inserted += getattr(result, "rowcount", 0) or 0
        await session.commit()
    return inserted


# Process-wide singleton so the scheduled flush job can reach the running service.
_service: HunterDataService | None = None


def set_hunter_service(service: HunterDataService | None) -> None:
    global _service
    _service = service


def get_hunter_service() -> HunterDataService | None:
    return _service
