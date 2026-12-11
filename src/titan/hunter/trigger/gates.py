"""Signal-quality gates shared by the live trigger and the validation replay.

Battery forensics (2026-12-11, crash window −40% BTC): high-RR plans and a few
decision times carry the edge — keep only plans with enough structural reward
and skip noise hours/weekdays. Values are settings-driven and OFF/neutral by
default; production policy is applied through the deployment ``.env``.

Time gate semantics: ``weekday`` is 0=Monday … 6=Sunday, UTC, computed from a
Unix-millisecond decision timestamp (the moment the trigger decided).
"""

from __future__ import annotations


def parse_csv_ints(value: str) -> tuple[int, ...]:
    """``"4,23"`` -> ``(4, 23)``; empty/None -> ``()``."""
    out: list[int] = []
    for part in (value or "").split(","):
        part = part.strip()
        if part:
            out.append(int(part))
    return tuple(out)


def passes_time_gate(
    decision_ms: int,
    skip_hours_utc: tuple[int, ...] = (),
    skip_weekdays_utc: tuple[int, ...] = (),
) -> bool:
    """False when the decision falls inside a skipped hour or weekday (UTC)."""
    if not skip_hours_utc and not skip_weekdays_utc:
        return True
    hour = (decision_ms // 3_600_000) % 24
    weekday = ((decision_ms // 86_400_000) + 3) % 7  # 0=Monday
    return hour not in skip_hours_utc and weekday not in skip_weekdays_utc
