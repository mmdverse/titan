"""Live entry-quality measurement (mission section 11) — forward, per signal.

Records what actually happened at/after entry: milestone prices (+5s..+5m),
direction-aware MFE/MAE, initial adverse excursion, and time-to-first favorable /
adverse move. All values are measured from the live feed — never simulated, never
interpolated: a missing milestone stays ``None`` (no fabricated data).

The goal the analytics layer will answer with these records: minimize MAE and
maximize the favorable move immediately after entry — and detect late signals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

Direction = Literal["LONG", "SHORT"]

DEFAULT_MILESTONE_SECONDS: tuple[int, ...] = (5, 15, 30, 60, 180, 300)
DEFAULT_WINDOW_SECONDS = 300


@dataclass(frozen=True, slots=True)
class EntryQualityRecord:
    signal_id: str
    symbol: str
    direction: Direction
    decided_at: datetime
    reference_entry: Decimal
    price_at_detection: Decimal | None
    price_at_finalization: Decimal | None
    milestones: dict[str, Decimal | None]  # "5s", "15s", ... -> first price at/after milestone
    mfe_pct: float  # max favorable excursion (%) vs reference_entry
    mae_pct: float  # max adverse excursion (%) vs reference_entry
    initial_adverse_pct: float  # adverse excursion before the first favorable sample
    first_favorable_ms: int | None
    first_adverse_ms: int | None
    observed_ms: int  # last sample time - decided_at
    sample_count: int

    def as_dict(self) -> dict[str, object]:
        return {
            "signal_id": self.signal_id,
            "symbol": self.symbol,
            "direction": self.direction,
            "decided_at": self.decided_at.isoformat(),
            "reference_entry": str(self.reference_entry),
            "price_at_detection": str(self.price_at_detection) if self.price_at_detection else None,
            "price_at_finalization": (
                str(self.price_at_finalization) if self.price_at_finalization else None
            ),
            "milestones": {k: (str(v) if v is not None else None) for k, v in self.milestones.items()},
            "mfe_pct": self.mfe_pct,
            "mae_pct": self.mae_pct,
            "initial_adverse_pct": self.initial_adverse_pct,
            "first_favorable_ms": self.first_favorable_ms,
            "first_adverse_ms": self.first_adverse_ms,
            "observed_ms": self.observed_ms,
            "sample_count": self.sample_count,
        }


@dataclass(slots=True)
class _Tracker:
    signal_id: str
    symbol: str
    direction: Direction
    decided_at: datetime
    reference_entry: Decimal
    price_at_detection: Decimal | None
    price_at_finalization: Decimal | None
    milestone_ts: dict[str, datetime]
    milestones: dict[str, Decimal | None] = field(default_factory=dict)
    mfe_pct: float = 0.0
    mae_pct: float = 0.0
    max_adverse_before_favorable: float = 0.0
    seen_favorable: bool = False
    first_favorable_ms: int | None = None
    first_adverse_ms: int | None = None
    last_ms: int = 0
    samples: int = 0

    def __post_init__(self) -> None:
        for key in self.milestone_ts:
            self.milestones[key] = None

    def _excursions(self, price: Decimal) -> tuple[float, float]:
        """Return (favorable_pct, adverse_pct) for this direction vs reference entry."""
        entry = float(self.reference_entry)
        if entry <= 0:
            return 0.0, 0.0
        delta_pct = (float(price) - entry) / entry * 100.0
        if self.direction == "LONG":
            favorable, adverse = delta_pct, -delta_pct
        else:
            favorable, adverse = -delta_pct, delta_pct
        return max(favorable, 0.0), max(adverse, 0.0)

    def on_price(self, ts: datetime, price: Decimal) -> None:
        ms = int((ts - self.decided_at).total_seconds() * 1000)
        if ms < 0:
            return  # pre-decision sample: ignore (no lookahead)
        self.last_ms = ms
        self.samples += 1
        for key, milestone_ts in self.milestone_ts.items():
            if self.milestones[key] is None and ts >= milestone_ts:
                self.milestones[key] = price
        favorable, adverse = self._excursions(price)
        if favorable > self.mfe_pct:
            self.mfe_pct = favorable
        if adverse > self.mae_pct:
            self.mae_pct = adverse
        if favorable > 0 and not self.seen_favorable:
            self.seen_favorable = True
            self.first_favorable_ms = ms
        if adverse > 0 and self.first_adverse_ms is None:
            self.first_adverse_ms = ms
        if not self.seen_favorable and adverse > self.max_adverse_before_favorable:
            self.max_adverse_before_favorable = adverse

    def build(self) -> EntryQualityRecord:
        initial_adverse = self.max_adverse_before_favorable
        return EntryQualityRecord(
            signal_id=self.signal_id,
            symbol=self.symbol,
            direction=self.direction,
            decided_at=self.decided_at,
            reference_entry=self.reference_entry,
            price_at_detection=self.price_at_detection,
            price_at_finalization=self.price_at_finalization,
            milestones=dict(self.milestones),
            mfe_pct=self.mfe_pct,
            mae_pct=self.mae_pct,
            initial_adverse_pct=initial_adverse,
            first_favorable_ms=self.first_favorable_ms,
            first_adverse_ms=self.first_adverse_ms,
            observed_ms=self.last_ms,
            sample_count=self.samples,
        )


class EntryQualityRecorder:
    """Tracks many in-flight signals; routes last prices to the right trackers."""

    def __init__(
        self,
        *,
        window_seconds: int = DEFAULT_WINDOW_SECONDS,
        milestone_seconds: tuple[int, ...] = DEFAULT_MILESTONE_SECONDS,
    ) -> None:
        self.window = timedelta(seconds=window_seconds)
        self.milestone_seconds = tuple(sorted(milestone_seconds))
        self._trackers: dict[str, _Tracker] = {}
        self._by_symbol: dict[str, list[str]] = {}
        self._completed: list[EntryQualityRecord] = []

    def register(
        self,
        signal_id: str,
        symbol: str,
        direction: Direction,
        decided_at: datetime,
        reference_entry: Decimal,
        *,
        price_at_detection: Decimal | None = None,
        price_at_finalization: Decimal | None = None,
    ) -> None:
        if signal_id in self._trackers:
            raise ValueError(f"signal already tracked: {signal_id}")
        tracker = _Tracker(
            signal_id=signal_id,
            symbol=symbol,
            direction=direction,
            decided_at=decided_at,
            reference_entry=reference_entry,
            price_at_detection=price_at_detection,
            price_at_finalization=price_at_finalization,
            milestone_ts={
                f"{s}s": decided_at + timedelta(seconds=s) for s in self.milestone_seconds
            },
        )
        self._trackers[signal_id] = tracker
        self._by_symbol.setdefault(symbol, []).append(signal_id)

    def on_price(self, symbol: str, ts: datetime, price: Decimal) -> None:
        for signal_id in self._by_symbol.get(symbol, ()):
            tracker = self._trackers.get(signal_id)
            if tracker is not None:
                tracker.on_price(ts, price)

    def due(self, now: datetime) -> list[str]:
        """Signal ids whose observation window has elapsed and can be finalized."""
        return [
            signal_id
            for signal_id, tracker in self._trackers.items()
            if now >= tracker.decided_at + self.window
        ]

    def finalize(self, signal_id: str) -> EntryQualityRecord | None:
        tracker = self._trackers.pop(signal_id, None)
        if tracker is None:
            return None
        ids = self._by_symbol.get(tracker.symbol)
        if ids and signal_id in ids:
            ids.remove(signal_id)
            if not ids:
                self._by_symbol.pop(tracker.symbol, None)
        record = tracker.build()
        self._completed.append(record)
        return record

    @property
    def active_count(self) -> int:
        return len(self._trackers)

    def completed_records(self) -> list[EntryQualityRecord]:
        return list(self._completed)
