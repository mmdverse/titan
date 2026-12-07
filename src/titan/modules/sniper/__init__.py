"""TITAN Sniper — zero-based trading-intelligence engine (research branch).

Causal, structure-first, RR>=4. Nothing here is wired to live notification
paths until independently validated.
"""

from titan.modules.sniper.structure import (
    StructureState,
    Swing,
    always_in,
    evaluate_structure,
    find_swings,
    range_bounds,
)

__all__ = [
    "StructureState",
    "Swing",
    "always_in",
    "evaluate_structure",
    "find_swings",
    "range_bounds",
]
