"""Validation verdict registry for Sniper setup families.

A family may reach production dispatch only after passing the full gate battery
(per-family rules -> IS/OOS -> walk-forward folds -> regime slices -> per-contract
dispersion -> parameter sensitivity -> cost model -> baseline comparison).
See ``docs/reports/2026-12-07-sniper-backtest_FA.md`` for the evidence, including
the 2026-12-07 addendum with the weekly Always-In production-rule validation.

Status as of 2026-12-07 (owner order, this date): exactly one slice is VALIDATED —
``("BREAKOUT_RETEST", "LONG", "1d")`` under the production rule (daily detection +
weekly Always-In gate, causal). Everything else is REJECTED and never dispatches.

This module is the single point where a family becomes dispatchable. Flipping an
entry to VALIDATED requires (a) the evidence to exist and be linked in the report,
and (b) explicit owner approval in writing (AGENTS.md rule: user-facing signal flow
changes need owner sign-off). Do not edit casually.
"""

from __future__ import annotations

# Supported production timeframes for the Sniper engine.
SUPPORTED_TIMEFRAMES = ("1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d")

VALIDATED_FAMILIES: tuple[tuple[str, str, str], ...] = (
    ("BREAKOUT_RETEST", "LONG", "1d"),
)

FAMILY_STATUS: dict[tuple[str, str, str], str] = {
    (setup, direction, tf): (
        "VALIDATED" if (setup, direction, tf) in VALIDATED_FAMILIES else "REJECTED"
    )
    for setup in (
        "BREAKOUT_RETEST",
        "FAILED_BREAKOUT",
        "H2_PULLBACK",
        "L2_PULLBACK",
        "DAYHUNT_IGNITION",
    )
    for direction in ("LONG", "SHORT")
    for tf in SUPPORTED_TIMEFRAMES
}

REJECTION_EVIDENCE = (
    "docs/reports/2026-12-07-sniper-backtest_FA.md "
    "(2026-12-07 folds/eras: no other slice passed the gate battery)"
)

VALIDATION_EVIDENCE = {
    ("BREAKOUT_RETEST", "LONG", "1d"): (
        "docs/reports/2026-12-07-sniper-backtest_FA.md (addendum 2026-12-07): "
        "1d LONG BREAKOUT_RETEST, weekly-Always-In causal gate; "
        "fold1 n=622 PF 1.83 expR +0.65; fold2 n=607 PF 1.33 expR +0.28 (marginal); "
        "fold3 n=400 PF 1.46 expR +0.39; eras A/B/C all positive "
        "(PF 1.33/1.57/1.65, expR +0.27/+0.46/+0.54); funding-stress PF>=1.26/expR>=+0.23; "
        "beats baseline every fold (PF +0.15..+0.33); 27/45 contracts profitable; "
        "owner-approved live dispatch 2026-12-07."
    ),
}

def family_verdict(setup: str, direction: str, timeframe: str) -> str:
    """Return VALIDATED | REJECTED. Unknown families/timeframes default to REJECTED."""
    return FAMILY_STATUS.get((setup, direction, timeframe), "REJECTED")

def validated_families() -> list[tuple[str, str, str]]:
    return [key for key, value in FAMILY_STATUS.items() if value == "VALIDATED"]
