"""Immediate Entry Trigger — the seven gates (pure).

A shadow signal fires ONLY when every gate holds (mission layer 2):
pressure forming, price moving as expected, entry still executable, RR ≥ 1:4 net,
move not mostly done, evidence valid, invalidation defined. Any failed gate means
SILENCE — quality over quantity, no fillers, ever.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from titan.hunter.trigger.price_action import PriceActionRead
from titan.hunter.trigger.risk import (
    MAX_ENTRY_DRIFT_PCT,
    MAX_MOVE_CONSUMED,
    MIN_NET_RR,
    EntryZone,
    TradePlan,
    executable_zone,
    plan_trade,
)

PRESSURE_RATIO_MIN = 1.6


@dataclass(frozen=True)
class TriggerInput:
    episode_id: int
    direction: str
    timeframe: str
    predicted_price: float
    episode_age_hours: float
    horizon_hours: float
    start_zone_low: float
    start_zone_high: float
    features: dict[str, float]
    price: float
    pressure_ratio: float | None
    pa: PriceActionRead
    # Battery-measured (2026-12): momentum-style entries lose (−0.4R..−0.65R per
    # trade across TFs) — live signal creation requires a confirmed PA setup
    # unless this is explicitly enabled for research/shadow experiments.
    allow_momentum: bool = False
    # v2 entry model: "retest" = limit at the signal-bar 50% level; "confirmation".
    entry_style: str = "retest"
    # quality gate (battery-validated 2026-12-11): plans below this net RR are
    # skipped. Defaults to the hard floor; production tightens via Settings.
    min_net_rr: float = MIN_NET_RR


@dataclass(frozen=True)
class TriggerDecision:
    direction: str
    timeframe: str
    plan: TradePlan
    gates: dict[str, bool] = field(default_factory=dict)
    evidence: dict[str, object] = field(default_factory=dict)
    entry_zone: EntryZone | None = None


def derive_structure(features: dict[str, float], reference: float) -> tuple[float, float]:
    """(high_window, low_window): stored at scan time, else derived from distances."""
    high = features.get("high_window", 0.0)
    low = features.get("low_window", 0.0)
    if high > 0 and low > 0:
        return high, low
    dist_high = features.get("dist_high_24h_pct", 0.0)  # ≤ 0
    dist_low = features.get("dist_low_24h_pct", 0.0)  # ≥ 0
    high = reference / (1.0 + dist_high / 100.0) if dist_high > -99.9 else reference
    low = reference / (1.0 + dist_low / 100.0) if dist_low > -99.9 else reference
    return high, low


def evaluate(inp: TriggerInput) -> TriggerDecision | None:
    if inp.direction not in ("up", "down"):
        raise ValueError("direction must be up or down")
    if inp.price <= 0:
        raise ValueError("price must be positive")

    high_w, low_w = derive_structure(inp.features, inp.predicted_price)

    # 1. pressure forming (live 60s trade volume vs per-minute baseline)
    pressure_ok = inp.pressure_ratio is not None and inp.pressure_ratio >= PRESSURE_RATIO_MIN
    # 2. price moving as expected (beyond the launch zone edge)
    if inp.direction == "up":
        moving_ok = inp.price >= inp.start_zone_high
        edge = inp.start_zone_high
    else:
        moving_ok = inp.price <= inp.start_zone_low
        edge = inp.start_zone_low
    # 3. entry still executable — anchored to the entry reference for the style:
    #    v2 "retest": a limit rests at the signal-bar 50% level (Brooks) and the
    #    close must stay on the trade's side of it; "confirmation": the
    #    confirmation-bar extreme within drift; momentum: the zone edge.
    if inp.entry_style == "retest" and inp.pa.confirmed and inp.pa.retest_ref:
        entry_ref = inp.pa.retest_ref
        style = "setup_retest"
        drift_pct = 0.0
        executable_ok = inp.price > entry_ref if inp.direction == "up" else inp.price < entry_ref
    elif inp.pa.confirmed and inp.pa.confirmation_extreme:
        entry_ref = inp.pa.confirmation_extreme
        style = "setup"
        drift_pct = abs(inp.price - entry_ref) / entry_ref * 100.0 if entry_ref > 0 else 999.0
        executable_ok = drift_pct <= MAX_ENTRY_DRIFT_PCT
    else:
        entry_ref = edge
        style = "momentum"
        drift_pct = abs(inp.price - entry_ref) / entry_ref * 100.0 if entry_ref > 0 else 999.0
        executable_ok = drift_pct <= MAX_ENTRY_DRIFT_PCT

    # invalidation candidate: PA structure when confirmed, else the launch zone
    if inp.pa.invalidation is not None and inp.pa.confirmed:
        sl_candidate = inp.pa.invalidation
        sl_basis = "price_action"
    else:
        sl_candidate = inp.start_zone_low if inp.direction == "up" else inp.start_zone_high
        sl_basis = "launch_zone"

    plan = plan_trade(
        direction=inp.direction,
        price=inp.price,
        sl_candidate=sl_candidate,
        high_window=high_w,
        low_window=low_w,
        horizon_hours=inp.horizon_hours,
    )
    rr_ok = plan is not None and plan.net_rr >= inp.min_net_rr
    zone: EntryZone | None = None
    if plan is not None:
        zone = executable_zone(
            direction=inp.direction,
            entry_ref=entry_ref,
            price=inp.price,
            plan_sl=plan.sl,
            plan_tp=plan.tp,
        )

    # 4. move not mostly done: fraction of predicted→target already consumed
    not_late_ok = False
    if plan is not None:
        total = abs(plan.tp - inp.predicted_price)
        consumed = abs(inp.price - inp.predicted_price) / total if total > 0 else 1.0
        not_late_ok = consumed <= MAX_MOVE_CONSUMED
    # 5. evidence valid: fresh episode + (confirmed setup OR — only when
    #    explicitly allowed — a non-contradicting chart for momentum style)
    contradicts = (inp.direction == "up" and inp.pa.trend_state == "TREND_DOWN") or (
        inp.direction == "down" and inp.pa.trend_state == "TREND_UP"
    )
    evidence_ok = inp.episode_age_hours <= inp.horizon_hours and (
        inp.pa.confirmed or (not contradicts and inp.allow_momentum)
    )
    # 6. invalidation defined (always true when a plan exists; recorded for audit)
    invalidation_ok = plan is not None and plan.sl != plan.entry

    gates = {
        "pressure_forming": pressure_ok,
        "price_moving_as_expected": moving_ok,
        "entry_executable": executable_ok,
        "rr_achievable": rr_ok,
        "move_not_mostly_done": not_late_ok,
        "evidence_valid": evidence_ok,
        "invalidation_defined": invalidation_ok,
        "entry_zone_valid": zone is not None and zone.valid,
    }
    if not all(gates.values()) or plan is None:
        return None
    return TriggerDecision(
        direction=inp.direction,
        timeframe=inp.timeframe,
        plan=plan,
        gates=gates,
        entry_zone=zone,
        evidence={
            "pa_setup": inp.pa.setup,
            "pa_trend": inp.pa.trend_state,
            "sl_basis": sl_basis,
            "style": style,
            "entry_ref": round(entry_ref, 8),
            "pressure_ratio": round(inp.pressure_ratio or 0.0, 3),
            "entry_drift_pct": round(drift_pct, 4),
            "high_window": round(high_w, 8),
            "low_window": round(low_w, 8),
            "entry_zone": [round(zone.low, 8), round(zone.high, 8)] if zone else None,
            "zone_width_pct": zone.width_pct if zone else None,
            "zone_reason": zone.reason if zone else "no_plan",
        },
    )
