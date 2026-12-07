"""Validation verdict registry for Sniper setup families.

A family may reach production dispatch only after passing the full gate battery
(per-family rules -> IS/OOS -> walk-forward folds -> regime slices -> per-contract
dispersion -> parameter sensitivity -> cost model -> baseline comparison ->
ablation). See ``docs/reports/2026-12-07-sniper-backtest_FA.md`` for the evidence.

Status as of 2026-12-07: NO family has passed. Every entry is REJECTED.

This module is the single point where a family becomes dispatchable. Flipping an
entry to VALIDATED requires (a) the evidence to exist and be linked in the report,
and (b) explicit owner approval in writing (AGENTS.md rule: user-facing signal flow
changes need owner sign-off). Do not edit casually.
"""

from __future__ import annotations

FAMILY_STATUS: dict[tuple[str, str], str] = {
    ("BREAKOUT_RETEST", "LONG"): "REJECTED",
    ("BREAKOUT_RETEST", "SHORT"): "REJECTED",
    ("FAILED_BREAKOUT", "LONG"): "REJECTED",
    ("FAILED_BREAKOUT", "SHORT"): "REJECTED",
    ("H2_PULLBACK", "LONG"): "REJECTED",
    ("L2_PULLBACK", "SHORT"): "REJECTED",
}
REJECTION_EVIDENCE = (
    "docs/reports/2026-12-07-sniper-backtest_FA.md "
    "(2026-12-07 folds: edge flips sign by regime; no family passed walk-forward)"
)

def family_verdict(setup: str, direction: str) -> str:
    """Return VALIDATED | REJECTED. Unknown families default to REJECTED."""
    return FAMILY_STATUS.get((setup, direction), "REJECTED")


def validated_families() -> list[tuple[str, str]]:
    return [key for key, value in FAMILY_STATUS.items() if value == "VALIDATED"]
