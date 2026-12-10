"""Typed market events for the Hunter data plane.

Every event carries an explicit ``kind`` so downstream computation can never confuse
in-flight data with settled data (mission section 6 — lookahead protection):

- ``tick``:        instantaneous observation (trade, book top, depth snapshot).
- ``provisional``: a forming candle — mutable, must never be treated as settled.
- ``final``:       a closed, immutable candle.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

DataKind = Literal["tick", "provisional", "final"]


@dataclass(frozen=True, slots=True)
class TradeTick:
    """A single executed trade from the Toobit ``trade`` stream."""

    symbol: str
    trade_id: str
    ts: datetime  # exchange timestamp of the trade
    price: Decimal
    qty: Decimal
    taker_buy: bool  # True = taker was the buyer (aggressive buy)
    is_replay: bool  # True for the initial ~60-trade backlog pushed on connect
    received_at: datetime
    kind: Literal["tick"] = "tick"


@dataclass(frozen=True, slots=True)
class BookTop:
    """Best bid/ask update (``bookTicker`` / ``wholeBookTicker`` streams)."""

    symbol: str
    ts: datetime
    bid: Decimal
    bid_qty: Decimal
    ask: Decimal
    ask_qty: Decimal
    received_at: datetime
    kind: Literal["tick"] = "tick"


@dataclass(frozen=True, slots=True)
class DepthLevel:
    price: Decimal
    qty: Decimal


@dataclass(frozen=True, slots=True)
class DepthSnapshot:
    """Partial order-book snapshot (``depth`` stream: top-of-book levels)."""

    symbol: str
    ts: datetime
    version: str
    bids: tuple[DepthLevel, ...]
    asks: tuple[DepthLevel, ...]
    received_at: datetime
    kind: Literal["tick"] = "tick"


@dataclass(frozen=True, slots=True)
class CandleUpdate:
    """A candle update built from live ticks, or a finalized closed candle."""

    symbol: str
    timeframe: str
    open_time: datetime
    close_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal | None
    taker_buy_quote_volume: Decimal | None
    trade_count: int | None
    kind: Literal["provisional", "final"]
    updated_at: datetime
