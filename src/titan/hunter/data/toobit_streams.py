"""Toobit stream subscriptions and parsers for the Hunter live data plane.

Public topics used (official Toobit WS market-stream docs, verified 2026-12-10):

- ``trade``            — every executed trade; on connect the server replays the last
                         ~60 trades (``f: true`` marks that first batch), then streams
                         live. Trade id ``v`` is globally increasing (dedupe key).
- ``depth``            — partial order-book snapshots (top levels) with a version string.
- ``wholeBookTicker``  — best bid/ask updates for ALL symbols in ONE subscription
                         (cheap on a 1-vCPU host compared with 500+ per-symbol subs).

Parsers are pure and defensive: malformed rows are skipped, never raised.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from titan.hunter.data.events import BookTop, DepthLevel, DepthSnapshot, TradeTick
from titan.modules.market_data.websocket import Subscription


def trade_subscription(symbols: Sequence[str]) -> Subscription:
    return Subscription(topic="trade", symbols=tuple(symbols), params={"binary": False})


def depth_subscription(symbols: Sequence[str]) -> Subscription:
    return Subscription(topic="depth", symbols=tuple(symbols), params={"binary": False})


def whole_book_ticker_subscription() -> Subscription:
    return Subscription(topic="wholeBookTicker", symbols=(), params={"binary": False})


def _ms_to_dt(value: Any, fallback: datetime) -> datetime:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=fallback.tzinfo)
    except (TypeError, ValueError):
        return fallback


def _decimal(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def parse_trade_message(payload: dict[str, Any], *, received_at: datetime) -> list[TradeTick]:
    if payload.get("topic") != "trade":
        return []
    rows = payload.get("data") or []
    if isinstance(rows, dict):
        rows = [rows]
    is_replay = payload.get("f") is True
    default_symbol = str(payload.get("symbol") or "")
    ticks: list[TradeTick] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = default_symbol
        if not symbol:
            continue
        price = _decimal(row.get("p"))
        qty = _decimal(row.get("q"))
        if price is None or qty is None or row.get("v") is None or row.get("t") is None:
            continue
        try:
            ts = datetime.fromtimestamp(int(row["t"]) / 1000, tz=received_at.tzinfo)
        except (TypeError, ValueError):
            continue
        ticks.append(
            TradeTick(
                symbol=symbol,
                trade_id=str(row["v"]),
                ts=ts,
                price=price,
                qty=qty,
                taker_buy=row.get("m") is True,
                is_replay=is_replay,
                received_at=received_at,
            )
        )
    return ticks


def parse_depth_message(payload: dict[str, Any], *, received_at: datetime) -> list[DepthSnapshot]:
    if payload.get("topic") != "depth":
        return []
    rows = payload.get("data") or []
    if isinstance(rows, dict):
        rows = [rows]
    default_symbol = str(payload.get("symbol") or "")
    snapshots: list[DepthSnapshot] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("s") or default_symbol)
        if not symbol or row.get("t") is None:
            continue
        bids = _levels(row.get("b"))
        asks = _levels(row.get("a"))
        if not bids and not asks:
            continue
        snapshots.append(
            DepthSnapshot(
                symbol=symbol,
                ts=_ms_to_dt(row.get("t"), received_at),
                version=str(row.get("v") or ""),
                bids=bids,
                asks=asks,
                received_at=received_at,
            )
        )
    return snapshots


def _levels(rows: Any) -> tuple[DepthLevel, ...]:
    if not isinstance(rows, list):
        return ()
    levels: list[DepthLevel] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        price = _decimal(row[0])
        qty = _decimal(row[1])
        if price is None or qty is None:
            continue
        levels.append(DepthLevel(price=price, qty=qty))
    return tuple(levels)


def parse_book_ticker_message(payload: dict[str, Any], *, received_at: datetime) -> list[BookTop]:
    topic = payload.get("topic")
    if topic not in {"bookTicker", "wholeBookTicker"}:
        return []
    rows = payload.get("data") or []
    if isinstance(rows, dict):
        rows = [rows]
    default_symbol = str(payload.get("symbol") or "")
    tops: list[BookTop] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("s") or default_symbol)
        bid = _decimal(row.get("b"))
        bid_qty = _decimal(row.get("bq"))
        ask = _decimal(row.get("a"))
        ask_qty = _decimal(row.get("aq"))
        if not symbol or None in (bid, bid_qty, ask, ask_qty):
            continue
        ts = _ms_to_dt(row.get("t") or row.get("E"), received_at)
        tops.append(
            BookTop(
                symbol=symbol,
                ts=ts,
                bid=bid,  # type: ignore[arg-type]
                bid_qty=bid_qty,  # type: ignore[arg-type]
                ask=ask,  # type: ignore[arg-type]
                ask_qty=ask_qty,  # type: ignore[arg-type]
                received_at=received_at,
            )
        )
    return tops


def route_stream_message(
    payload: dict[str, Any], *, received_at: datetime
) -> list[TradeTick | DepthSnapshot | BookTop]:
    """Parse any Hunter stream payload into typed events (unknown topics → empty)."""
    topic = payload.get("topic")
    if topic == "trade":
        return list(parse_trade_message(payload, received_at=received_at))
    if topic == "depth":
        return list(parse_depth_message(payload, received_at=received_at))
    if topic in {"bookTicker", "wholeBookTicker"}:
        return list(parse_book_ticker_message(payload, received_at=received_at))
    return []
