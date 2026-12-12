"""Risk & RR planning for shadow signals (pure).

Net RR must reach 1:4 AFTER fees, spread, slippage and expected funding. Stops
are real invalidations (price-action structure or the launch base); targets come
from structure (24h window extreme / range-extension projection after breakouts).
A "measured move" of 2×risk is deliberately absent: its gross RR is 2:1 and can
never clear the gate. If no structural target attains RR ≥ 4 the trigger stays
silent (mission: unattainable → no signal).

Cost constants are conservative placeholders until the owner-confirmed Toobit
fee schedule is wired (documented in docs/rebuild/05).
"""

from __future__ import annotations

from dataclasses import dataclass

TAKER_FEE_PCT = 0.055  # per side, %
SPREAD_PCT = 0.02  # % of price
SLIPPAGE_PCT = 0.05  # % of price
FUNDING_PCT_PER_8H = 0.01  # expected |funding| per 8h, %
MIN_NET_RR = 4.0
MAX_ENTRY_DRIFT_PCT = 0.35  # executable-entry tolerance from the zone edge
MAX_MOVE_CONSUMED = 0.60  # "move not mostly done" gate
# Executable entry zone (owner, 2026-12-12): narrower than 1.5% and always on the
# correct side of the stop. The zone is the reference ± the same drift tolerance the
# engine and the battery already use, so the published zone matches the modelled fill.
MAX_ENTRY_ZONE_WIDTH_PCT = 1.5


def cost_pct(horizon_hours: float) -> float:
    return 2 * TAKER_FEE_PCT + SPREAD_PCT + SLIPPAGE_PCT + FUNDING_PCT_PER_8H * (horizon_hours / 8.0)


@dataclass(frozen=True)
class TradePlan:
    entry: float
    sl: float
    tp: float
    target_basis: str
    gross_rr: float
    net_rr: float
    costs_pct: float


def _net_rr(reward_pct: float, risk_pct: float, costs: float) -> float:
    denom = risk_pct + costs
    return (reward_pct - costs) / denom if denom > 0 else 0.0


def plan_trade(
    *,
    direction: str,
    price: float,
    sl_candidate: float,
    high_window: float,
    low_window: float,
    horizon_hours: float,
) -> TradePlan | None:
    """Build the shadow trade plan or return None when RR ≥ 4 is unattainable."""
    if direction not in ("up", "down"):
        raise ValueError("direction must be up or down")
    if price <= 0 or sl_candidate <= 0:
        raise ValueError("prices must be positive")
    costs = cost_pct(horizon_hours)

    if direction == "up":
        if sl_candidate >= price:
            return None
        risk_pct = (price - sl_candidate) / price * 100.0
        candidates: list[tuple[float, str]] = []
        if high_window > price:
            candidates.append((high_window, "structure_high"))
        if low_window > 0 and high_window > low_window and price >= high_window:
            candidates.append((high_window + 0.5 * (high_window - low_window), "range_extension"))
    else:
        if sl_candidate <= price:
            return None
        risk_pct = (sl_candidate - price) / price * 100.0
        candidates = []
        if low_window > 0 and low_window < price:
            candidates.append((low_window, "structure_low"))
        if low_window > 0 and high_window > low_window and price <= low_window:
            extension = low_window - 0.5 * (high_window - low_window)
            if extension > 0:
                candidates.append((extension, "range_extension"))

    best: TradePlan | None = None
    for tp, basis in candidates:
        reward_pct = abs(tp - price) / price * 100.0
        gross = reward_pct / risk_pct if risk_pct > 0 else 0.0
        net = _net_rr(reward_pct, risk_pct, costs)
        if net < MIN_NET_RR:
            continue
        plan = TradePlan(
            entry=price,
            sl=sl_candidate,
            tp=tp,
            target_basis=basis,
            gross_rr=round(gross, 3),
            net_rr=round(net, 3),
            costs_pct=round(costs, 4),
        )
        # prefer the NEAREST structural target that clears the gate (least greed)
        if best is None or abs(tp - price) < abs(best.tp - price):
            best = plan
    return best


@dataclass(frozen=True)
class EntryZone:
    low: float
    high: float
    width_pct: float
    valid: bool
    reason: str


def executable_zone(
    *,
    direction: str,
    entry_ref: float,
    price: float,
    plan_sl: float,
    plan_tp: float,
) -> EntryZone:
    """Pure zone check shared by live triggers and the replay (parity).

    Zone = entry reference ± MAX_ENTRY_DRIFT_PCT, widened only to include the current
    price. Invalid when: the width exceeds MAX_ENTRY_ZONE_WIDTH_PCT, the stop does not
    sit strictly beyond the far edge of the zone, or the target is already inside it.
    """
    if direction not in ("up", "down"):
        raise ValueError("direction must be up or down")
    if entry_ref <= 0 or price <= 0:
        return EntryZone(0.0, 0.0, 0.0, False, "non_positive_price")
    half = entry_ref * MAX_ENTRY_DRIFT_PCT / 100.0
    low = min(entry_ref - half, price)
    high = max(entry_ref + half, price)
    width = (high - low) / entry_ref * 100.0
    if width > MAX_ENTRY_ZONE_WIDTH_PCT:
        return EntryZone(low, high, round(width, 4), False, "zone_too_wide")
    if direction == "down":
        if not plan_sl > high:
            return EntryZone(low, high, round(width, 4), False, "sl_not_beyond_zone")
        if not plan_tp < low:
            return EntryZone(low, high, round(width, 4), False, "tp_inside_zone")
    else:
        if not plan_sl < low:
            return EntryZone(low, high, round(width, 4), False, "sl_not_beyond_zone")
        if not plan_tp > high:
            return EntryZone(low, high, round(width, 4), False, "tp_inside_zone")
    return EntryZone(low, high, round(width, 4), True, "ok")
