"""Live signal lifecycle monitoring on Last Price (pure).

The mission requires monitoring on reliable Last Price with reference type
recorded, WITHOUT waiting for candle closes. Ties resolve STOP-FIRST: if one
update touches both SL and TP, the stop is recorded (conservative, no lookahead).
"""

from __future__ import annotations

from datetime import datetime

STATUS_SL = "SL_HIT"
STATUS_TP = "TP_HIT"
STATUS_EXPIRED = "EXPIRED"

EVENT_BREAKEVEN = "BREAKEVEN_ARMED"
EVENT_PARTIAL = "PARTIAL_2R"


def check_signal_managed(
    *,
    direction: str,
    entry_price: float,
    sl_price: float,
    tp_price: float,
    price: float,
    now: datetime,
    detected_at: datetime,
    expire_at: datetime | None = None,
    management: str = "none",
    be_armed: bool = False,
    partial_taken: bool = False,
) -> tuple[str | None, str | None, bool, bool, str | None]:
    """Live trade management (mission: stop management + partial TP), tick-based.

    Returns ``(status, note, be_armed, partial_taken, event)``. The stop moves to
    breakeven after +1R; ``be_partial`` also books 50% at +2R. Stop-first is
    preserved: on one update touching both stop and target, the stop wins.
    ``expire_at=None`` means no time expiry (owner policy): the signal lives
    until TP or SL resolves it.
    """
    if direction not in ("up", "down"):
        raise ValueError("direction must be up or down")
    if entry_price <= 0 or sl_price <= 0 or tp_price <= 0 or price <= 0:
        raise ValueError("prices must be positive")
    up = direction == "up"
    risk = abs(entry_price - sl_price)
    stop = entry_price if be_armed else sl_price
    event: str | None = None
    # 1. stop first (conservative)
    if (up and price <= stop) or (not up and price >= stop):
        gap_note = "price<=stop" if up else "price>=stop"
        return STATUS_SL, f"ref=last_price;{gap_note}", be_armed, partial_taken, event
    # 2. management state changes (event emitted once per transition)
    if management != "none" and risk > 0:
        favorable = (price - entry_price) if up else (entry_price - price)
        if management == "be_partial" and not partial_taken and favorable >= 2.0 * risk:
            partial_taken = True
            be_armed = True
            event = EVENT_PARTIAL
        elif not be_armed and favorable >= risk:
            be_armed = True
            event = EVENT_BREAKEVEN
    # 3. target
    if (up and price >= tp_price) or (not up and price <= tp_price):
        gap_note = "price>=tp" if up else "price<=tp"
        return STATUS_TP, f"ref=last_price;{gap_note}", be_armed, partial_taken, event
    if expire_at is not None and now >= expire_at:
        return STATUS_EXPIRED, "ref=last_price;horizon_elapsed", be_armed, partial_taken, event
    return None, None, be_armed, partial_taken, event


def check_signal(
    *,
    direction: str,
    sl_price: float,
    tp_price: float,
    price: float,
    now: datetime,
    detected_at: datetime,
    expire_at: datetime,
) -> tuple[str | None, str | None]:
    """Return (new_status, note) for one price update; None = still active.

    Reference type note: prices arrive from the Toobit trade stream (Last Price).
    """
    if direction not in ("up", "down"):
        raise ValueError("direction must be up or down")
    if price <= 0 or sl_price <= 0 or tp_price <= 0:
        raise ValueError("prices must be positive")
    note = "ref=last_price"
    if direction == "up":
        if price <= sl_price:  # stop-first on ties (price touching both)
            return STATUS_SL, f"{note};price<=sl"
        if price >= tp_price:
            return STATUS_TP, f"{note};price>=tp"
    else:
        if price >= sl_price:
            return STATUS_SL, f"{note};price>=sl"
        if price <= tp_price:
            return STATUS_TP, f"{note};price<=tp"
    if now >= expire_at:
        return STATUS_EXPIRED, f"{note};horizon_elapsed"
    return None, None
