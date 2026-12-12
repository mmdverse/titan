"""Production evaluation path for the Sniper engine (OHLCV only, causal).

This module is the research Sniper pipeline wired for live use:

  Market data -> higher-timeframe Always-In gate -> causal structure analysis ->
  setup detection -> validation-registry gate -> finalized signal (or silence).

Rules baked in from the mission:
  * No quotas, no rankings, no top-N selection, no 5-minute windows. A scan emits
    0..N finalized signals; hours or days of silence is correct behavior.
  * Counter-trend entries are blocked by the higher-timeframe structure gate
    (Brooks Always-In: only trade with the HTF always-in direction). For the 1d
    timeframe the gate uses a weekly frame resampled from closed daily bars
    (partial/incomplete weeks excluded, see ``_resample_weekly``).
  * A detected setup whose (setup, direction, timeframe) slice has not passed
    validation emits NOTHING. It is logged (``sniper_candidate_suppressed``) for
    inspectability and discarded; it never reaches persistence, Telegram, or the
    lifecycle. The registry (``validation.py``) currently validates exactly one
    slice: BREAKOUT_RETEST LONG on 1d.
  * Only net RR >= 4 detectors exist; each detector already enforces that.

Dispatch of validated signals goes through the sniper scanner (scanner.py) and the
pipeline (Outbox/retry, Telegram delivery records) unchanged. Validated signals
are persisted and dispatched to Telegram immediately by the scan; non-validated
detections remain fully silent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd

from titan.exchange.toobit.client import INTERVAL_MS
from titan.modules.sniper.setups import (
    detect_breakout_retest,
    detect_failed_breakout,
    detect_h2_pullback,
)
from titan.modules.sniper.structure import evaluate_structure
from titan.modules.sniper.validation import REJECTION_EVIDENCE, family_verdict

logger = logging.getLogger(__name__)

SHORT_TERM_TIMEFRAMES = ("1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d")

# Higher-timeframe gate for the Always-In direction.
HTF_FOR = {
    "1m": "5m",
    "3m": "5m",
    "5m": "15m",
    "15m": "1h",
    "30m": "1h",
    "1h": "4h",
    "4h": "1d",
    "1d": "1w",
}

def _resample_weekly(frame: pd.DataFrame) -> pd.DataFrame:
    """Aggregate closed daily bars into weekly (Sun..Sat) OHLCV bars.

    A weekly bar is included only when ``week_start + 7 days`` is at or before
    the day after the last daily bar in the frame — i.e. the week is fully
    closed and causally known. The current/incomplete week is excluded.
    """
    weekly = (
        frame.resample("W-SUN", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna()
    )
    if weekly.empty:
        return weekly
    last = frame.index[-1]
    return weekly[weekly.index + pd.Timedelta(days=7) <= last + pd.Timedelta(days=1)]


# How long a finalized signal stays actionable before expiry.
EXPIRY_TTL = {
    "1m": timedelta(hours=2),
    "3m": timedelta(hours=2),
    "5m": timedelta(hours=3),
    "15m": timedelta(hours=8),
    "30m": timedelta(hours=12),
    "1h": timedelta(hours=24),
    "4h": timedelta(days=4),
    "1d": timedelta(days=15),
}

_DETECTORS = (
    ("BREAKOUT_RETEST", detect_breakout_retest),
    ("FAILED_BREAKOUT", detect_failed_breakout),
    ("H2_PULLBACK", detect_h2_pullback),
)

# Keys used by service.py to persist a finalized signal; named to match the
# historical SetupCandidate shape so lifecycle/persistence helpers stay shared.
@dataclass(frozen=True, slots=True)
class SniperCandidate:
    setup: str
    direction: str
    timeframe: str
    score: float
    entry_low: float
    entry_high: float
    stop_loss: float
    tp1: float
    tp2: float
    tp3: float
    risk_reward: float
    signal_time: datetime
    expires_at: datetime
    reasons: list[str]
    indicators: dict[str, Any]
    context: dict[str, Any] = field(default_factory=dict)


def evaluate_sniper_candidates(
    frames: dict[str, pd.DataFrame],
    *,
    timeframes: tuple[str, ...],
    now: datetime,
) -> tuple[list[SniperCandidate], list[dict[str, Any]]]:
    """Evaluate the latest closed bar of each timeframe. Pure and causal.

    Returns (finalized_candidates, suppressed). Suppressed entries document why a
    detected setup was not dispatched (gate failure or validation rejection).
    """
    frames = dict(frames)
    if "1d" in timeframes and "1w" not in frames and frames.get("1d") is not None:
        weekly = _resample_weekly(frames["1d"])
        if len(weekly) >= 10:
            frames["1w"] = weekly
    states_by_tf = {
        tf: evaluate_structure(frame, k=2)
        for tf, frame in frames.items()
        if frame is not None and len(frame) >= 30
    }
    candidates: list[SniperCandidate] = []
    suppressed: list[dict[str, Any]] = []
    for timeframe in timeframes:
        frame = frames.get(timeframe)
        emit_state = states_by_tf.get(timeframe)
        if frame is None or emit_state is None:
            suppressed.append({"timeframe": timeframe, "reason": "FRAME_UNAVAILABLE"})
            continue
        context_tf = HTF_FOR.get(timeframe)
        ctx_state = states_by_tf.get(context_tf) if context_tf else None
        if ctx_state is None:
            suppressed.append(
                {"timeframe": timeframe, "reason": "HTF_FRAME_UNAVAILABLE", "context_tf": context_tf}
            )
            continue
        htf_trend = ctx_state[-1].trend
        if htf_trend == "RANGE":
            suppressed.append(
                {"timeframe": timeframe, "reason": "HTF_RANGE_NO_TRADE", "context_tf": context_tf}
            )
            continue
        direction = "LONG" if htf_trend == "UP" else "SHORT"
        index = len(frame) - 1
        signal_bar = frame.index[index]
        if signal_bar.tzinfo is None:
            signal_bar = signal_bar.tz_localize(UTC)
        signal_time = (signal_bar + timedelta(milliseconds=INTERVAL_MS[timeframe])).to_pydatetime()
        for setup_name, detector in _DETECTORS:
            try:
                sig = detector(frame, emit_state, index, direction=direction)
            except Exception as exc:  # detector bug must never abort the whole scan
                logger.exception("sniper detector %s failed on %s", setup_name, timeframe)
                suppressed.append(
                    {"timeframe": timeframe, "setup": setup_name, "reason": f"DETECTOR_ERROR:{exc}"[:200]}
                )
                continue
            if sig is None:
                continue
            verdict = family_verdict(sig.setup, sig.direction, timeframe)
            if verdict != "VALIDATED":
                suppressed.append(
                    {
                        "timeframe": timeframe,
                        "setup": sig.setup,
                        "direction": sig.direction,
                        "reason": "NOT_VALIDATED",
                        "evidence": REJECTION_EVIDENCE,
                        "net_rr": float(sig.net_rr),
                    }
                )
                logger.info(
                    "sniper_candidate_suppressed",
                    extra={
                        "timeframe": timeframe,
                        "setup": sig.setup,
                        "direction": sig.direction,
                        "net_rr": float(sig.net_rr),
                    },
                )
                continue
            entry = float(sig.entry_stop)
            stop = float(sig.stop_loss)
            target = float(sig.target)
            candidates.append(
                SniperCandidate(
                    setup=sig.setup,
                    direction=sig.direction,
                    timeframe=timeframe,
                    score=float(sig.net_rr),  # only meaningful score the Sniper engine emits
                    entry_low=entry,
                    entry_high=entry,
                    stop_loss=stop,
                    tp1=target,
                    tp2=target,
                    tp3=target,
                    risk_reward=float(sig.net_rr),
                    signal_time=signal_time,
                    expires_at=signal_time + EXPIRY_TTL.get(timeframe, timedelta(hours=24)),
                    reasons=list(sig.reasons) + [f"HTF_{context_tf}_{htf_trend}_ALIGNED"],
                    indicators={
                        "engine": "sniper",
                        "net_rr": float(sig.net_rr),
                        "htf_timeframe": context_tf,
                        "htf_trend": htf_trend,
                        "structure_trend": emit_state[index].trend,
                    },
                    context={
                        "engine": "sniper",
                        "sniper_setup": sig.setup,
                        "validation_verdict": verdict,
                        "htf_timeframe": context_tf,
                        "htf_trend": htf_trend,
                    },
                )
            )
    return candidates, suppressed
