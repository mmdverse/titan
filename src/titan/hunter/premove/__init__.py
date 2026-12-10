"""Pre-move prediction layer (mission layer 1): internal watchlist only.

Turns the P0-3 research rules into live features and watchlist assessments.
Everything here is shadow/DB-only: a watchlist entry is NEVER a trade signal and
never reaches Telegram. Pure functions, no I/O.
"""
