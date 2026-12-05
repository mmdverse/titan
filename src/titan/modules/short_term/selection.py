"""Deterministic ranking for five-minute directional signal windows.

The caller must persist candidates and serialize closing each window. Ranking alone
is not a dispatch or a durable queue.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal


@dataclass(frozen=True)
class RankedCandidate:
    signal_id: str
    contract_id: int
    direction: str
    score: Decimal
    data_quality: Decimal | None
    discovered_at: datetime


def window_start(observed_at: datetime) -> datetime:
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("discovery time must be timezone-aware")
    utc = observed_at.astimezone(UTC)
    return utc.replace(minute=(utc.minute // 5) * 5, second=0, microsecond=0)


def window_end(observed_at: datetime) -> datetime:
    return window_start(observed_at) + timedelta(minutes=5)


def rank_window(candidates: list[RankedCandidate]) -> list[RankedCandidate]:
    """Top three per direction, one per contract/direction, deterministic ties.

    Score is primary; data-quality score breaks ties. Unknown quality sorts below
    known quality. All candidates must belong to the same discovery window.
    """
    if not candidates:
        return []
    starts = {window_start(item.discovered_at) for item in candidates}
    if len(starts) != 1:
        raise ValueError("candidates must be from one five-minute window")
    if any(item.direction not in {"LONG", "SHORT"} for item in candidates):
        raise ValueError("unsupported direction")
    if len({item.signal_id for item in candidates}) != len(candidates):
        raise ValueError("duplicate signal id")
    ordered = sorted(
        candidates,
        key=lambda item: (
            -item.score,
            item.data_quality is None,
            -(item.data_quality or Decimal(0)),
            item.discovered_at.astimezone(UTC),
            item.signal_id,
        ),
    )
    selected: list[RankedCandidate] = []
    counts = {"LONG": 0, "SHORT": 0}
    seen: set[tuple[int, str]] = set()
    for item in ordered:
        key = (item.contract_id, item.direction)
        if counts[item.direction] >= 3 or key in seen:
            continue
        counts[item.direction] += 1
        seen.add(key)
        selected.append(item)
    return selected


async def _selection_guard(session):
    """Serialize discovery and window closure across PostgreSQL workers."""
    from sqlalchemy import text

    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(1848752104, 17)"))


async def enqueue_candidate(session, signal, data_quality=None):
    """Persist a discovery using a fresh database clock after acquiring the guard.

    The signal and queue entry must be committed together by the caller.
    """
    from sqlalchemy import func, select

    from titan.db.models import ShortTermSelectionCandidate, ShortTermSelectionWindow

    await _selection_guard(session)
    if session.get_bind().dialect.name == "postgresql":
        now = await session.scalar(select(func.clock_timestamp()))
    else:
        now = datetime.now(UTC)
    start = window_start(now)
    window = await session.get(ShortTermSelectionWindow, start)
    if window is None:
        window = ShortTermSelectionWindow(window_start=start, status="OPEN")
        session.add(window)
        await session.flush()
    if window.status != "OPEN":
        raise RuntimeError("cannot add to a closed selection window")
    session.add(
        ShortTermSelectionCandidate(
            signal_id=signal.id,
            window_start=start,
            discovered_at=now,
            data_quality=data_quality,
            state="PENDING",
        )
    )
    await session.flush()
    return start


async def close_due_windows(session, now: datetime | None = None):
    """Atomically persist deterministic winners for all completed windows.

    Network dispatch must happen only after the caller commits these selections.
    """
    from sqlalchemy import func, select

    from titan.db.models import ShortTermSelectionCandidate, ShortTermSelectionWindow, ShortTermSignal

    await _selection_guard(session)
    if now is None:
        if session.get_bind().dialect.name == "postgresql":
            now = await session.scalar(select(func.clock_timestamp()))
        else:
            now = datetime.now(UTC)
    cutoff = window_start(now)
    windows = (
        await session.scalars(
            select(ShortTermSelectionWindow)
            .where(ShortTermSelectionWindow.status == "OPEN", ShortTermSelectionWindow.window_start < cutoff)
            .order_by(ShortTermSelectionWindow.window_start)
            .with_for_update()
        )
    ).all()
    winners = []
    for window in windows:
        records = (
            await session.execute(
                select(ShortTermSelectionCandidate, ShortTermSignal)
                .join(ShortTermSignal, ShortTermSignal.id == ShortTermSelectionCandidate.signal_id)
                .where(ShortTermSelectionCandidate.window_start == window.window_start)
            )
        ).all()
        candidates = [
            RankedCandidate(
                signal_id=signal.id,
                contract_id=signal.contract_id,
                direction=signal.direction,
                score=signal.score,
                data_quality=record.data_quality,
                discovered_at=(
                    record.discovered_at.replace(tzinfo=UTC)
                    if record.discovered_at.tzinfo is None
                    else record.discovered_at
                ),
            )
            for record, signal in records
            if signal.status == "NEW"
            and (
                signal.expires_at.replace(tzinfo=UTC)
                if signal.expires_at.tzinfo is None
                else signal.expires_at
            )
            > now
        ]
        chosen = {item.signal_id for item in rank_window(candidates)}
        for record, signal in records:
            record.state = "SELECTED" if record.signal_id in chosen else "REJECTED"
            if record.state == "REJECTED" and signal.status == "NEW" and signal.notified_at is None:
                signal.status = "CLOSED"
                signal.context = {**(signal.context or {}), "selection_result": "NOT_SELECTED"}
        window.status = "CLOSED"
        window.closed_at = now
        winners.extend(sorted(chosen))
    await session.flush()
    return winners


async def dispatch_selected(database, settings, *, limit: int = 6, client=None):
    """Close due windows durably, then process selected rows with row locks.

    A crash before the selection commit rolls selection back. Once committed,
    SELECTED rows remain retryable after restart. Failed Telegram deliveries use
    the existing delivery retry mechanism. Telegram itself is not exactly-once.
    """
    from sqlalchemy import or_, select

    from titan.db.models import ShortTermSelectionCandidate, ShortTermSignal
    from titan.modules.notifications.telegram import notify_short_term_signal
    from titan.modules.short_term.delivery_guard import check_candidate_for_delivery

    async with database.session() as session:
        await close_due_windows(session)
    async with database.session() as session:
        ids = list(
            (
                await session.scalars(
                    select(ShortTermSelectionCandidate.signal_id)
                    .where(
                        ShortTermSelectionCandidate.state == "SELECTED",
                        or_(
                            ShortTermSelectionCandidate.next_attempt_at.is_(None),
                            ShortTermSelectionCandidate.next_attempt_at <= datetime.now(UTC),
                        ),
                    )
                    .order_by(
                        ShortTermSelectionCandidate.next_attempt_at.asc().nullsfirst(),
                        ShortTermSelectionCandidate.window_start,
                        ShortTermSelectionCandidate.signal_id,
                    )
                    .limit(limit)
                )
            ).all()
        )
    results = []
    for signal_id in ids:
        # Phase 1: claim under row locks, then COMMIT before any exchange HTTP so
        # bulk market-data backfills can never keep this transaction idle >15s.
        async with database.session() as session:
            candidate = await session.scalar(
                select(ShortTermSelectionCandidate)
                .where(
                    ShortTermSelectionCandidate.signal_id == signal_id,
                    ShortTermSelectionCandidate.state == "SELECTED",
                )
                .with_for_update(skip_locked=True)
            )
            if candidate is None:
                continue
            snapshot = await session.scalar(
                select(ShortTermSignal)
                .where(ShortTermSignal.id == signal_id)
                .with_for_update(skip_locked=True)
            )
            if snapshot is None:
                continue
        async with database.session() as check_session:
            if client is not None:
                check_session.info["short_term_market_client"] = client
                check_session.info["delivery_guard_release_before_http"] = True
            check = await check_candidate_for_delivery(check_session, snapshot)
        # Phase 2: re-acquire row locks and re-verify nothing transitioned during HTTP.
        async with database.session() as session:
            if client is not None:
                session.info["short_term_market_client"] = client
            candidate = await session.scalar(
                select(ShortTermSelectionCandidate)
                .where(
                    ShortTermSelectionCandidate.signal_id == signal_id,
                    ShortTermSelectionCandidate.state == "SELECTED",
                )
                .with_for_update(skip_locked=True)
            )
            if candidate is None:
                continue
            signal = await session.scalar(
                select(ShortTermSignal)
                .where(ShortTermSignal.id == signal_id)
                .with_for_update(skip_locked=True)
            )
            if (
                signal is None
                or signal.status != "NEW"
                or (signal.context or {}).get("selection_queue_v1") is None
            ):
                continue
            if check == "DEFER":
                candidate.next_attempt_at = datetime.now(UTC) + timedelta(seconds=90)
                results.append("DEFERRED_DATA")
                continue
            if check == "INVALID":
                candidate.state = "CANCELLED"
                if signal.status == "NEW" and signal.notified_at is None:
                    signal.status = "INVALIDATED"
                    signal.context = {**(signal.context or {}), "selection_result": "INVALID_BEFORE_DELIVERY"}
                results.append("INVALID")
                continue
            if not await reserve_direction_slot(session, candidate, signal):
                candidate.next_attempt_at = datetime.now(UTC) + timedelta(seconds=30)
                results.append("DEFERRED_RATE_LIMIT")
                continue
            # Phase 1b already ran check_candidate_for_delivery outside any lock/tx just now;
            # do not repeat exchange HTTP inside Phase 2's row locks + advisory locks.
            session.info["delivery_guard_already_verified"] = True
            result = await notify_short_term_signal(session, settings, signal_id)
            candidate.state = "DISPATCHED"
            deliveries = result.get("deliveries", [])
            warning_failed = any(
                delivery.get("status") == "FAILED"
                for warning in result.get("warnings", [])
                for delivery in warning.get("deliveries", [])
            )
            if (
                signal.notified_at is None
                and not warning_failed
                and not any(item.get("status") == "FAILED" for item in deliveries)
            ):
                signal.status = "CLOSED"
                signal.context = {**(signal.context or {}), "selection_result": "NOT_DELIVERED"}
            results.append(str(result.get("status", "UNKNOWN")))
    return {"examined": len(ids), "results": results}


async def reserve_direction_slot(
    session, candidate, signal, *, now: datetime | None = None, wait: bool = True
) -> bool:
    """Reserve a rolling five-minute slot, serialized with sends and retries.

    Reservation is conservative: an attempt consumes a slot even if Telegram
    rejects it. The caller must hold this transaction through its send attempt.
    """
    from sqlalchemy import func, select, text

    from titan.db.models import ShortTermSelectionCandidate, ShortTermSignal

    if session.get_bind().dialect.name == "postgresql":
        lock_id = 18 if signal.direction == "LONG" else 19
        if wait:
            await session.execute(text("SELECT pg_advisory_xact_lock(1848752104, :id)"), {"id": lock_id})
        else:
            acquired = await session.scalar(
                text("SELECT pg_try_advisory_xact_lock(1848752104, :id)"), {"id": lock_id}
            )
            if not acquired:
                return False
        if now is None:
            now = await session.scalar(select(func.clock_timestamp()))
    now = now or datetime.now(UTC)
    count = await session.scalar(
        select(func.count(ShortTermSelectionCandidate.signal_id))
        .join(ShortTermSignal, ShortTermSignal.id == ShortTermSelectionCandidate.signal_id)
        .where(
            ShortTermSignal.direction == signal.direction,
            ShortTermSelectionCandidate.signal_id != candidate.signal_id,
            ShortTermSelectionCandidate.dispatch_at > now - timedelta(minutes=5),
        )
    )
    if (count or 0) >= 3:
        return False
    candidate.dispatch_at = now
    await session.flush()
    return True
