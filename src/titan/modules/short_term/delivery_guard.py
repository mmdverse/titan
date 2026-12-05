"""Fail-closed pre-delivery validation using bounded public market data."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import Contract, MarketCandle, MarketTicker, ShortTermSignal
from titan.exchange.toobit.rate_limit import PRIORITY_CRITICAL


def aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _check_range(
    bar: Any,
    signal: ShortTermSignal | None = None,
    *,
    direction: str | None = None,
    stop_loss: float | None = None,
    tp1: float | None = None,
) -> str:
    if signal is not None:
        direction = str(signal.direction)
        stop_loss = float(signal.stop_loss)
        tp1 = float(signal.tp1)
    assert direction is not None and stop_loss is not None and tp1 is not None
    return _check_levels(bar, direction=direction, stop_loss=stop_loss, tp1=tp1)


def _check_levels(bar: Any, *, direction: str, stop_loss: float, tp1: float) -> str:
    low, high = float(bar.low), float(bar.high)
    if not (0 < low <= high and low <= float(bar.open) <= high and low <= float(bar.close) <= high):
        return "DEFER"
    if getattr(bar, "quality_flags", None):
        return "DEFER"
    stopped = low <= stop_loss if direction == "LONG" else high >= stop_loss
    targeted = high >= tp1 if direction == "LONG" else low <= tp1
    # A prior entry-zone touch is not a fill and does not itself invalidate
    # a future opportunity; only an invalidation level ends the setup.
    return "INVALID" if stopped or targeted else "VALID"


async def check_candidate_for_delivery(
    session: AsyncSession, signal: ShortTermSignal, *, now: datetime | None = None
) -> str:
    """Return VALID, INVALID, or DEFER without treating price touches as fills.

    With the worker's shared exchange client, fetch at most the latest 60 closed
    minutes plus the currently forming minute. Older history must already be
    continuous in PostgreSQL. No fetched candle is written, avoiding a race with
    the ingestion worker. An exchange error, missing candle, or minute rollover
    during the request defers delivery. OHLC still cannot prove tick ordering.

    The no-client path is useful for offline tests; production selection/retry
    injects the shared client through session.info.
    """
    supplied_now = now is not None
    now = aware(now or datetime.now(UTC))
    start = aware(signal.data_timestamp)
    expires = aware(signal.expires_at)
    if signal.status != "NEW" or now >= expires or start > now:
        return "INVALID"
    if start.second or start.microsecond:
        return "DEFER"
    # Snapshot scalar fields before any rollback/expire so post-HTTP checks never
    # trigger ORM lazy refreshes outside a greenlet context.
    sig_direction = str(signal.direction)
    sig_stop_loss = float(signal.stop_loss)
    sig_tp1 = float(signal.tp1)
    sig_contract_id = int(signal.contract_id)
    end = now.replace(second=0, microsecond=0)
    client = session.info.get("short_term_market_client")
    live_start = max(start, end - timedelta(minutes=60)) if client else end
    rows = (
        await session.scalars(
            select(MarketCandle)
            .where(
                MarketCandle.contract_id == sig_contract_id,
                MarketCandle.timeframe == "1m",
                MarketCandle.is_closed.is_(True),
                MarketCandle.open_time >= start,
                MarketCandle.open_time < live_start,
            )
            .order_by(MarketCandle.open_time)
            .limit(1441)
        )
    ).all()
    cursor = start
    for bar in rows:
        if aware(bar.open_time) != cursor or aware(bar.close_time) != cursor + timedelta(minutes=1):
            return "DEFER"
        verdict = _check_range(bar, direction=sig_direction, stop_loss=sig_stop_loss, tp1=sig_tp1)
        if verdict != "VALID":
            return verdict
        cursor += timedelta(minutes=1)
    if cursor != live_start:
        return "DEFER"
    if client is not None:
        contract = await session.get(Contract, sig_contract_id)
        if contract is None:
            return "DEFER"
        symbol = contract.symbol
        if session.info.pop("delivery_guard_release_before_http", False):
            # Callers without pending writes/advisory locks (dispatch_selected) opt in so
            # no read transaction stays open across exchange HTTP.
            await session.rollback()
        try:
            live = await client.klines(
                symbol,
                "1m",
                start_time=int(live_start.timestamp() * 1000),
                # Toobit endTime can exclude the still-forming candle. Fetch the
                # latest bounded page and verify exact timestamps below instead.
                limit=61,
                server_now=now,
                priority=PRIORITY_CRITICAL,
            )
        except Exception:
            return "DEFER"
        finished = now if supplied_now else datetime.now(UTC)
        if finished - now > timedelta(seconds=10) or finished.replace(second=0, microsecond=0) != end:
            return "DEFER"
        bars = {aware(bar.open_time): bar for bar in live}
        if len(bars) != len(live):
            return "DEFER"
        while cursor <= end:
            live_bar = bars.get(cursor)
            if live_bar is None or aware(live_bar.close_time) != cursor + timedelta(minutes=1):
                return "DEFER"
            if cursor < end and not live_bar.is_closed:
                return "DEFER"
            verdict = _check_range(live_bar, direction=sig_direction, stop_loss=sig_stop_loss, tp1=sig_tp1)
            if verdict != "VALID":
                return verdict
            cursor += timedelta(minutes=1)
        return "VALID"
    ticker = await session.scalar(
        select(MarketTicker)
        .where(MarketTicker.contract_id == signal.contract_id)
        .order_by(MarketTicker.observed_at.desc(), MarketTicker.id.desc())
        .limit(1)
    )
    if ticker is None or ticker.is_stale or ticker.last_price is None:
        return "DEFER"
    observed = aware(ticker.observed_at)
    if observed > now or now - observed > timedelta(seconds=90):
        return "DEFER"
    price = float(ticker.last_price)
    if price <= 0:
        return "DEFER"
    if sig_direction == "LONG" and (price <= sig_stop_loss or price >= sig_tp1):
        return "INVALID"
    if sig_direction == "SHORT" and (price >= sig_stop_loss or price <= sig_tp1):
        return "INVALID"
    return "VALID"
