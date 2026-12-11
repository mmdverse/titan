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
