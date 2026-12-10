"""Live pre-move features from candle/context aggregates (pure).

Semantics follow the P0-3 research (docs/rebuild/03): pre = last 12 closed bars
of the context timeframe (≈60 min at 5m scale), baseline = the 288 bars before
that, volume spikes counted against 2× baseline. ``live_vol_ratio_1m`` adds the
within-bar freshness from the 1-minute trade-flow stream (hunter_tick_stats).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class ContextStats:
    """Server-side aggregates of the baseline window (rows rn 13..300 per contract)."""

    base_vol_mean: float
    high_window: float
    low_window: float
    close_now: float  # latest closed bar
    close_12_back: float
    close_48_back: float


def compute_context_features(
    pre_volumes: Sequence[float],
    stats: ContextStats,
    *,
    price: float | None = None,
    live_vol_ratio_1m: float | None = None,
) -> dict[str, float]:
    """P0-3-parity features for one (symbol, timeframe) context.

    ``pre_volumes`` are the last ≤12 closed bars, newest LAST. ``price`` is the
    freshest trade price when available (else the last closed close is used).
    """
    ref = price if (price and price > 0) else stats.close_now
    if ref <= 0 or stats.base_vol_mean <= 0:
        raise ValueError("non-positive reference or baseline volume")
    vols = list(pre_volumes) or [0.0]
    pre_mean = sum(vols) / len(vols)
    feats: dict[str, float] = {
        "vol_ratio": pre_mean / stats.base_vol_mean,
        "spike_bars": float(sum(1 for v in vols if v >= 2 * stats.base_vol_mean)),
        "dist_low_24h_pct": (ref - stats.low_window) / stats.low_window * 100.0
        if stats.low_window > 0 else 0.0,
        "dist_high_24h_pct": (ref - stats.high_window) / stats.high_window * 100.0
        if stats.high_window > 0 else 0.0,
    }
    if stats.close_12_back > 0:
        feats["trend_12bar_pct"] = (ref / stats.close_12_back - 1.0) * 100.0
    if stats.close_48_back > 0:
        feats["trend_48bar_pct"] = (ref / stats.close_48_back - 1.0) * 100.0
    if live_vol_ratio_1m is not None and live_vol_ratio_1m > 0:
        feats["live_vol_ratio_1m"] = live_vol_ratio_1m
    return feats
