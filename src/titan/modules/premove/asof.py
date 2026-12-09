"""Point-in-time market observations for research; no execution assumptions.

Event and receipt times are both required: exchange data cannot be used before
it reached the collector. Identity matching is exact; callers must normalize and
verify mappings independently. Values are not verified executable quotes.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class Observation:
    venue: str
    instrument: str
    event_time: datetime
    received_at: datetime
    value: float


def _aware(t: datetime) -> bool:
    return t.tzinfo is not None and t.utcoffset() is not None


def latest_asof(
    observations: list[Observation],
    *,
    venue: str,
    instrument: str,
    decision_time: datetime,
    max_age: timedelta,
) -> Observation | None:
    """Return latest usable observation, or None; never substitute a future record.

    All clocks must be synchronized upstream. A negative receive delay or a
    future event is quarantined, not silently corrected. max_age is measured
    from exchange event time, not merely from when a delayed packet arrived.
    """
    if not _aware(decision_time) or max_age < timedelta(0):
        raise ValueError("timezone-aware decision and nonnegative max_age required")
    if not venue or not instrument:
        raise ValueError("exact venue and instrument identity required")
    eligible = []
    for obs in observations:
        if obs.venue != venue or obs.instrument != instrument:
            continue
        if not _aware(obs.event_time) or not _aware(obs.received_at):
            continue
        if not math.isfinite(obs.value) or obs.value <= 0:
            continue
        if obs.event_time > obs.received_at or obs.received_at > decision_time:
            continue
        if decision_time - obs.event_time > max_age:
            continue
        eligible.append(obs)
    return max(eligible, key=lambda obs: (obs.event_time, obs.received_at), default=None)
