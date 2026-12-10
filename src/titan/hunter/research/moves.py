"""Reverse research on historical big moves (mission: reverse-research mandate).

For every significant price expansion found in *closed* candles we extract the
pre-move window and compute precursor features (volume, range compression, prior
trend, market location) plus front-loading of the move itself. Comparing event
features against control windows answers "what was observable BEFORE the move" —
the evidence base from which pre-move prediction rules must be derived. Anything
this dataset cannot prove stays unproven (no historical ticks/depth exist).

Pure functions, no I/O — the production runner lives in
``scripts/hunter_big_move_research.py``.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass, field
from statistics import fmean, median
from typing import NamedTuple

PRE_BARS = 12      # pre-move window (12 × 5m = 60 min — the mission's 5–60 min band)
BASE_BARS = 288    # baseline window (24h at 5m scale)
TREND_BARS = (12, 48)  # prior-trend spans in bars (1h / 4h on 5m candles)


class Candle(NamedTuple):
    open_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class MoveEvent:
    direction: str  # "up" | "down"
    threshold_pct: float
    start_ms: int
    start_index: int
    magnitude_pct: float
    reference_price: float
    first_bar_share_pct: float  # share of the whole move captured by bar 1 alone
    features: dict[str, float] = field(default_factory=dict)


def _safe_div(a: float, b: float, default: float = 0.0) -> float:
    return a / b if b else default


def pre_move_features(
    candles: Sequence[Candle],
    i: int,
    *,
    pre_bars: int = PRE_BARS,
    base_bars: int = BASE_BARS,
    trend_bars: Sequence[int] = TREND_BARS,
) -> dict[str, float]:
    """Precursor features observable strictly BEFORE bar ``i`` (no lookahead)."""
    if i < pre_bars + base_bars:
        raise ValueError("not enough history for pre/base windows")
    pre = candles[i - pre_bars : i]
    base = candles[i - pre_bars - base_bars : i - pre_bars]
    ref = candles[i - 1].close
    if ref <= 0:
        raise ValueError("non-positive reference price")

    base_vol = fmean(c.volume for c in base) or 1e-12
    pre_vol = fmean(c.volume for c in pre)
    base_range = fmean((c.high - c.low) / c.close for c in base) or 1e-12
    pre_range = fmean((c.high - c.low) / c.close for c in pre)
    half = max(1, len(pre) // 2)
    first_range = fmean((c.high - c.low) / c.close for c in pre[:half]) or 1e-12
    last_range = fmean((c.high - c.low) / c.close for c in pre[-half:])

    window = list(base) + list(pre)
    high_24h = max(c.high for c in window)
    low_24h = min(c.low for c in window)

    feats: dict[str, float] = {
        "vol_ratio": _safe_div(pre_vol, base_vol),
        "range_ratio": _safe_div(pre_range, base_range),
        "range_shrink": _safe_div(last_range, first_range),
        "vol_spike_bars": float(sum(1 for c in pre if c.volume > 2 * base_vol)),
        "dist_high_24h_pct": _safe_div(ref - high_24h, high_24h) * 100.0,
        "dist_low_24h_pct": _safe_div(ref - low_24h, low_24h) * 100.0,
    }
    for span in trend_bars:
        if i - 1 - span >= 0 and candles[i - 1 - span].close > 0:
            feats[f"trend_{span}bar_pct"] = (ref / candles[i - 1 - span].close - 1.0) * 100.0
    return feats


def detect_big_moves(
    candles: Sequence[Candle],
    *,
    threshold_pct: float,
    lookahead: int = 12,
    pre_bars: int = PRE_BARS,
    base_bars: int = BASE_BARS,
) -> list[MoveEvent]:
    """Find non-overlapping expansions ≥ ``threshold_pct`` within ``lookahead`` bars.

    The reference price is the close just before the move starts. Scanning is
    time-greedy: after an event at bar ``i`` the scan resumes after the move
    window **plus** the pre window, so no event's precursor window contains an
    earlier event's move (precursor purity).
    """
    if threshold_pct <= 0:
        raise ValueError("threshold must be positive")
    events: list[MoveEvent] = []
    context = pre_bars + base_bars
    i = context
    n = len(candles)
    while i <= n - lookahead:
        ref = candles[i - 1].close
        if ref <= 0:
            i += 1
            continue
        window = candles[i : i + lookahead]
        up_exc = (max(c.high for c in window) / ref - 1.0) * 100.0
        dn_exc = (1.0 - min(c.low for c in window) / ref) * 100.0
        best = max(up_exc, dn_exc)
        if best >= threshold_pct:
            direction = "up" if up_exc >= dn_exc else "down"
            # Anchor = first bar clearly leaving the base (20% of threshold distance),
            # so the pre-window covers the real 5–60 min band before the move starts.
            anchor = None
            trigger = 0.2 * threshold_pct
            for k in range(i, i + lookahead):
                dev = (candles[k].close - ref) / ref * 100.0
                if (direction == "up" and dev >= trigger) or (direction == "down" and -dev >= trigger):
                    anchor = k
                    break
            if anchor is None:  # wick-only move: anchor at the extreme bar
                if direction == "up":
                    anchor = i + max(range(lookahead), key=lambda j: candles[i + j].high)
                else:
                    anchor = i + min(range(lookahead), key=lambda j: candles[i + j].low)
            bar = candles[anchor]
            move_dist_pct = abs(bar.close - bar.open) / ref * 100.0
            events.append(
                MoveEvent(
                    direction=direction,
                    threshold_pct=threshold_pct,
                    start_ms=bar.open_ms,
                    start_index=anchor,
                    magnitude_pct=best,
                    reference_price=ref,
                    first_bar_share_pct=_safe_div(move_dist_pct, best) * 100.0,
                    features=pre_move_features(candles, anchor, pre_bars=pre_bars, base_bars=base_bars),
                )
            )
            i = anchor + lookahead + pre_bars  # keep precursor windows pure
        else:
            i += 1
    return events


def sample_control_indices(
    candles: Sequence[Candle],
    events: Sequence[MoveEvent],
    *,
    count_per_event: int,
    pre_bars: int = PRE_BARS,
    base_bars: int = BASE_BARS,
    lookahead: int = 12,
    rng: random.Random,
) -> list[int]:
    """Random pseudo-event bar indices with full context, outside every event's zone."""
    context = pre_bars + base_bars
    n = len(candles)
    banned: list[tuple[int, int]] = []
    for ev in events:
        banned.append((ev.start_index - pre_bars, ev.start_index + lookahead))
    banned.sort()

    def _ok(idx: int) -> bool:
        return all(idx < lo or idx > hi for lo, hi in banned)

    wanted = len(events) * count_per_event
    if wanted <= 0 or n <= context + lookahead:
        return []
    picks: list[int] = []
    attempts = 0
    while len(picks) < wanted and attempts < wanted * 50:
        attempts += 1
        idx = rng.randint(context, n - lookahead - 1)
        if _ok(idx):
            picks.append(idx)
    return picks


FEATURE_NAMES = (
    "vol_ratio",
    "range_ratio",
    "range_shrink",
    "vol_spike_bars",
    "dist_high_24h_pct",
    "dist_low_24h_pct",
)


def summarize_features(
    event_feats: Sequence[dict[str, float]],
    control_feats: Sequence[dict[str, float]],
) -> dict[str, dict[str, float]]:
    """Event-vs-control lift per feature (mean/median) — the research payoff."""
    out: dict[str, dict[str, float]] = {}
    for name in sorted({k for d in list(event_feats) + list(control_feats) for k in d}):
        ev_vals = [d[name] for d in event_feats if name in d]
        ct_vals = [d[name] for d in control_feats if name in d]
        if not ev_vals or not ct_vals:
            continue
        ev_mean, ct_mean = fmean(ev_vals), fmean(ct_vals)
        out[name] = {
            "event_mean": ev_mean,
            "control_mean": ct_mean,
            "lift": _safe_div(ev_mean, ct_mean),
            "event_median": median(ev_vals),
            "control_median": median(ct_vals),
        }
    return out
