"""Persistence, universe selection, and lifecycle management for short-term signals."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import (
    Contract,
    MarketTicker,
    ShortTermLifecycleEvent,
    ShortTermSettings,
    ShortTermSignal,
)
from titan.db.session import Database
from titan.exchange.toobit.client import INTERVAL_MS
from titan.modules.intelligence.features import multi_timeframe_context
from titan.modules.market_data.collector import candles_to_frame, recent_candles
from titan.modules.market_data.validation import validate_candles
from titan.modules.short_term.engine import (
    SHORT_TERM_TIMEFRAMES,
    SetupCandidate,
    detect_short_term_setups,
)

ACTIVE_STATUSES = ("NEW", "ACTIVE", "TP1_HIT", "TP2_HIT")
TERMINAL_STATUSES = ("TP3_HIT", "STOPPED", "EXPIRED", "INVALIDATED", "CLOSED")


def _decimal(value: Any) -> Decimal:
    return Decimal(str(round(float(value), 12)))


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


async def get_short_term_settings(session: AsyncSession, *, create: bool = True) -> ShortTermSettings | None:
    row = await session.scalar(select(ShortTermSettings).order_by(ShortTermSettings.id).limit(1))
    if row is None and create:
        row = ShortTermSettings(
            id=1,
            enabled=True,
            min_score=68,
            min_risk_reward=1.5,
            timeframes=list(SHORT_TERM_TIMEFRAMES),
            cooldown_minutes=30,
            max_signals_per_scan=25,
            max_spread_bps=30,
            min_quote_volume_24h=100_000,
        )
        session.add(row)
        await session.flush()
    return row


def short_term_settings_dict(row: ShortTermSettings) -> dict[str, Any]:
    return {
        "enabled": row.enabled,
        "min_score": float(row.min_score),
        "min_risk_reward": float(row.min_risk_reward),
        "timeframes": list(row.timeframes or []),
        "cooldown_minutes": row.cooldown_minutes,
        "max_signals_per_scan": row.max_signals_per_scan,
        "max_spread_bps": float(row.max_spread_bps),
        "min_quote_volume_24h": float(row.min_quote_volume_24h),
        "note": "Technical scenarios only; not validated strategy assignments or orders.",
    }


def signal_dict(row: ShortTermSignal, contract: Contract | None = None) -> dict[str, Any]:
    return {
        "id": row.id,
        "symbol": contract.symbol if contract is not None else None,
        "setup": row.setup,
        "direction": row.direction,
        "timeframe": row.timeframe,
        "status": row.status,
        "score": float(row.score),
        "entry_low": float(row.entry_low),
        "entry_high": float(row.entry_high),
        "stop_loss": float(row.stop_loss),
        "tp1": float(row.tp1),
        "tp2": float(row.tp2) if row.tp2 is not None else None,
        "tp3": float(row.tp3) if row.tp3 is not None else None,
        "risk_reward": float(row.risk_reward),
        "signal_time": row.signal_time.isoformat(),
        "data_timestamp": row.data_timestamp.isoformat(),
        "expires_at": row.expires_at.isoformat(),
        "reasons": row.reasons,
        "indicators": row.indicators,
        "context": row.context,
        "notified_at": row.notified_at.isoformat() if row.notified_at else None,
    }


async def _latest_tickers(session: AsyncSession) -> dict[int, MarketTicker]:
    from titan.modules.market_data.queries import latest_tickers_by_contract

    return await latest_tickers_by_contract(session)


async def select_signal_universe(
    session: AsyncSession, *, limit: int
) -> list[tuple[Contract, MarketTicker | None]]:
    """Select liquid crypto perpetuals without using Core/Watchlist membership."""
    contracts = (
        await session.scalars(
            select(Contract).where(
                Contract.is_active.is_(True),
                Contract.is_crypto.is_(True),
                Contract.contract_type == "PERPETUAL",
            )
        )
    ).all()
    tickers = await _latest_tickers(session)

    def volume(contract: Contract) -> float:
        ticker = tickers.get(contract.id)
        return float(ticker.quote_volume_24h or 0) if ticker is not None else -1.0

    ordered = sorted(contracts, key=lambda item: (-volume(item), item.symbol))
    return [(contract, tickers.get(contract.id)) for contract in ordered[: max(1, limit)]]


def _load_frame(
    candles: list[Any], timeframe: str, *, now: datetime, min_bars: int = 210
) -> tuple[pd.DataFrame | None, dict[str, Any]]:
    validation = validate_candles(candles, timeframe, now=now)
    health = {
        "timeframe": timeframe,
        "status": validation.status,
        "score": validation.score,
        "bars": validation.valid_count,
        "missing": validation.missing_bar_count,
    }
    if not validation.is_usable or validation.valid_count < min_bars or validation.score < 85:
        health["usable"] = False
        return None, health
    frame = candles_to_frame(validation.candles)
    if frame.empty:
        health["usable"] = False
        return None, health
    last_open = frame.index[-1].to_pydatetime()
    if last_open.tzinfo is None:
        last_open = last_open.replace(tzinfo=UTC)
    last_close = last_open + timedelta(milliseconds=INTERVAL_MS[timeframe])
    allowed = max(timedelta(minutes=3), timedelta(milliseconds=INTERVAL_MS[timeframe] * 2))
    if now - last_close > allowed:
        health["usable"] = False
        health["reason"] = "STALE_CLOSED_CANDLES"
        return None, health
    health["usable"] = True
    return frame, health


async def _cooldown_active(
    session: AsyncSession,
    contract_id: int,
    timeframe: str,
    direction: str,
    *,
    now: datetime,
    cooldown_minutes: int,
) -> bool:
    if cooldown_minutes <= 0:
        return False
    since = now - timedelta(minutes=cooldown_minutes)
    existing = await session.scalar(
        select(ShortTermSignal.id)
        .where(
            ShortTermSignal.contract_id == contract_id,
            ShortTermSignal.timeframe == timeframe,
            ShortTermSignal.direction == direction,
            ShortTermSignal.created_at >= since,
        )
        .limit(1)
    )
    return existing is not None


def merge_setup_candidates(
    candidates: list[SetupCandidate],
) -> tuple[list[SetupCandidate], list[dict[str, Any]]]:
    """Resolve opposite same-bar interpretations deterministically."""
    if len(candidates) == 2:
        if abs(candidates[0].score - candidates[1].score) < 5:
            return [], [
                {
                    "timeframe": candidates[0].timeframe,
                    "reason": "CONFLICTING_DIRECTIONS",
                }
            ]
        return [max(candidates, key=lambda item: item.score)], []
    return candidates, []


async def scan_contract_short_term(
    session: AsyncSession,
    contract: Contract,
    settings_row: ShortTermSettings,
    *,
    now: datetime,
    ticker: MarketTicker | None = None,
    timeframes: tuple[str, ...] | None = None,
    history_bars: int = 400,
    max_new_signals: int | None = None,
    queue_selection: bool = False,
    interactive_gate: bool = False,
) -> dict[str, Any]:
    selected = tuple(timeframes or tuple(settings_row.timeframes or SHORT_TERM_TIMEFRAMES))
    invalid = set(selected) - set(SHORT_TERM_TIMEFRAMES)
    if invalid:
        raise ValueError(f"unsupported short-term timeframes: {sorted(invalid)}")
    if ticker is not None:
        if ticker.is_stale:
            return {"symbol": contract.symbol, "status": "SKIPPED", "reason": "STALE_TICKER"}
        if ticker.spread_bps is not None and float(ticker.spread_bps) > float(settings_row.max_spread_bps):
            return {"symbol": contract.symbol, "status": "SKIPPED", "reason": "SPREAD_TOO_WIDE"}
        if ticker.quote_volume_24h is not None and float(ticker.quote_volume_24h) < float(
            settings_row.min_quote_volume_24h
        ):
            return {"symbol": contract.symbol, "status": "SKIPPED", "reason": "INSUFFICIENT_LIQUIDITY"}

    context_timeframes = tuple(dict.fromkeys((*selected, "1h", "4h", "1d")))
    frames: dict[str, pd.DataFrame] = {}
    health: dict[str, Any] = {}
    for timeframe in context_timeframes:
        candles = await recent_candles(session, contract.id, timeframe, limit=history_bars, closed_only=True)
        frame, frame_health = _load_frame(candles, timeframe, now=now)
        health[timeframe] = frame_health
        if frame is not None:
            frames[timeframe] = frame
    bias_cache: dict[int, dict[str, Any]] = {}
    mtf = multi_timeframe_context(frames, bias_cache=bias_cache)
    created: list[ShortTermSignal] = []
    rejected: list[dict[str, Any]] = []
    for timeframe in selected:
        frame = frames.get(timeframe)
        if frame is None:
            continue
        higher_frames = {
            name: value for name, value in frames.items() if INTERVAL_MS[name] > INTERVAL_MS[timeframe]
        }
        higher = multi_timeframe_context(higher_frames, bias_cache=bias_cache)
        bias = float(higher["bias_score"]) if higher["available"] else 0.0
        candidates = detect_short_term_setups(frame, timeframe, higher_timeframe_bias=bias)
        passing = [
            candidate
            for candidate in candidates
            if candidate.score >= float(settings_row.min_score)
            and candidate.risk_reward >= float(settings_row.min_risk_reward)
        ]
        passing, conflicts = merge_setup_candidates(passing)
        if conflicts:
            rejected.extend(conflicts)
            continue
        for candidate in passing:
            if max_new_signals is not None and len(created) >= max_new_signals:
                break
            if await _cooldown_active(
                session,
                contract.id,
                timeframe,
                candidate.direction,
                now=now,
                cooldown_minutes=settings_row.cooldown_minutes,
            ):
                rejected.append(
                    {
                        "timeframe": timeframe,
                        "direction": candidate.direction,
                        "reason": "COOLDOWN",
                    }
                )
                continue
            row = await _persist_candidate(session, contract, candidate, interactive_gate=interactive_gate)
            if row is not None:
                await session.flush()
                if queue_selection:
                    from titan.modules.short_term.selection import enqueue_candidate

                    row.context = {**(row.context or {}), "selection_queue_v1": True}
                    await enqueue_candidate(session, row, contract.data_quality_score)
                created.append(row)
    await session.flush()
    return {
        "symbol": contract.symbol,
        "status": "SCANNED",
        "timeframes_scanned": list(frames),
        "health": health,
        "market_context": mtf,
        "signals_created": len(created),
        "signal_ids": [row.id for row in created],
        "rejected": rejected,
    }


async def _persist_candidate(
    session: AsyncSession,
    contract: Contract,
    candidate: SetupCandidate,
    *,
    interactive_gate: bool = False,
) -> ShortTermSignal | None:
    dedupe = (
        f"short:{contract.id}:{candidate.timeframe}:{candidate.direction}:"
        f"{candidate.setup}:{candidate.signal_time.isoformat()}"
    )
    existing = await session.scalar(select(ShortTermSignal.id).where(ShortTermSignal.dedupe_key == dedupe))
    if existing is not None:
        return None
    row = ShortTermSignal(
        contract_id=contract.id,
        setup=candidate.setup,
        direction=candidate.direction,
        timeframe=candidate.timeframe,
        status="NEW",
        score=_decimal(candidate.score),
        entry_low=_decimal(candidate.entry_low),
        entry_high=_decimal(candidate.entry_high),
        stop_loss=_decimal(candidate.stop_loss),
        tp1=_decimal(candidate.tp1),
        tp2=_decimal(candidate.tp2),
        tp3=_decimal(candidate.tp3),
        risk_reward=_decimal(candidate.risk_reward),
        signal_time=candidate.signal_time,
        data_timestamp=candidate.signal_time,
        expires_at=candidate.expires_at,
        reasons=candidate.reasons,
        indicators=candidate.indicators,
        context={
            **candidate.context,
            **({"interactive_gate_v1": True} if interactive_gate else {}),
        },
        dedupe_key=dedupe,
    )
    session.add(row)
    return row


async def scan_short_term_market(
    database: Database,
    settings: Settings,
    *,
    now: datetime | None = None,
    timeframes: tuple[str, ...] | None = None,
    on_created: Callable[[list[str]], Awaitable[list[dict[str, Any]]]] | None = None,
    queue_selection: bool = False,
) -> dict[str, Any]:
    now = now or datetime.now(tz=UTC)
    async with database.session() as session:
        settings_row = await get_short_term_settings(session)
        assert settings_row is not None
        if not settings_row.enabled:
            return {"status": "DISABLED", "observed_at": now}
        universe = await select_signal_universe(session, limit=settings.short_term_max_contracts)
        all_ids: list[str] = []
        reports: list[dict[str, Any]] = []
        sent_results: list[dict[str, Any]] = []
        for contract, ticker in universe:
            remaining = max(0, settings_row.max_signals_per_scan - len(all_ids))
            try:
                async with session.begin_nested():
                    report = await scan_contract_short_term(
                        session,
                        contract,
                        settings_row,
                        now=now,
                        ticker=ticker,
                        timeframes=timeframes,
                        history_bars=settings.short_term_history_bars,
                        max_new_signals=None if queue_selection else remaining,
                        queue_selection=queue_selection,
                        interactive_gate=(queue_selection and settings.short_term_interactive_gate_enabled),
                    )
            except Exception as exc:
                report = {
                    "symbol": contract.symbol,
                    "status": "FAILED",
                    "error": str(exc)[:500],
                    "signals_created": 0,
                    "signal_ids": [],
                }
            reports.append(report)
            new_ids = list(report.get("signal_ids", []))
            all_ids.extend(new_ids)
            if queue_selection and new_ids:
                await session.commit()
            if on_created is not None and new_ids and not queue_selection:
                # Make each contract's new signals durable before any network send.
                await session.commit()
                try:
                    sent_results.extend(await on_created(new_ids))
                except Exception:
                    # One Telegram failure must not stop the rest of the scan.
                    sent_results.append({"status": "DISPATCH_FAILED"})
        return {
            "status": "COMPLETED",
            "observed_at": now,
            "universe_candidates": len(universe),
            "contracts_scanned": len(reports),
            "failed_contracts": sum(1 for item in reports if item.get("status") == "FAILED"),
            "signals_created": len(all_ids),
            "signal_ids": all_ids,
            "notifications": sent_results,
            "reports": reports,
        }


async def _advance_checkpointed_lifecycle(
    session: AsyncSession,
    row: ShortTermSignal,
    *,
    now: datetime,
    counts: dict[str, Any],
    live_candles: dict[int, list[Any]] | None = None,
) -> list[dict[str, str]]:
    """Advance only over a continuous closed prefix; checkpoint with the state transaction.

    Legacy active rows have no trustworthy checkpoint and must not enter this path.
    A NEW legacy row can safely start from its original data timestamp.
    """
    context = dict(row.context or {})
    state = dict(context.get("lifecycle_checkpoint_v1") or {})
    cursor = _aware(datetime.fromisoformat(state["next_open"])) if state else _aware(row.data_timestamp)
    interval = timedelta(milliseconds=INTERVAL_MS[row.timeframe])
    candles = await recent_candles(
        session, row.contract_id, row.timeframe, limit=80, closed_only=True, start_at=cursor
    )
    if live_candles is not None and row.timeframe == "1m":
        # Merge public, closed bars without writing shared ingestion tables;
        # any missing minute still stops the continuous checkpoint.
        merged = {_aware(candle.open_time): candle for candle in candles}
        for candle in live_candles.get(row.contract_id, []):
            if candle.is_closed and _aware(candle.close_time) <= now:
                merged[_aware(candle.open_time)] = candle
        candles = [merged[key] for key in sorted(merged) if key >= cursor][:80]
    events: list[dict[str, str]] = []
    deadline = _aware(row.expires_at)
    for candle in candles:
        opened = _aware(candle.open_time)
        closed = _aware(candle.close_time)
        if opened != cursor or closed != opened + interval or closed > now:
            break
        high, low = float(candle.high), float(candle.low)
        if not (0 < low <= high and low <= float(candle.open) <= high and low <= float(candle.close) <= high):
            break
        if row.status == "NEW":
            touched = low <= float(row.entry_high) and high >= float(row.entry_low)
            issued = _aware(row.notified_at) if row.notified_at is not None else None
            if issued is not None and closed <= issued:
                cursor = closed
                continue
            if issued is not None and opened < issued < closed:
                stopped_in_bar = (
                    low <= float(row.stop_loss) if row.direction == "LONG" else high >= float(row.stop_loss)
                )
                target_in_bar = high >= float(row.tp1) if row.direction == "LONG" else low <= float(row.tp1)
                if context.get("entry_policy") == "INVALIDATION_OR_24H_V1" and (
                    stopped_in_bar or target_in_bar
                ):
                    # OHLC cannot establish which event came before delivery or entry.
                    context["lifecycle_uncertain_entry"] = (
                        "STOP_IN_DELIVERY_BAR" if stopped_in_bar else "TARGET_IN_DELIVERY_BAR"
                    )
                    context["lifecycle_invalidation_reason"] = "AMBIGUOUS_LEVEL_IN_DELIVERY_BAR"
                    row.status = "INVALIDATED"
                    cursor = closed
                    events.append({"signal_id": row.id, "previous_status": "NEW", "status": "INVALIDATED"})
                    break
                if touched:
                    # Entry may have occurred before or after delivery; track future
                    # price levels but mark every outcome as uncertain.
                    context["lifecycle_uncertain_entry"] = "DELIVERY_WITHIN_TOUCH_BAR"
                    row.status = "ACTIVE"
                    counts["activated"] += 1
                cursor = closed
                continue
            if closed > deadline:
                if opened < deadline and touched:
                    context["lifecycle_uncertain_entry"] = "DEADLINE_WITHIN_TOUCH_BAR"
                    row.status = "ACTIVE"
                    counts["activated"] += 1
                    cursor = closed
                    continue
                row.status = "EXPIRED"
                counts["expired"] += 1
                events.append({"signal_id": row.id, "previous_status": "NEW", "status": "EXPIRED"})
                break
            if not touched and context.get("entry_policy") == "INVALIDATION_OR_24H_V1":
                stopped_before_entry = (
                    low <= float(row.stop_loss) if row.direction == "LONG" else high >= float(row.stop_loss)
                )
                targeted_before_entry = (
                    high >= float(row.tp1) if row.direction == "LONG" else low <= float(row.tp1)
                )
                if stopped_before_entry or targeted_before_entry:
                    row.status = "INVALIDATED"
                    context["lifecycle_invalidation_reason"] = (
                        "STOP_BEFORE_ENTRY" if stopped_before_entry else "TARGET_BEFORE_ENTRY"
                    )
                    cursor = closed
                    events.append({"signal_id": row.id, "previous_status": "NEW", "status": "INVALIDATED"})
                    break
            if touched:
                if context.get("entry_policy") == "INVALIDATION_OR_24H_V1":
                    stop_touched = (
                        low <= float(row.stop_loss)
                        if row.direction == "LONG"
                        else high >= float(row.stop_loss)
                    )
                    target_touched = (
                        high >= float(row.tp1) if row.direction == "LONG" else low <= float(row.tp1)
                    )
                    if stop_touched:
                        context["lifecycle_uncertain_entry"] = "ENTRY_AND_STOP_SAME_BAR"
                    elif target_touched:
                        # OHLC does not reveal whether entry preceded the target.
                        context["lifecycle_uncertain_entry"] = "ENTRY_AND_TARGET_SAME_BAR"
                row.status = "ACTIVE"
                counts["activated"] += 1
            else:
                cursor = closed
                if cursor >= deadline and deadline <= now:
                    row.status = "EXPIRED"
                    counts["expired"] += 1
                    events.append({"signal_id": row.id, "previous_status": "NEW", "status": "EXPIRED"})
                    break
                continue
        stop = float(row.stop_loss)
        stopped = low <= stop if row.direction == "LONG" else high >= stop
        cursor = closed
        if stopped:
            previous = row.status
            row.status = "STOPPED"
            counts["stopped"] += 1
            events.append({"signal_id": row.id, "previous_status": previous, "status": "STOPPED"})
            break
        target_level = {"ACTIVE": 0, "TP1_HIT": 1, "TP2_HIT": 2}.get(row.status, 0)
        for level, target in enumerate((row.tp1, row.tp2, row.tp3), 1):
            if target is None or level <= target_level:
                continue
            reached = high >= float(target) if row.direction == "LONG" else low <= float(target)
            if not reached:
                break
            previous = row.status
            row.status = f"TP{level}_HIT"
            counts["targets"] += 1
            events.append({"signal_id": row.id, "previous_status": previous, "status": row.status})
        if row.status == "TP3_HIT":
            break
    # Reassign JSON so SQLAlchemy persists state even without MutableDict.
    context["lifecycle_checkpoint_v1"] = {"next_open": cursor.isoformat()}
    row.context = context
    return events


async def update_short_term_lifecycle(
    database: Database,
    *,
    now: datetime | None = None,
    limit: int = 500,
    live_candles: dict[int, list[Any]] | None = None,
    only_notified_1m: bool = False,
    exclude_notified_1m: bool = False,
) -> dict[str, Any]:
    """Update activation and TP/SL outcomes from subsequent real closed candles.

    If a candle contains both stop and target, the stop is processed first because OHLC does
    not reveal the intrabar ordering.
    """
    now = now or datetime.now(tz=UTC)
    counts: dict[str, Any] = {"checked": 0, "activated": 0, "expired": 0, "stopped": 0, "targets": 0}
    transitions: list[dict[str, str]] = []
    if only_notified_1m and exclude_notified_1m:
        raise ValueError("incompatible lifecycle filters")
    tracked_1m = (ShortTermSignal.timeframe == "1m") & ShortTermSignal.notified_at.is_not(None)
    filters: list[Any] = [
        ShortTermSignal.status.in_(ACTIVE_STATUSES),
        # Interactive signals are tracked exclusively per-user by monitor_interactive_signals
        # once confirmed; unconfirmed offers never consume lifecycle candle reads.
        func.coalesce(ShortTermSignal.context["interactive_gate_v1"].as_boolean(), False).is_(False),
    ]
    if only_notified_1m:
        filters.append(tracked_1m)
    if exclude_notified_1m:
        filters.append(~tracked_1m)
    async with database.session() as session:
        rows = (
            await session.scalars(
                select(ShortTermSignal)
                .where(
                    *filters,
                    or_(
                        ShortTermSignal.status != "NEW",
                        ShortTermSignal.notified_at.is_not(None),
                        func.coalesce(ShortTermSignal.context["selection_queue_v1"].as_boolean(), False).is_(
                            False
                        ),
                        ShortTermSignal.expires_at <= now,
                    ),
                )
                .order_by(ShortTermSignal.updated_at, ShortTermSignal.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for row in rows:
            if (
                row.status == "NEW"
                and row.notified_at is None
                and (row.context or {}).get("selection_queue_v1")
            ):
                # No fill can be attributed to a signal that was not delivered.
                if _aware(row.expires_at) <= now:
                    row.status = "EXPIRED"
                    row.context = {**(row.context or {}), "selection_result": "EXPIRED_BEFORE_DELIVERY"}
                    counts["expired"] += 1
                continue
            row_transitions: list[dict[str, str]] = []
            counts["checked"] += 1
            if row.status == "NEW" or "lifecycle_checkpoint_v1" in (row.context or {}):
                transitions.extend(
                    await _advance_checkpointed_lifecycle(
                        session, row, now=now, counts=counts, live_candles=live_candles
                    )
                )
                row.updated_at = datetime.now(tz=UTC)
                continue
            candles = await recent_candles(
                session, row.contract_id, row.timeframe, limit=80, closed_only=True
            )
            subsequent = [
                candle for candle in candles if _aware(candle.open_time) >= _aware(row.data_timestamp)
            ]
            if row.status == "NEW" and _aware(row.expires_at) < now and not subsequent:
                row.status = "EXPIRED"
                counts["expired"] += 1
                row_transitions.append({"signal_id": row.id, "previous_status": "NEW", "status": "EXPIRED"})
                transitions.extend(row_transitions)
                continue
            activated = row.status != "NEW"
            target_level = {"NEW": 0, "ACTIVE": 0, "TP1_HIT": 1, "TP2_HIT": 2}.get(row.status, 0)
            for candle in subsequent:
                high = float(candle.high)
                low = float(candle.low)
                if not activated:
                    if _aware(candle.open_time) > _aware(row.expires_at):
                        break
                    # A gap completely through the entry zone is not a fill.  The candle
                    # range must actually overlap the persisted entry interval.
                    entry_touched = low <= float(row.entry_high) and high >= float(row.entry_low)
                    if not entry_touched:
                        continue
                    activated = True
                    row.status = "ACTIVE"
                    counts["activated"] += 1
                stop = float(row.stop_loss)
                tp1 = float(row.tp1)
                tp2 = float(row.tp2) if row.tp2 is not None else None
                tp3 = float(row.tp3) if row.tp3 is not None else None
                if row.direction == "LONG":
                    if low <= stop:
                        previous = row.status
                        row.status = "STOPPED"
                        counts["stopped"] += 1
                        row_transitions.append(
                            {"signal_id": row.id, "previous_status": previous, "status": "STOPPED"}
                        )
                        break
                    reached = (
                        3 if tp3 and high >= tp3 else 2 if tp2 and high >= tp2 else 1 if high >= tp1 else 0
                    )
                else:
                    if high >= stop:
                        previous = row.status
                        row.status = "STOPPED"
                        counts["stopped"] += 1
                        row_transitions.append(
                            {"signal_id": row.id, "previous_status": previous, "status": "STOPPED"}
                        )
                        break
                    reached = 3 if tp3 and low <= tp3 else 2 if tp2 and low <= tp2 else 1 if low <= tp1 else 0
                if reached > target_level:
                    previous = row.status
                    target_status = {1: "TP1_HIT", 2: "TP2_HIT", 3: "TP3_HIT"}
                    for level in range(target_level + 1, reached + 1):
                        next_status = target_status[level]
                        row.status = next_status
                        row_transitions.append(
                            {"signal_id": row.id, "previous_status": previous, "status": next_status}
                        )
                        previous = next_status
                    counts["targets"] += reached - target_level
                    target_level = reached
                    if reached == 3:
                        break
            if row.status == "NEW" and _aware(row.expires_at) < now:
                row.status = "EXPIRED"
                counts["expired"] += 1
                row_transitions.append({"signal_id": row.id, "previous_status": "NEW", "status": "EXPIRED"})
            transitions.extend(row_transitions)
            row.updated_at = datetime.now(tz=UTC)
        for transition in transitions:
            session.add(ShortTermLifecycleEvent(**transition, dispatch_status="PENDING"))
        await session.flush()
    counts["transitions"] = transitions
    return counts


__all__ = [
    "ACTIVE_STATUSES",
    "TERMINAL_STATUSES",
    "get_short_term_settings",
    "scan_contract_short_term",
    "scan_short_term_market",
    "select_signal_universe",
    "short_term_settings_dict",
    "signal_dict",
    "update_short_term_lifecycle",
]
