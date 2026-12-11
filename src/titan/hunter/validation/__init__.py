"""Validation battery (mission Phase 4): candle replay of the production modules.

Historical ticks/depth do not exist (proven in the audit), so the backtest is a
bar-granularity event replay: decisions at bar close, fills at next bar open,
stop-first on ties, gaps filled at the open, costs at settlement. This is
CONSERVATIVE vs the live tick engine (one-bar latency) and can never invent
tick-level precision it does not have — limitations are stated, never hidden.
"""
