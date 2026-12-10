"""TITAN Hunter — true pre-move sniper engine.

Two independent layers (see docs/rebuild/02-architecture_FA.md):

1. ``hunter.premove``  — Pre-Move Prediction: finds symbols where a significant move is
   forming. Internal watchlist only; NEVER emits a trade signal.
2. ``hunter.triggers`` — Immediate Entry Trigger: confirms the move has actually started
   at an executable price. The ONLY source of trade signals.

Design invariants:
- Event-driven, live data (``tick`` / ``provisional`` / ``final`` are explicitly labeled).
- No signal quotas; silence is acceptable. Late signals are forbidden.
- Net RR >= 4 after real costs; stop = real invalidation; target = market structure.
- Every technical decision must serve "catch the move earlier and enter at its start".
"""

__all__: list[str] = []
