import asyncio
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.logging import get_logger
from titan.db.models import ApiHealthLog, Contract, MarketTicker, OpenInterestHistory
from titan.exchange.toobit.client import ToobitPublicClient, decimal_or_none, utc_from_ms


def _map(rows: list[dict], key: str) -> dict[str, dict]:
    return {str(row[key]): row for row in rows if row.get(key) is not None}


def _exchange_time(value: Any) -> datetime | None:
    try:
        if value is None or float(value) <= 0:
            return None
        return utc_from_ms(value)
    except (ValueError, TypeError, OverflowError):
        return None


async def capture_market_snapshot(
    session: AsyncSession,
    client: ToobitPublicClient,
    *,
    observed_at: datetime | None = None,
    include_open_interest: bool = True,
    stale_after_seconds: int = 120,
) -> dict[str, Any]:
    log = get_logger("market-snapshot")
    observed_at = observed_at or await client.server_time()
    contracts = (
        await session.scalars(
            select(Contract).where(
                Contract.is_active.is_(True),
                Contract.is_crypto.is_(True),
                Contract.contract_type == "PERPETUAL",
            )
        )
    ).all()
    if not contracts:
        return {"observed_at": observed_at, "snapshots": 0, "errors": ["No eligible contracts in database"]}

    endpoints = {
        "ticker": client.tickers(),
        "book": client.book_tickers(),
        "mark": client.mark_prices(),
        "funding": client.funding_rates(),
        "index": client.index_prices(),
    }
    names = list(endpoints)
    results = await asyncio.gather(*endpoints.values(), return_exceptions=True)
    payloads: dict[str, Any] = {}
    errors: list[dict[str, str]] = []
    for name, result in zip(names, results, strict=True):
        healthy = not isinstance(result, Exception)
        session.add(
            ApiHealthLog(
                service=f"toobit-{name}",
                healthy=healthy,
                latency_ms=client.metrics.get("last_latency_ms"),
                error=None if healthy else str(result),
            )
        )
        if healthy:
            payloads[name] = result
        else:
            payloads[name] = [] if name != "index" else {}
            errors.append({"endpoint": name, "error": str(result)})
            log.warning("market_endpoint_unavailable", endpoint=name, error=str(result))

    ticker_map = _map(payloads["ticker"], "s")
    book_map = _map(payloads["book"], "s")
    mark_map = _map(payloads["mark"], "symbolId")
    funding_map = _map(payloads["funding"], "symbol")
    index_values = payloads["index"].get("index", {}) if isinstance(payloads["index"], dict) else {}

    oi_map: dict[str, Decimal] = {}
    oi_errors = 0
    if include_open_interest:
        oi_results = await asyncio.gather(
            *(client.open_interest(contract.symbol) for contract in contracts), return_exceptions=True
        )
        for contract, result in zip(contracts, oi_results, strict=True):
            if isinstance(result, BaseException):
                oi_errors += 1
                continue
            row = next((item for item in result if item.get("symbol") == contract.symbol), None)
            value = decimal_or_none(row.get("size")) if row else None
            if value is not None:
                oi_map[contract.symbol] = value

    snapshots = 0
    stale_count = 0
    for contract in contracts:
        ticker = ticker_map.get(contract.symbol, {})
        book = book_map.get(contract.symbol, {})
        mark = mark_map.get(contract.symbol, {})
        funding = funding_map.get(contract.symbol, {})
        flags: list[str] = []
        if not ticker:
            flags.append("MISSING_TICKER")
        if not book:
            flags.append("MISSING_ORDER_BOOK")
        if not mark:
            flags.append("MISSING_MARK_PRICE")
        if not funding:
            flags.append("MISSING_FUNDING")
        if contract.symbol not in oi_map:
            flags.append("MISSING_OPEN_INTEREST")

        bid = decimal_or_none(book.get("b"))
        ask = decimal_or_none(book.get("a"))
        last = decimal_or_none(ticker.get("c"))
        open_24h = decimal_or_none(ticker.get("o"))
        price_change = decimal_or_none(ticker.get("pc"))
        price_change_percent = None
        if price_change is not None and open_24h is not None and open_24h > 0:
            price_change_percent = price_change / open_24h * Decimal(100)
        else:
            raw_percent = decimal_or_none(ticker.get("pcp"))
            if raw_percent is not None:
                # Toobit currently emits pcp as a fraction (for example -0.0058 for -0.58%).
                # Retain compatibility with deployments that already send percentage units.
                price_change_percent = raw_percent * 100 if abs(raw_percent) <= 1 else raw_percent
        if last is not None and last <= 0:
            flags.append("INVALID_LAST_PRICE")
        spread_bps = None
        if bid is not None and ask is not None:
            if bid <= 0 or ask <= 0 or bid > ask:
                flags.append("INVALID_OR_CROSSED_BOOK")
            elif bid < ask:
                spread_bps = (ask - bid) / ((ask + bid) / Decimal(2)) * Decimal(10_000)
            else:
                spread_bps = Decimal(0)

        source_times = [
            value
            for value in (
                _exchange_time(ticker.get("t")),
                _exchange_time(book.get("t")),
                _exchange_time(mark.get("time")),
            )
            if value is not None
        ]
        oldest_source = min(source_times) if source_times else None
        is_stale = (
            oldest_source is None or (observed_at - oldest_source).total_seconds() > stale_after_seconds
        )
        if is_stale:
            flags.append("STALE_MARKET_DATA")
            stale_count += 1
        for source_name, source_time in (
            ("TICKER", _exchange_time(ticker.get("t"))),
            ("ORDER_BOOK", _exchange_time(book.get("t"))),
            ("MARK_PRICE", _exchange_time(mark.get("time"))),
        ):
            if source_time is None or (observed_at - source_time).total_seconds() > stale_after_seconds:
                flags.append(f"STALE_{source_name}")

        index_key = str(contract.metadata_json.get("indexToken") or contract.metadata_json.get("index") or "")
        index_price = decimal_or_none(index_values.get(index_key)) if index_key else None
        oi = oi_map.get(contract.symbol)
        if oi is not None:
            flags.append("OI_BASE_QUANTITY_CONVERTED_TO_NOTIONAL_FOR_SCORING")
        session.add(
            MarketTicker(
                contract_id=contract.id,
                observed_at=observed_at,
                exchange_time=oldest_source,
                last_price=last,
                mark_price=decimal_or_none(mark.get("price")),
                index_price=index_price,
                open_24h=open_24h,
                high_24h=decimal_or_none(ticker.get("h")),
                low_24h=decimal_or_none(ticker.get("l")),
                volume_24h=decimal_or_none(ticker.get("v")),
                quote_volume_24h=decimal_or_none(ticker.get("qv")),
                price_change_percent=price_change_percent,
                bid_price=bid,
                ask_price=ask,
                bid_quantity=decimal_or_none(book.get("bq")),
                ask_quantity=decimal_or_none(book.get("aq")),
                spread_bps=spread_bps,
                funding_rate=decimal_or_none(funding.get("rate")),
                open_interest=oi,
                quality_flags=sorted(set(flags)),
                is_stale=is_stale,
            )
        )
        if oi is not None:
            session.add(
                OpenInterestHistory(
                    contract_id=contract.id,
                    observed_at=observed_at,
                    open_interest=oi,
                )
            )
        snapshots += 1

    await session.flush()
    return {
        "observed_at": observed_at,
        "snapshots": snapshots,
        "stale": stale_count,
        "open_interest_errors": oi_errors,
        "errors": errors,
    }
