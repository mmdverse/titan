from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import (
    ATLAlert,
    ATLContractState,
    ATLHistoricalCandle,
    Contract,
    Exchange,
    MarketCandle,
    MarketTicker,
)
from titan.exchange.toobit.client import INTERVAL_MS, ToobitError, ToobitPublicClient
from titan.exchange.toobit.schemas import Candle
from titan.modules.market_data.validation import validate_candles

BOOTSTRAP_TIMEFRAME = "1d"
LIVE_TIMEFRAME = "1m"
HISTORY_PAGE_SIZE = 500
NEAR_ATL_PERCENT = Decimal("1.0")
MEANINGFUL_BREAK_PERCENT = Decimal("0.25")
# Notification step (owner policy 2026-12-11): a "new low" message is sent for
# the first touch and then only when the low is at least this percent deeper
# than the last announced low. Time-based rules are explicitly excluded.
NOTIFY_STEP_PERCENT = Decimal("2")


def is_meaningful_new_low(
    last_notified: str | Decimal | None,
    price: str | Decimal,
    step_pct: Decimal | float | str = NOTIFY_STEP_PERCENT,
) -> bool:
    """True when ``price`` deserves a new-low message: the first announced low
    ever, or at least ``step_pct`` percent deeper than the last announced one."""
    if last_notified is None:
        return True
    try:
        baseline = Decimal(str(last_notified))
        value = Decimal(str(price))
        step = Decimal(str(step_pct))
    except (InvalidOperation, TypeError, ValueError):
        return True
    if baseline <= 0 or step < 0:
        return True
    return value <= baseline * (Decimal(1) - step / Decimal(100))
# Backlog candles older than this are recorded (audit) but never dispatched to Telegram.
REPLAY_MAX_LAG = timedelta(minutes=30)


def _fingerprint_payload(
    contract: Contract, *, include_listed_at: bool, listed_at_override: datetime | None = None
) -> dict[str, Any]:
    listed_at = listed_at_override if include_listed_at else None
    payload = {
        "exchange_id": contract.exchange_id,
        "symbol": contract.symbol,
        "base": contract.base_asset,
        "quote": contract.quote_asset,
        "settle": contract.settle_asset,
        "type": contract.contract_type,
        "asset_class": contract.asset_class,
        "is_crypto": contract.is_crypto,
        "contract_size": str(contract.contract_size),
        "tick_size": str(contract.tick_size),
        "metadata_id": (contract.metadata_json or {}).get("contractId"),
        "inverse": (contract.metadata_json or {}).get("inverse"),
        "closing_start": (contract.metadata_json or {}).get("closingStartTime"),
        "closing_end": (contract.metadata_json or {}).get("closingEndTime"),
        "contract_generation": (contract.metadata_json or {}).get("_atl_generation", 0),
    }
    if include_listed_at:
        payload["listed_at"] = listed_at.isoformat() if listed_at else None
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def contract_fingerprint(contract: Contract) -> str:
    """Prevent history reuse across symbol, quote, settlement, type, or multiplier changes.

    ``listed_at`` is intentionally NOT part of the identity fingerprint: the universe sync may
    start exposing it later (Toobit ``launchTime``), and that must not wipe verified ATL history.
    """
    return _fingerprint_payload(contract, include_listed_at=False)


def legacy_contract_fingerprints(contract: Contract) -> set[str]:
    """Fingerprints the ATL state may carry from before ``listed_at`` left the identity payload.

    Covers both the untouched case (listing still unknown) and the case where the universe
    sync gained a ``launchTime`` after the state was written — adopt-forward, never wipe.
    """
    current = _fingerprint_payload(
        contract, include_listed_at=True, listed_at_override=contract.listed_at
    )
    unknown = _fingerprint_payload(contract, include_listed_at=True, listed_at_override=None)
    return {current, unknown}


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


async def _record_event(
    session: AsyncSession,
    *,
    contract: Contract,
    state: ATLContractState,
    event_type: str,
    observed_at: datetime,
    current_price: Decimal | None,
    previous_atl: Decimal | None,
    new_atl: Decimal | None = None,
    candle_time: datetime | None = None,
    event_details: dict[str, Any] | None = None,
) -> ATLAlert | None:
    baseline = format(previous_atl, "f") if previous_atl is not None else "none"
    if event_type == "ATL_CONFIRMED":
        level = format(new_atl, "f") if new_atl is not None else "none"
        event_key = f"atl:{contract.id}:{state.contract_fingerprint}:{event_type}:{baseline}:{level}"
    else:
        event_key = f"atl:{contract.id}:{state.contract_fingerprint}:{event_type}:{baseline}"
    existing = await session.scalar(select(ATLAlert.id).where(ATLAlert.event_key == event_key))
    if existing is not None:
        return None
    event = ATLAlert(
        contract_id=contract.id,
        event_key=event_key,
        event_type=event_type,
        observed_at=observed_at,
        current_price=current_price,
        previous_atl=previous_atl,
        new_atl=new_atl,
        history_first_at=state.history_first_at,
        history_is_complete=state.status == "READY",
        timeframe=LIVE_TIMEFRAME,
        details={
            "candle_time": candle_time.isoformat() if candle_time else None,
            "state": state.status,
            "history_has_gaps": state.history_has_gaps,
            "history_completeness_reason": (state.details or {}).get("history_completeness_reason"),
            "replay": bool((event_details or {}).get("replay", False)),
            **(event_details or {}),
        },
    )
    session.add(event)
    await session.flush()
    return event


async def _get_or_reset_state(session: AsyncSession, contract: Contract, now: datetime) -> ATLContractState:
    fingerprint = contract_fingerprint(contract)
    state = await session.scalar(select(ATLContractState).where(ATLContractState.contract_id == contract.id))
    if state is None:
        state = ATLContractState(
            contract_id=contract.id,
            contract_fingerprint=fingerprint,
            status="BOOTSTRAPPING",
            history_timeframe=BOOTSTRAP_TIMEFRAME,
            details={"bootstrap_started_at": now.isoformat()},
        )
        session.add(state)
        await session.flush()
    elif (
        state.contract_fingerprint != fingerprint
        and state.contract_fingerprint in legacy_contract_fingerprints(contract)
    ):
        # Listing metadata became visible to the universe sync; identity is unchanged.
        # Adopt the new fingerprint without wiping verified history.
        state.contract_fingerprint = fingerprint
        state.details = {
            **(state.details or {}),
            "fingerprint_migrated_at": now.isoformat(),
            "fingerprint_migration": "LISTED_AT_REMOVED_FROM_IDENTITY",
        }
    elif state.contract_fingerprint != fingerprint:
        state.contract_fingerprint = fingerprint
        state.status = "BOOTSTRAPPING"
        state.history_timeframe = BOOTSTRAP_TIMEFRAME
        state.history_cursor_before = None
        state.history_first_at = None
        state.history_exhausted_at = None
        state.history_has_gaps = False
        state.history_pages = 0
        state.atl_price = None
        state.atl_at = None
        state.provisional_low = None
        state.provisional_low_at = None
        state.last_1m_candle_at = None
        state.last_price = None
        state.details = {"bootstrap_restarted_at": now.isoformat(), "reason": "CONTRACT_METADATA_CHANGED"}
    return state

def _ready_verdict(contract: Contract, state: ATLContractState) -> tuple[bool, str]:
    """Decide whether an exhausted bootstrap can be reported as READY.

    Two honest verification paths, recorded distinctly:
    - COMPLETE_FROM_LISTING: exchange-listed start known and first candle reaches it (±1 day).
    - EXCHANGE_HISTORY_EXHAUSTED: listing unknown; bootstrap reached the exchange's paging
      boundary with no gaps. The claim is «all history the exchange serves was verified»,
      not «since listing» — templates must label it that way.
    Gaps always cap the state at PARTIAL.
    """
    if state.history_has_gaps:
        return False, "HISTORICAL_GAPS"
    listed_at = _aware(contract.listed_at)
    first_at = _aware(state.history_first_at)
    if listed_at is not None:
        verified = first_at is not None and first_at <= listed_at + timedelta(days=1)
        return (True, "COMPLETE_FROM_LISTING") if verified else (False, "LISTING_START_NOT_REACHED")
    return True, "EXCHANGE_HISTORY_EXHAUSTED"

async def _bootstrap_page(
    session: AsyncSession,
    client: ToobitPublicClient,
    contract: Contract,
    state: ATLContractState,
    now: datetime,
) -> dict[str, Any]:
    cursor = _aware(state.history_cursor_before)
    # Release any read transaction before exchange HTTP; state remains attached (expire_on_commit=False).
    await session.commit()
    try:
        rows = await client.klines(
            contract.symbol,
            BOOTSTRAP_TIMEFRAME,
            end_time=int(cursor.timestamp() * 1000) if cursor else int(now.timestamp() * 1000),
            limit=HISTORY_PAGE_SIZE,
            server_now=now,
        )
    except ToobitError as exc:
        state.status = "HISTORY_UNAVAILABLE"
        state.details = {
            **(state.details or {}),
            "last_error": str(exc)[:300],
            "last_error_at": now.isoformat(),
        }
        return {"status": state.status, "bars": 0, "error": str(exc)[:200]}

    valid = validate_candles(rows, BOOTSTRAP_TIMEFRAME, now=now).candles if rows else []
    if not valid:
        # An empty response after backward paging is the only signal used to declare that
        # exchange history has been exhausted. API errors never mark a baseline complete.
        if state.atl_price is not None:
            state.history_exhausted_at = now
            start_verified, reason = _ready_verdict(contract, state)
            state.status = "READY" if start_verified else "PARTIAL"
            state.details = {
                **(state.details or {}),
                "history_exhausted_at": now.isoformat(),
                "listing_start_verified": _aware(contract.listed_at) is not None
                and _aware(state.history_first_at) is not None
                and _aware(state.history_first_at) <= _aware(contract.listed_at) + timedelta(days=1),
                "history_completeness_reason": reason,
            }
            state.history_cursor_before = None
            return {
                "status": state.status,
                "bars": 0,
                "history_exhausted": True,
                "history_complete": state.status == "READY",
            }
        state.status = "HISTORY_UNAVAILABLE"
        return {"status": state.status, "bars": 0, "history_exhausted": False}

    validation = validate_candles(rows, BOOTSTRAP_TIMEFRAME, now=now)
    if validation.missing_bar_count:
        state.history_has_gaps = True
    oldest = min(candle.open_time for candle in valid)
    previous_first = _aware(state.history_first_at)
    if previous_first is not None and oldest >= previous_first:
        state.status = "HISTORY_UNAVAILABLE"
        state.details = {
            **(state.details or {}),
            "last_error": "HISTORICAL_PAGINATION_STALLED",
            "last_error_at": now.isoformat(),
        }
        return {"status": state.status, "bars": 0, "history_exhausted": False}
    if cursor is not None:
        expected_newest = (
            cursor + timedelta(milliseconds=1) - timedelta(milliseconds=INTERVAL_MS[BOOTSTRAP_TIMEFRAME])
        )
        actual_newest = max(candle.open_time for candle in valid)
        if actual_newest < expected_newest:
            state.history_has_gaps = True
    historical_rows = (
        await session.scalars(
            select(ATLHistoricalCandle).where(
                ATLHistoricalCandle.contract_id == contract.id,
                ATLHistoricalCandle.contract_fingerprint == state.contract_fingerprint,
                ATLHistoricalCandle.timeframe == BOOTSTRAP_TIMEFRAME,
                ATLHistoricalCandle.open_time.in_([candle.open_time for candle in valid]),
            )
        )
    ).all()
    stored_by_time = {row.open_time: row for row in historical_rows}
    for candle in valid:
        historical = stored_by_time.get(candle.open_time)
        if historical is None:
            historical = ATLHistoricalCandle(
                contract_id=contract.id,
                contract_fingerprint=state.contract_fingerprint,
                timeframe=BOOTSTRAP_TIMEFRAME,
                open_time=candle.open_time,
                low=candle.low,
                high=candle.high,
                close=candle.close,
                volume=candle.volume,
                source="toobit-rest",
            )
            session.add(historical)
        else:
            historical.low = candle.low
            historical.high = candle.high
            historical.close = candle.close
            historical.volume = candle.volume
        if state.atl_price is None or candle.low < state.atl_price:
            state.atl_price = candle.low
            state.atl_at = candle.open_time
    state.history_first_at = min(filter(None, (_aware(state.history_first_at), oldest)))
    state.history_cursor_before = oldest - timedelta(milliseconds=1)
    state.history_pages += 1
    state.status = "BOOTSTRAPPING"
    state.details = {
        **(state.details or {}),
        "last_page_at": now.isoformat(),
        "last_page_bars": len(valid),
        "last_page_gaps": validation.missing_bar_count,
    }
    return {"status": state.status, "bars": len(valid), "history_exhausted": False}


def _candle_from_row(row: MarketCandle, symbol: str) -> Candle:
    opened = _aware(row.open_time)
    closed = _aware(row.close_time)
    assert opened is not None and closed is not None
    return Candle(
        symbol=symbol,
        timeframe=row.timeframe,
        open_time=opened,
        close_time=closed,
        open=row.open,
        high=row.high,
        low=row.low,
        close=row.close,
        volume=row.volume,
        quote_volume=row.quote_volume,
        trade_count=row.trade_count,
        taker_buy_base_volume=row.taker_buy_base_volume,
        taker_buy_quote_volume=row.taker_buy_quote_volume,
        is_closed=row.is_closed,
    )


async def scan_atl_contract(
    session: AsyncSession,
    client: ToobitPublicClient,
    contract: Contract,
    *,
    now: datetime,
) -> dict[str, Any]:
    """Advance one contract's lifetime daily-low backfill, then monitor live 1m lows."""
    if not contract.is_active or not contract.is_crypto or contract.contract_type != "PERPETUAL":
        return {"status": "OUT_OF_SCOPE", "events": []}
    state = await _get_or_reset_state(session, contract, now)
    events: list[int] = []
    if state.status in {"BOOTSTRAPPING", "HISTORY_UNAVAILABLE"}:
        result = await _bootstrap_page(session, client, contract, state, now)
        state.last_checked_at = now
        return {
            **result,
            "contract_id": contract.id,
            "events": events,
            "atl": state.atl_price,
            "history_first_at": state.history_first_at,
        }

    if state.status == "PARTIAL" and _aware(state.history_exhausted_at) is not None:
        # Deployed before listing dates existed: re-verify exhausted bootstraps in place.
        ready, reason = _ready_verdict(contract, state)
        if ready:
            state.status = "READY"
            state.details = {
                **(state.details or {}),
                "history_completeness_reason": reason,
                "ready_reevaluated_at": now.isoformat(),
            }

    ticker = await session.scalar(
        select(MarketTicker)
        .where(MarketTicker.contract_id == contract.id, MarketTicker.observed_at <= now)
        .order_by(MarketTicker.observed_at.desc())
        .limit(1)
    )
    ticker_time = _aware(ticker.observed_at) if ticker is not None else None
    live_price = (
        ticker.last_price
        if ticker is not None
        and not ticker.is_stale
        and ticker_time is not None
        and now - ticker_time <= timedelta(minutes=5)
        else None
    )
    if live_price is not None and live_price > 0:
        state.last_price = live_price

    start = _aware(state.last_1m_candle_at)
    if start is not None:
        start += timedelta(milliseconds=INTERVAL_MS[LIVE_TIMEFRAME])
    else:
        start = now - timedelta(milliseconds=INTERVAL_MS[LIVE_TIMEFRAME] * 1000)
    rows = (
        await session.scalars(
            select(MarketCandle)
            .where(
                MarketCandle.contract_id == contract.id,
                MarketCandle.timeframe == LIVE_TIMEFRAME,
                MarketCandle.is_closed.is_(True),
                MarketCandle.open_time >= start,
                MarketCandle.open_time <= now,
            )
            .order_by(MarketCandle.open_time)
            .limit(1000)
        )
    ).all()
    candles = [_candle_from_row(row, contract.symbol) for row in rows]
    validation = validate_candles(candles, LIVE_TIMEFRAME, now=now) if candles else None
    valid = validation.candles if validation else []
    if validation and validation.missing_bar_count:
        # A missed 1m ingest must not permanently discredit an exhausted daily history;
        # count it for observability instead of flipping READY -> PARTIAL forever.
        state.details = {
            **(state.details or {}),
            "live_gap_bars_seen": int((state.details or {}).get("live_gap_bars_seen", 0))
            + int(validation.missing_bar_count),
            "live_gap_last_at": now.isoformat(),
        }
    replay_ids: list[int] = []

    for candle in valid:
        candle_time = _aware(candle.open_time)
        candle_close_time = _aware(candle.close_time) or (
            candle_time + timedelta(milliseconds=INTERVAL_MS[LIVE_TIMEFRAME]) if candle_time else None
        )
        last_candle_time = _aware(state.last_1m_candle_at)
        if candle_time is None or (last_candle_time is not None and candle_time <= last_candle_time):
            continue
        is_replay = candle_close_time is not None and now - candle_close_time > REPLAY_MAX_LAG
        event_observed_at = candle_close_time if is_replay and candle_close_time is not None else now

        def _emit(event: ATLAlert | None, replay: bool) -> bool:
            if event is None:
                return False
            (replay_ids if replay else events).append(event.id)
            return True

        current_floor = state.atl_price
        if current_floor is not None and candle.low < current_floor:
            if state.provisional_low is None or candle.low < state.provisional_low:
                state.provisional_low = candle.low
                state.provisional_low_at = candle_time
            if candle.close < current_floor:
                previous = current_floor
                confirmed_low = min(state.provisional_low, candle.low)
                confirmed_time = _aware(state.provisional_low_at) or candle_time
                state.atl_price = confirmed_low
                state.atl_at = confirmed_time
                state.provisional_low = None
                state.provisional_low_at = None
                decline = (previous - confirmed_low) / previous * Decimal(100)
                if decline >= MEANINGFUL_BREAK_PERCENT:
                    event = await _record_event(
                        session,
                        contract=contract,
                        state=state,
                        event_type="ATL_CONFIRMED",
                        observed_at=event_observed_at,
                        current_price=candle.close,
                        previous_atl=previous,
                        new_atl=confirmed_low,
                        candle_time=candle_time,
                        event_details={"replay": is_replay},
                    )
                    _emit(event, is_replay)
            else:
                event = await _record_event(
                    session,
                    contract=contract,
                    state=state,
                    event_type="ATL_POTENTIAL_BREAK",
                    observed_at=event_observed_at,
                    current_price=candle.close,
                    previous_atl=current_floor,
                    candle_time=candle_time,
                    event_details={
                        "penetration_low": str(state.provisional_low),
                        "replay": is_replay,
                    },
                )
                _emit(event, is_replay)
        if state.provisional_low is not None and current_floor is not None and candle.close >= current_floor:
            # Penetration episode ended without an ATL-confirming close; drop the stale low so a
            # much later confirmation can never resurrect a weeks-old wick.
            state.provisional_low = None
            state.provisional_low_at = None
        state.last_1m_candle_at = candle_time
        if live_price is None:
            live_price = candle.close

    if state.atl_price is not None and live_price is not None and live_price > 0:
        current_floor = state.atl_price
        relative = (live_price - current_floor) / current_floor * Decimal(100)
        if Decimal(0) <= relative <= NEAR_ATL_PERCENT:
            event = await _record_event(
                session,
                contract=contract,
                state=state,
                event_type="ATL_NEAR",
                observed_at=now,
                current_price=live_price,
                previous_atl=current_floor,
            )
            if event:
                events.append(event.id)
        elif live_price < current_floor:
            event = await _record_event(
                session,
                contract=contract,
                state=state,
                event_type="ATL_POTENTIAL_BREAK",
                observed_at=now,
                current_price=live_price,
                previous_atl=current_floor,
            )
            if event:
                events.append(event.id)
    state.last_checked_at = now
    return {
        "status": state.status,
        "contract_id": contract.id,
        "bars": len(valid),
        "events": events,
        "replay_events": len(replay_ids),
        "atl": state.atl_price,
        "price": state.last_price,
        "history_first_at": state.history_first_at,
        "history_complete": state.status == "READY",
    }


async def atl_history_inventory(session: AsyncSession) -> dict[str, Any]:
    """Database-only coverage inventory, using actual exchange-contract classification."""
    contracts = (
        await session.scalars(
            select(Contract)
            .join(Exchange, Exchange.id == Contract.exchange_id)
            .where(
                Exchange.code == "toobit",
                Exchange.is_active.is_(True),
                Contract.is_active.is_(True),
                Contract.trading_status == "TRADING",
                Contract.is_crypto.is_(True),
                Contract.contract_type == "PERPETUAL",
            )
        )
    ).all()
    states = (await session.scalars(select(ATLContractState))).all()
    by_contract = {row.contract_id: row for row in states}
    summary: dict[str, int] = {
        "BOOTSTRAPPING": 0,
        "READY": 0,
        "PARTIAL": 0,
        "HISTORY_UNAVAILABLE": 0,
        "NOT_STARTED": 0,
    }
    first_dates: dict[str, str | None] = {}
    for contract in contracts:
        state = by_contract.get(contract.id)
        status = (
            state.status
            if state and state.contract_fingerprint == contract_fingerprint(contract)
            else "NOT_STARTED"
        )
        summary[status] = summary.get(status, 0) + 1
        if state and state.history_first_at:
            first_at = _aware(state.history_first_at)
            if first_at is not None:
                first_dates[contract.symbol] = first_at.isoformat()
    return {
        "eligible_contracts": len(contracts),
        "coverage_by_status": summary,
        "history_start_by_symbol": first_dates,
    }
