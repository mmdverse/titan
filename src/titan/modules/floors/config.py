from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import FloorSettings

FLOOR_TIMEFRAMES = ("1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d")
FLOOR_TYPES = (
    "SWING_LOW",
    "STRUCTURAL_FLOOR",
    "RANGE_FLOOR",
    "ROLLING_FLOOR",
    "NEW_LOW",
    "POTENTIAL_REVERSAL",
)
ALERT_STAGES = (
    "APPROACHING",
    "TOUCHED",
    "PROBABLE_FLOOR",
    "CONFIRMED_REVERSAL",
    "BROKEN",
)
ALERT_STATUSES = ("NEW", "UPDATED", "CONFIRMED", "BROKEN", "EXPIRED", "CLOSED")


@dataclass(frozen=True, slots=True)
class FloorPreset:
    name: str
    min_score: float
    max_distance_percent: float
    min_confirmations: int
    min_alert_interval_seconds: int
    timeframes: tuple[str, ...]
    floor_types: tuple[str, ...]
    stages: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "profile": self.name,
            "min_score": self.min_score,
            "max_distance_percent": self.max_distance_percent,
            "min_confirmations": self.min_confirmations,
            "min_alert_interval_seconds": self.min_alert_interval_seconds,
            "timeframes": list(self.timeframes),
            "floor_types": list(self.floor_types),
            "stages": list(self.stages),
        }


PRESETS: dict[str, FloorPreset] = {
    "SENSITIVE": FloorPreset("SENSITIVE", 40, 2.0, 1, 300, FLOOR_TIMEFRAMES, FLOOR_TYPES, ALERT_STAGES),
    "BALANCED": FloorPreset("BALANCED", 55, 1.0, 2, 900, FLOOR_TIMEFRAMES, FLOOR_TYPES, ALERT_STAGES),
    "STRICT": FloorPreset("STRICT", 70, 0.5, 3, 1800, FLOOR_TIMEFRAMES, FLOOR_TYPES, ALERT_STAGES),
}


def get_preset(name: str) -> FloorPreset:
    try:
        return PRESETS[name.upper()]
    except KeyError as exc:
        raise ValueError(f"unknown floor profile: {name}") from exc


def settings_as_dict(row: FloorSettings) -> dict[str, Any]:
    return {
        "profile": row.profile,
        "min_score": float(row.min_score),
        "max_distance_percent": float(row.max_distance_percent),
        "min_confirmations": row.min_confirmations,
        "min_alert_interval_seconds": row.min_alert_interval_seconds,
        "timeframes": list(row.timeframes or []),
        "floor_types": list(row.floor_types or []),
        "stages": list(row.stages or []),
        "is_active": row.is_active,
        "score_notice": "Scores are analytical and are not calibrated reversal probabilities.",
    }


async def get_floor_settings(session: AsyncSession, *, create: bool = True) -> FloorSettings | None:
    row = await session.scalar(select(FloorSettings).order_by(FloorSettings.id).limit(1))
    if row is None and create:
        preset = PRESETS["BALANCED"]
        row = FloorSettings(
            id=1,
            profile=preset.name,
            min_score=preset.min_score,
            max_distance_percent=preset.max_distance_percent,
            min_confirmations=preset.min_confirmations,
            min_alert_interval_seconds=preset.min_alert_interval_seconds,
            timeframes=list(preset.timeframes),
            floor_types=list(preset.floor_types),
            stages=list(preset.stages),
            is_active=True,
        )
        session.add(row)
        await session.flush()
    return row


__all__ = [
    "ALERT_STAGES",
    "ALERT_STATUSES",
    "FLOOR_TIMEFRAMES",
    "FLOOR_TYPES",
    "PRESETS",
    "FloorPreset",
    "get_floor_settings",
    "get_preset",
    "settings_as_dict",
]
