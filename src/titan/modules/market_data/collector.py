from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
from sqlalchemy import or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import CandleSyncState, Contract, DataQualityReport, MarketCandle
from titan.exchange.toobit.client import INTERVAL_MS, ToobitError, ToobitPublicClient
from titan.exchange.toobit.schemas import Candle
from titan.modules.market_data.validation import (
    CandleValidationResult,
    DataIssue,
    summarize_stored_window,
    validate_candles,
)

# A target interval is only synthesized from a strictly lower interval when the exchange
# does not provide it.  The first entry is preferred; all candidates must divide the target.
DERIVATION_SOURCES: dict[str, tuple[str, ...]] = {
    "3m": ("1m",),
    "5m": ("1m",),
    "15m": ("5m", "3m", "1m"),
    "30m": ("15m", "5m", "3m", "1m"),
    "1h": ("30m", "15m", "5m", "1m"),
    "4h": ("1h", "30m", "15m", "1m"),
    "1d": ("4h", "1h", "30m", "15m", "1m"),
}


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


async def download_history(
    client: ToobitPublicClient,
    symbol: str,
    timeframe: str,
    *,
    target_bars: int = 1500,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    max_pages: int = 20,
    server_now: datetime | None = None,
) -> list[Candle]:
    """Download a bounded historical window, paging backwards from ``end_time``.

    Toobit returns the most recent rows at or before ``endTime``. Paging therefore moves the
    cursor strictly before the oldest returned open time. ``start_time`` is an inclusive lower
    bound used by gap-repair jobs.
    """
    if target_bars < 1:
        return []
    if timeframe not in INTERVAL_MS:
        raise ValueError(f"unsupported timeframe: {timeframe}")
    collected: dict[datetime, Candle] = {}
    cursor = _ms(end_time) if end_time else None
    pages = 0
    while len(collected) < target_bars and pages < max_pages:
        remaining = target_bars - len(collected)
        batch = await client.klines(
            symbol,
            timeframe,
            start_time=_ms(start_time) if start_time else None,
            end_time=cursor,
            limit=min(1000, max(2, remaining)),
            server_now=server_now,
        )
        pages += 1
        if not batch:
            break
        new_rows = 0
        for candle in batch:
            if start_time is not None and candle.open_time < start_time:
                continue
            if candle.open_time not in collected:
                new_rows += 1
            collected[candle.open_time] = candle
        oldest = min(candle.open_time for candle in batch)
        next_cursor = _ms(oldest) - 1
        if start_time is not None and next_cursor < _ms(start_time):
            break
        if cursor is not None and next_cursor >= cursor:
            break
        if new_rows == 0:
            break
        cursor = next_cursor
        if len(batch) < 2:
            break
    return [collected[key] for key in sorted(collected)][-target_bars:]


async def _existing_candles(
    session: AsyncSession, contract_id: int, timeframe: str, open_times: list[datetime]
) -> dict[datetime, MarketCandle]:
    if not open_times:
        return {}
    rows = await session.scalars(
        select(MarketCandle).where(
            MarketCandle.contract_id == contract_id,
            MarketCandle.timeframe == timeframe,
            MarketCandle.open_time.in_(open_times),
        )
    )
    return {
        row.open_time.replace(tzinfo=UTC) if row.open_time.tzinfo is None else row.open_time: row
        for row in rows
    }


def derive_candles(
    candles: list[Candle],
    *,
    source_timeframe: str,
    target_timeframe: str,
    now: datetime | None = None,
) -> list[Candle]:
    """Aggregate complete lower-timeframe buckets without inventing missing observations.

    A derived candle is emitted only when every lower-timeframe bar in its bucket exists,
    validates, and is closed.  Incomplete buckets (including the currently open target bar)
    are omitted.  Optional volume fields remain unavailable unless every component has a value.
    """
    if source_timeframe not in INTERVAL_MS or target_timeframe not in INTERVAL_MS:
        raise ValueError("unsupported derivation timeframe")
    source_ms = INTERVAL_MS[source_timeframe]
    target_ms = INTERVAL_MS[target_timeframe]
    if target_ms <= source_ms or target_ms % source_ms:
        raise ValueError("target timeframe must be an integer multiple of the source timeframe")
    now = now or datetime.now(tz=UTC)
    validation = validate_candles(candles, source_timeframe, now=now)
    buckets: dict[datetime, list[Candle]] = {}
    for candle in validation.candles:
        if candle.timeframe != source_timeframe:
            continue
        timestamp_ms = int(candle.open_time.timestamp() * 1000)
        bucket_ms = timestamp_ms - timestamp_ms % target_ms
        bucket = datetime.fromtimestamp(bucket_ms / 1000, tz=UTC)
        buckets.setdefault(bucket, []).append(candle)
    ratio = target_ms // source_ms
    derived: list[Candle] = []
    for bucket, values in sorted(buckets.items()):
        by_time = {item.open_time: item for item in values}
        expected = [bucket + timedelta(milliseconds=source_ms * index) for index in range(ratio)]
        if any(timestamp not in by_time for timestamp in expected):
            continue
        components = [by_time[timestamp] for timestamp in expected]
        close_time = bucket + timedelta(milliseconds=target_ms)
        if close_time > now or any(not item.is_closed for item in components):
            continue
        trade_counts = [item.trade_count for item in components]

        def optional_sum(attribute: str, members: list[Candle] = components) -> Decimal | None:
            raw = [getattr(item, attribute) for item in members]
            return sum(raw, Decimal(0)) if all(value is not None for value in raw) else None

        derived.append(
            Candle(
                symbol=components[0].symbol,
                timeframe=target_timeframe,
                open_time=bucket,
                close_time=close_time,
                open=components[0].open,
                high=max(item.high for item in components),
                low=min(item.low for item in components),
                close=components[-1].close,
                volume=sum((item.volume for item in components), Decimal(0)),
                quote_volume=optional_sum("quote_volume"),
                trade_count=(
                    sum(int(value) for value in trade_counts if value is not None)
                    if all(value is not None for value in trade_counts)
                    else None
                ),
                taker_buy_base_volume=optional_sum("taker_buy_base_volume"),
                taker_buy_quote_volume=optional_sum("taker_buy_quote_volume"),
                is_closed=True,
            )
        )
    return derived


async def _release_idle_tx(session: AsyncSession) -> None:
    """Release the pooled DB connection before network I/O once pending writes are flushed.

    ``expire_on_commit=False`` keeps loaded scalar attributes usable after commit, while
    unflushed caller-staged changes (if any) are left untouched.
    """
    if session.in_transaction() and not (session.new or session.dirty or session.deleted):
        await session.commit()


def _is_structurally_valid(candle: Candle) -> bool:
    """Never persist corrupt/misaligned exchange rows into the canonical candle store."""
    interval = INTERVAL_MS.get(candle.timeframe)
    if interval is None or int(candle.open_time.timestamp() * 1000) % interval != 0:
        return False
    prices = (candle.open, candle.high, candle.low, candle.close)
    return not (
        any(not value.is_finite() or value <= 0 for value in prices)
        or not candle.volume.is_finite()
        or candle.volume < 0
        or candle.high < candle.low
        or candle.high < max(candle.open, candle.close)
        or candle.low > min(candle.open, candle.close)
        or candle.close_time <= candle.open_time
    )


async def store_candles(
    session: AsyncSession,
    contract_id: int,
    candles: list[Candle],
    *,
    quality_flags: list[str] | None = None,
    source: str = "toobit-rest",
) -> tuple[int, int]:
    unique = {candle.open_time: candle for candle in candles if _is_structurally_valid(candle)}
    if not unique:
        return 0, 0

    flags = list(quality_flags or [])
    items = list(unique.values())
    timeframe = items[0].timeframe
    if session.get_bind().dialect.name == "postgresql":
        inserted = updated = 0
        excluded = pg_insert(MarketCandle).excluded
        update_columns = {
            column: getattr(excluded, column)
            for column in (
                "close_time",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "quote_volume",
                "trade_count",
                "taker_buy_base_volume",
                "taker_buy_quote_volume",
                "is_closed",
                "quality_flags",
                "source",
            )
        }
        for offset in range(0, len(items), 500):
            chunk = items[offset : offset + 500]
            values = [
                {
                    "contract_id": contract_id,
                    "timeframe": candle.timeframe,
                    "open_time": candle.open_time,
                    "close_time": candle.close_time,
                    "open": candle.open,
                    "high": candle.high,
                    "low": candle.low,
                    "close": candle.close,
                    "volume": candle.volume,
                    "quote_volume": candle.quote_volume,
                    "trade_count": candle.trade_count,
                    "taker_buy_base_volume": candle.taker_buy_base_volume,
                    "taker_buy_quote_volume": candle.taker_buy_quote_volume,
                    "is_closed": candle.is_closed,
                    "quality_flags": flags,
                    "source": source,
                }
                for candle in chunk
            ]
            stmt = (
                pg_insert(MarketCandle)
                .values(values)
                .on_conflict_do_update(
                    constraint="uq_candle_identity",
                    set_=update_columns,
                    # Skip no-op rewrites of unchanged overlap bars (avoids dead tuples + WAL churn).
                    where=or_(
                        *(
                            getattr(MarketCandle, column).is_distinct_from(getattr(excluded, column))
                            for column in update_columns
                        )
                    ),
                )
                .returning(text("(xmax = 0)"))
            )
            flags_inserted = (await session.scalars(stmt)).all()
            inserted += sum(1 for was_inserted in flags_inserted if was_inserted)
            updated += sum(1 for was_inserted in flags_inserted if not was_inserted)
        return inserted, updated

    existing = await _existing_candles(session, contract_id, timeframe, list(unique))
    inserted = updated = 0
    for candle in unique.values():
        row = existing.get(candle.open_time)
        if row is None:
            row = MarketCandle(
                contract_id=contract_id, timeframe=candle.timeframe, open_time=candle.open_time
            )
            session.add(row)
            inserted += 1
        else:
            updated += 1
        row.close_time = candle.close_time
        row.open = candle.open
        row.high = candle.high
        row.low = candle.low
        row.close = candle.close
        row.volume = candle.volume
        row.quote_volume = candle.quote_volume
        row.trade_count = candle.trade_count
        row.taker_buy_base_volume = candle.taker_buy_base_volume
        row.taker_buy_quote_volume = candle.taker_buy_quote_volume
        row.is_closed = candle.is_closed
        row.quality_flags = flags
        row.source = source
    await session.flush()
    return inserted, updated


async def recent_candles(
    session: AsyncSession,
    contract_id: int,
    timeframe: str,
    *,
    limit: int = 2000,
    closed_only: bool = True,
    start_at: datetime | None = None,
) -> list[Candle]:
    conditions = [MarketCandle.contract_id == contract_id, MarketCandle.timeframe == timeframe]
    if closed_only:
        conditions.append(MarketCandle.is_closed.is_(True))
    if start_at is not None:
        conditions.append(MarketCandle.open_time >= start_at)
    ordering = MarketCandle.open_time.asc() if start_at is not None else MarketCandle.open_time.desc()
    # Project columns directly instead of hydrating millions of MarketCandle ORM instances
    # into the session identity map on every short-term/core-intelligence scan (~14% CPU in py-spy).
    rows = (
        await session.execute(
            select(
                MarketCandle.open_time,
                MarketCandle.close_time,
                MarketCandle.open,
                MarketCandle.high,
                MarketCandle.low,
                MarketCandle.close,
                MarketCandle.volume,
                MarketCandle.quote_volume,
                MarketCandle.trade_count,
                MarketCandle.taker_buy_base_volume,
                MarketCandle.taker_buy_quote_volume,
                MarketCandle.is_closed,
            )
            .where(*conditions)
            .order_by(ordering)
            .limit(limit)
        )
    ).all()
    result: list[Candle] = []
    for row in rows if start_at is not None else reversed(rows):
        vals: tuple[Any, ...] = tuple(row)
        ot, ct, o, h, lo, cl, vol, qv, tc, tbb, tbq, isc = vals
        result.append(
            Candle(
                symbol="",
                timeframe=timeframe,
                open_time=_as_utc(ot),
                close_time=_as_utc(ct),
                open=o,
                high=h,
                low=lo,
                close=cl,
                volume=vol,
                quote_volume=qv,
                trade_count=tc,
                taker_buy_base_volume=tbb,
                taker_buy_quote_volume=tbq,
                is_closed=bool(isc),
            )
        )
    return result


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def _recent_window_tuples(
    session: AsyncSession,
    contract_id: int,
    timeframe: str,
    *,
    limit: int,
) -> list[tuple[datetime, datetime, Decimal, bool]]:
    """Read only (open_time, close_time, volume, is_closed) ascending without ORM hydration."""
    rows = (
        await session.execute(
            select(
                MarketCandle.open_time,
                MarketCandle.close_time,
                MarketCandle.volume,
                MarketCandle.is_closed,
            )
            .where(MarketCandle.contract_id == contract_id, MarketCandle.timeframe == timeframe)
            .order_by(MarketCandle.open_time.desc())
            .limit(limit)
        )
    ).all()
    return [(_as_utc(r[0]), _as_utc(r[1]), r[2], bool(r[3])) for r in reversed(rows)]


_STORED_WINDOW_SUMMARY_SQL = text(
    """
    WITH recent AS (
        SELECT open_time, close_time, volume, is_closed
        FROM (
            SELECT open_time, close_time, volume, is_closed
            FROM market_candles
            WHERE contract_id = :cid AND timeframe = :tf
            ORDER BY open_time DESC
            LIMIT :lim
        ) latest_n
        ORDER BY open_time ASC
    ),
    closed AS (
        SELECT open_time, volume, lag(open_time) OVER (ORDER BY open_time ASC) AS prev_open
        FROM recent
        WHERE is_closed AND close_time <= :now
    ),
    gaps AS (
        SELECT
            prev_open,
            open_time,
            greatest(
                0,
                round(extract(epoch FROM (open_time - prev_open)) * 1000.0 / :expected_ms)::int - 1
            ) AS missing
        FROM closed
        WHERE prev_open IS NOT NULL
          AND extract(epoch FROM (open_time - prev_open)) * 1000.0 > :expected_ms
    ),
    med AS (
        SELECT
            count(*) AS pos_vol_count,
            percentile_cont(0.5) WITHIN GROUP (ORDER BY volume::double precision) AS center
        FROM closed
        WHERE volume > 0
    ),
    counts AS (
        SELECT
            (SELECT count(*) FROM recent) AS input_count,
            count(*) AS valid_count,
            max(open_time) AS last_closed_open
        FROM closed
    ),
    abn AS (
        SELECT CASE
            WHEN med.pos_vol_count >= 20 AND med.center > 0 THEN (
                SELECT count(*) FROM closed
                WHERE volume > CAST((med.center * 100.0)::text AS numeric)
            )
            ELSE 0
        END AS abnormal
        FROM med
    )
    SELECT
        counts.input_count,
        counts.valid_count,
        counts.last_closed_open,
        abn.abnormal,
        coalesce((SELECT sum(missing) FROM gaps), 0) AS missing,
        coalesce(
            (SELECT json_agg(json_build_array(
                (extract(epoch FROM prev_open) * 1000)::bigint,
                (extract(epoch FROM open_time) * 1000)::bigint,
                missing
            ) ORDER BY open_time) FROM gaps),
            '[]'::json
        ) AS gap_edges
    FROM counts, abn
    """
)


async def _stored_window_summary_pg(
    session: AsyncSession,
    contract_id: int,
    timeframe: str,
    *,
    limit: int,
    reference_candles: list[Candle],
    now: datetime,
) -> tuple[CandleValidationResult, tuple[datetime, datetime, int] | None, datetime | None]:
    """Compute the exact stored-window validation in PG and return 1 row instead of ``limit`` rows.

    Bit-equivalent to ``_recent_window_tuples`` + ``summarize_stored_window`` +
    ``_gap_ranges_from_opens(closed_opens, tf)[0]`` on aligned candles, without shipping
    ~1M tuples/minute (513 contracts x 2,000 bars) across asyncpg into Python every tick.
    """
    import json

    expected_ms = INTERVAL_MS[timeframe]
    row = (
        await session.execute(
            _STORED_WINDOW_SUMMARY_SQL,
            {"cid": contract_id, "tf": timeframe, "lim": limit, "now": now, "expected_ms": expected_ms},
        )
    ).one()
    input_count = int(row.input_count)
    if input_count == 0:
        return validate_candles([], timeframe, now=now), None, None

    valid_count = int(row.valid_count)
    abnormal = int(row.abnormal)
    raw_edges = row.gap_edges
    edges: list[list[int]] = json.loads(raw_edges) if isinstance(raw_edges, str) else list(raw_edges or [])
    issues: list[DataIssue] = []
    first_gap: tuple[datetime, datetime, int] | None = None
    interval = timedelta(milliseconds=expected_ms)
    for idx, (prev_ms, open_ms, count) in enumerate(edges):
        prev_open = datetime.fromtimestamp(prev_ms / 1000, tz=UTC)
        curr_open = datetime.fromtimestamp(open_ms / 1000, tz=UTC)
        missing_n = int(count)
        issues.append(
            DataIssue(
                "HISTORICAL_GAP",
                "critical" if missing_n > 2 else "warning",
                f"{missing_n} candle(s) missing between closed bars",
                prev_open,
            )
        )
        if idx == 0:
            first_gap = (prev_open + interval, curr_open - interval, missing_n)

    if abnormal:
        issues.append(DataIssue("ABNORMAL_VOLUME", "warning", f"{abnormal} extreme volume observations"))
    missing = int(row.missing)
    score = round(max(0.0, 100.0 - min(30.0, missing * 1.5) - min(10.0, abnormal * 0.5)), 4)
    missing_ratio = missing / max(1, valid_count + missing)
    if missing_ratio > 0.01:
        status = "FAIL"
    elif score < 98 or missing or abnormal:
        status = "WARN"
    else:
        status = "PASS"
    last_closed = _as_utc(row.last_closed_open) if row.last_closed_open is not None else None
    result = CandleValidationResult(
        timeframe=timeframe,
        input_count=input_count,
        valid_count=valid_count,
        duplicate_count=0,
        out_of_order_count=0,
        invalid_ohlc_count=0,
        missing_bar_count=missing,
        open_candle_count=input_count - valid_count,
        misaligned_count=0,
        abnormal_volume_count=abnormal,
        score=score,
        status=status,
        issues=issues,
        candles=reference_candles,
    )
    return result, first_gap, last_closed


_STORED_WINDOW_COUNTS_IO_SQL = text(
    """
    SELECT
        count(*) AS input_count,
        count(*) FILTER (WHERE open_time <= :last_closed) AS valid_count,
        max(open_time) FILTER (WHERE open_time <= :last_closed) AS last_closed_open
    FROM (
        SELECT open_time
        FROM market_candles
        WHERE contract_id = :cid AND timeframe = :tf
        ORDER BY open_time DESC
        LIMIT :lim
    ) s
    """
)


async def _clean_tail_window_summary_pg(
    session: AsyncSession,
    contract_id: int,
    timeframe: str,
    *,
    limit: int,
    reference_candles: list[Candle],
    now: datetime,
    expected_latest_closed: datetime,
    state: CandleSyncState,
    prev_closed_open: datetime | None,
    downloaded: list[Candle],
) -> tuple[CandleValidationResult, datetime | None] | None:
    """Prove a rolling clean PASS window with an index-only count + 30 recent closed volumes.

    If the previous ``limit``-bar window was verified PASS/100.0 (zero gaps, zero abnormal
    volumes) less than an hour ago, dropping oldest clean bars preserves missing=0/abnormal=0.
    If every newly closed bar chains contiguously from ``prev_closed_open`` and does not exceed
    100x the median of the preceding 30 closed volumes (conservative bound), missing/abnormal
    stay 0. Counts then come from ``(contract_id,timeframe,open_time)`` alone (Index Only Scan,
    ~0.15ms vs ~20ms heap fetch of 2,000 rows). Any doubt falls back to full SQL summary.
    """
    from statistics import median

    if (
        state.last_status != "PASS"
        or state.quality_score is None
        or float(state.quality_score) != 100.0
        or state.quality_flags
        or state.last_reported_at is None
        or now - _as_utc(state.last_reported_at) >= timedelta(hours=1)
        or state.last_closed_open_time is None
        or prev_closed_open is None
        or _as_utc(state.last_closed_open_time) != prev_closed_open
    ):
        return None

    interval = timedelta(milliseconds=INTERVAL_MS[timeframe])
    new_closed = sorted(
        (c for c in downloaded if c.is_closed and c.close_time <= now and c.open_time > prev_closed_open),
        key=lambda c: c.open_time,
    )
    expected_next = prev_closed_open + interval
    if expected_next > expected_latest_closed and not new_closed:
        pass  # No new bar closed since the verified window; nothing changed.
    else:
        cursor = prev_closed_open
        for c in new_closed:
            if c.open_time != cursor + interval:
                return None
            cursor = c.open_time
        if not new_closed or cursor < expected_latest_closed:
            return None
        prior_vols = [
            float(v)
            for v in (
                await session.scalars(
                    select(MarketCandle.volume)
                    .where(
                        MarketCandle.contract_id == contract_id,
                        MarketCandle.timeframe == timeframe,
                        MarketCandle.is_closed.is_(True),
                        MarketCandle.open_time <= prev_closed_open,
                    )
                    .order_by(MarketCandle.open_time.desc())
                    .limit(30)
                )
            ).all()
            if v is not None and v > 0
        ]
        if len(prior_vols) < 20:
            return None
        center = median(prior_vols)
        if center <= 0:
            return None
        threshold = Decimal(str(center * 100.0))
        if any(c.volume > threshold for c in new_closed):
            return None

    row = (
        await session.execute(
            _STORED_WINDOW_COUNTS_IO_SQL,
            {"cid": contract_id, "tf": timeframe, "lim": limit, "last_closed": expected_latest_closed},
        )
    ).one()
    input_count = int(row.input_count)
    if input_count == 0:
        return None
    valid_count = int(row.valid_count)
    last_closed = _as_utc(row.last_closed_open) if row.last_closed_open is not None else None
    if valid_count > 0 and last_closed != expected_latest_closed:
        # Tail did not reach the latest expected close -> not a clean contiguous extension.
        return None
    return (
        CandleValidationResult(
            timeframe=timeframe,
            input_count=input_count,
            valid_count=valid_count,
            duplicate_count=0,
            out_of_order_count=0,
            invalid_ohlc_count=0,
            missing_bar_count=0,
            open_candle_count=input_count - valid_count,
            misaligned_count=0,
            abnormal_volume_count=0,
            score=100.0,
            status="PASS",
            issues=[],
            candles=reference_candles,
        ),
        last_closed,
    )


def _gap_ranges_from_opens(
    open_times: list[datetime], timeframe: str
) -> list[tuple[datetime, datetime, int]]:
    expected = timedelta(milliseconds=INTERVAL_MS[timeframe])
    gaps: list[tuple[datetime, datetime, int]] = []
    for previous, current in zip(open_times, open_times[1:], strict=False):
        distance = current - previous
        if distance > expected:
            missing = int(distance / expected) - 1
            gaps.append((previous + expected, current - expected, missing))
    return gaps


async def sync_candles(
    session: AsyncSession,
    client: ToobitPublicClient,
    contract: Contract,
    timeframe: str,
    *,
    target_bars: int = 1500,
    now: datetime | None = None,
    repair_gaps: bool = True,
    max_gap_repairs: int = 20,
    prefer_derivation: bool = False,
) -> dict[str, Any]:
    """Synchronize one contract/timeframe and prove the resulting quality.

    The first run backfills ``target_bars``. Later runs refresh a small overlap and, when the
    service was offline, backfill the missing interval. Detected interior gaps are repaired in
    bounded follow-up requests; remaining gaps stay visible in the quality report. No exchange
    HTTP call is executed while holding a checked-out database transaction.
    """
    now = now or await client.server_time()
    contract_id = contract.id
    symbol = contract.symbol
    latest = await session.scalar(
        select(MarketCandle.open_time)
        .where(MarketCandle.contract_id == contract_id, MarketCandle.timeframe == timeframe)
        .order_by(MarketCandle.open_time.desc())
        .limit(1)
    )
    if latest is not None:
        latest = _as_utc(latest)
    await _release_idle_tx(session)

    derivation: dict[str, Any] | None = None
    interval = timedelta(milliseconds=INTERVAL_MS[timeframe])
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    elapsed_intervals = (now - epoch) // interval
    current_open = epoch + elapsed_intervals * interval
    expected_latest_closed = current_open - interval
    derived_locally = False
    if (
        prefer_derivation
        and latest is not None
        and timeframe in DERIVATION_SOURCES
        and DERIVATION_SOURCES[timeframe][0] == "1m"
    ):
        ratio = INTERVAL_MS[timeframe] // INTERVAL_MS["1m"]
        needed_target = max(4, int((now - latest) / interval) + 4)
        lower_limit = min(target_bars * ratio + ratio, needed_target * ratio + ratio)
        lower = await recent_candles(session, contract_id, "1m", limit=lower_limit, closed_only=True)
        await _release_idle_tx(session)
        if len(lower) >= ratio:
            candidate_derived = derive_candles(
                lower, source_timeframe="1m", target_timeframe=timeframe, now=now
            )
            if candidate_derived and (
                expected_latest_closed <= latest or candidate_derived[-1].open_time >= expected_latest_closed
            ):
                downloaded = candidate_derived
                derivation = {
                    "source_timeframe": "1m",
                    "bars": len(candidate_derived),
                    "reason": "LOCAL_1M_AGGREGATION",
                }
                derived_locally = True

    download_error: ToobitError | None = None
    try:
        if derived_locally:
            pass
        elif latest is None:
            downloaded = await download_history(
                client,
                symbol,
                timeframe,
                target_bars=target_bars,
                end_time=now,
                server_now=now,
            )
        else:
            start = latest - interval * 2
            if latest < expected_latest_closed:
                # Catch up from the last persisted bar rather than fetching only the latest page.
                missing_estimate = max(2, int((now - latest) / interval) + 2)
                downloaded = await download_history(
                    client,
                    symbol,
                    timeframe,
                    # History already exists: fetch only the missing span plus overlap,
                    # not the entire bootstrap window on every ordinary refresh.
                    target_bars=min(5000, missing_estimate),
                    start_time=start,
                    end_time=now,
                    server_now=now,
                )
            else:
                downloaded = await client.klines(
                    symbol,
                    timeframe,
                    start_time=_ms(start),
                    end_time=_ms(now),
                    limit=1000,
                    server_now=now,
                )
    except ToobitError as exc:
        # An exchange may not list every otherwise valid interval.  Derive it only from real
        # lower-timeframe candles; if no complete source exists, surface the original failure.
        downloaded = []
        download_error = exc

    if not downloaded and not derived_locally and timeframe in DERIVATION_SOURCES:
        for source_timeframe in DERIVATION_SOURCES[timeframe]:
            ratio = INTERVAL_MS[timeframe] // INTERVAL_MS[source_timeframe]
            lower = await recent_candles(
                session, contract_id, source_timeframe, limit=target_bars * ratio + ratio, closed_only=True
            )
            if len(lower) < ratio:
                await _release_idle_tx(session)
                try:
                    await sync_candles(
                        session,
                        client,
                        contract,
                        source_timeframe,
                        target_bars=min(5000, target_bars * ratio),
                        now=now,
                        repair_gaps=repair_gaps,
                        max_gap_repairs=max_gap_repairs,
                    )
                except Exception:
                    continue
                lower = await recent_candles(
                    session,
                    contract_id,
                    source_timeframe,
                    limit=target_bars * ratio + ratio,
                    closed_only=True,
                )
            derived = derive_candles(
                lower,
                source_timeframe=source_timeframe,
                target_timeframe=timeframe,
                now=now,
            )
            if not derived:
                continue
            source = f"derived-from-{source_timeframe}"
            await store_candles(
                session,
                contract_id,
                derived,
                quality_flags=[source.upper().replace("-", "_")],
                source=source,
            )
            downloaded = derived
            derivation = {
                "source_timeframe": source_timeframe,
                "bars": len(derived),
                "reason": "EXCHANGE_INTERVAL_UNAVAILABLE",
            }
            break
    if download_error is not None and not downloaded:
        raise download_error

    downloaded_validation = validate_candles(downloaded, timeframe, now=now)
    inserted, updated = await store_candles(session, contract_id, downloaded)
    gap_repairs = 0
    summary_limit = max(target_bars, len(downloaded), 2000)
    reference = downloaded_validation.candles
    last_closed: datetime | None = None

    state = await session.get(CandleSyncState, (contract_id, timeframe))
    if session.get_bind().dialect.name == "postgresql":
        prev_closed_open: datetime | None = None
        if state is not None and state.last_closed_open_time is not None and latest is not None:
            recorded_closed = _as_utc(state.last_closed_open_time)
            # `latest` may be that same closed bar or one forming bar ahead of it (whose
            # open_time now equals expected_latest_closed); anything further is a tail gap.
            if latest in (recorded_closed, recorded_closed + interval):
                prev_closed_open = recorded_closed
        fast: tuple[CandleValidationResult, datetime | None] | None = None
        if state is not None:
            fast = await _clean_tail_window_summary_pg(
                session,
                contract_id,
                timeframe,
                limit=summary_limit,
                reference_candles=reference,
                now=now,
                expected_latest_closed=expected_latest_closed,
                state=state,
                prev_closed_open=prev_closed_open,
                downloaded=downloaded,
            )
        if fast is not None:
            validation, last_closed = fast
        else:
            while True:
                validation, first_gap, last_closed = await _stored_window_summary_pg(
                    session,
                    contract_id,
                    timeframe,
                    limit=summary_limit,
                    reference_candles=reference,
                    now=now,
                )
                if not repair_gaps or first_gap is None or gap_repairs >= max_gap_repairs:
                    break
                gap_start, gap_end, missing = first_gap
                await _release_idle_tx(session)
                repaired = await download_history(
                    client,
                    symbol,
                    timeframe,
                    target_bars=missing + 2,
                    start_time=gap_start,
                    end_time=gap_end + timedelta(milliseconds=INTERVAL_MS[timeframe]),
                    server_now=now,
                )
                new_inserted, new_updated = await store_candles(session, contract_id, repaired)
                if new_inserted == 0:
                    break
                inserted += new_inserted
                updated += new_updated
                downloaded.extend(repaired)
                gap_repairs += 1
                reference = validate_candles(downloaded, timeframe, now=now).candles
    else:
        window: list[tuple[datetime, datetime, Decimal, bool]] | None = None
        if repair_gaps:
            for _ in range(max_gap_repairs):
                window = await _recent_window_tuples(
                    session, contract_id, timeframe, limit=max(target_bars, 2000)
                )
                closed_opens = [
                    open_time
                    for open_time, close_time, _, is_closed in window
                    if is_closed and close_time <= now
                ]
                gaps = _gap_ranges_from_opens(closed_opens, timeframe)
                if not gaps:
                    break
                gap_start, gap_end, missing = gaps[0]
                await _release_idle_tx(session)
                repaired = await download_history(
                    client,
                    symbol,
                    timeframe,
                    target_bars=missing + 2,
                    start_time=gap_start,
                    end_time=gap_end + timedelta(milliseconds=INTERVAL_MS[timeframe]),
                    server_now=now,
                )
                new_inserted, new_updated = await store_candles(session, contract_id, repaired)
                if new_inserted == 0:
                    break
                inserted += new_inserted
                updated += new_updated
                downloaded.extend(repaired)
                gap_repairs += 1

        if gap_repairs == 0 and window is not None and summary_limit <= max(target_bars, 2000):
            stored_rows = window
        else:
            stored_rows = await _recent_window_tuples(session, contract_id, timeframe, limit=summary_limit)
        if gap_repairs > 0:
            reference = validate_candles(downloaded, timeframe, now=now).candles
        validation = summarize_stored_window(stored_rows, timeframe, reference_candles=reference, now=now)
        closed_times = [
            open_time
            for open_time, close_time, _, is_closed in stored_rows
            if is_closed and close_time <= now
        ]
        last_closed = closed_times[-1] if closed_times else None

    score = Decimal(str(validation.score))
    quality_flags = sorted({issue.code for issue in validation.issues})
    finished_at = datetime.now(tz=UTC)

    previous_status = state.last_status if state is not None else None
    previous_reported = _as_utc(state.last_reported_at) if state and state.last_reported_at else None
    should_report = (
        state is None
        or state.last_reported_at is None
        or state.last_status != validation.status
        or state.quality_score is None
        or abs(float(state.quality_score) - validation.score) >= 1.0
        or previous_reported is None
        or now - previous_reported >= timedelta(hours=1)
    )
    if should_report:
        session.add(
            DataQualityReport(
                contract_id=contract_id,
                timeframe=timeframe,
                observed_at=now,
                score=score,
                status=validation.status,
                checks=validation.as_dict(),
            )
        )
    if state is None:
        state = CandleSyncState(contract_id=contract_id, timeframe=timeframe)
        session.add(state)
    state.last_closed_open_time = last_closed
    state.last_sync_observed_at = now
    state.last_sync_finished_at = finished_at
    state.last_status = validation.status
    state.consecutive_failures = 0
    state.quality_score = score
    state.quality_flags = quality_flags
    if should_report:
        state.last_reported_at = now
    state.updated_at = finished_at

    current_contract = await session.get(Contract, contract_id)
    if current_contract is not None:
        prev_dq = current_contract.data_quality_score
        # Score moves in 0.5 steps whenever one extreme-volume bar rolls in/out of the 2,000-bar
        # window. Rewriting contracts on sub-1.0 jitter row-locks all 513 contracts every minute and
        # collides with asset-scoring. Keep the <95 risk/regime boundary and status changes exact.
        crossed_risk_gate = prev_dq is not None and (float(prev_dq) < 95.0) != (validation.score < 95.0)
        if (
            prev_dq is None
            or crossed_risk_gate
            or previous_status != validation.status
            or abs(float(prev_dq) - validation.score) >= 1.0
        ):
            current_contract.data_quality_score = score
    await session.flush()
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "downloaded": len(downloaded),
        "inserted": inserted,
        "updated": updated,
        "gap_repairs": gap_repairs,
        "derivation": derivation,
        "derived_locally": derived_locally,
        "validation": validation,
    }


def candles_to_frame(candles: list[Candle]) -> pd.DataFrame:
    rows = [
        {
            "open_time": candle.open_time,
            "close_time": candle.close_time,
            "open": float(candle.open),
            "high": float(candle.high),
            "low": float(candle.low),
            "close": float(candle.close),
            "volume": float(candle.volume),
            "quote_volume": float(candle.quote_volume) if candle.quote_volume is not None else None,
            "trade_count": candle.trade_count,
        }
        for candle in candles
    ]
    frame = pd.DataFrame(rows)
    if not frame.empty:
        frame = frame.sort_values("open_time").set_index("open_time", drop=False)
    return frame


__all__ = [
    "CandleValidationResult",
    "DERIVATION_SOURCES",
    "candles_to_frame",
    "derive_candles",
    "download_history",
    "recent_candles",
    "store_candles",
    "sync_candles",
    "validate_candles",
]
