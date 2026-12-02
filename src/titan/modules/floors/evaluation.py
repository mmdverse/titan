"""Historical floor-alert evaluation with strict separation of detection and outcomes."""

from __future__ import annotations

from datetime import UTC, datetime
from statistics import mean, median
from typing import Any

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import Contract, FloorEvaluationRun
from titan.modules.floors.config import PRESETS, FloorPreset
from titan.modules.floors.engine import decide_stage, detect_floor_candidates
from titan.modules.floors.service import fingerprint_frame


def _metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {
            "samples": 0,
            "touch_rate_percent": None,
            "reversal_rate_percent": None,
            "false_break_rate_percent": None,
            "breakdown_followthrough_percent": None,
            "average_return_percent": None,
            "median_return_percent": None,
            "average_mfe_percent": None,
            "average_mae_percent": None,
        }
    returns = [float(row["return_percent"]) for row in records]
    return {
        "samples": len(records),
        "touch_rate_percent": round(100 * mean(row["touched"] for row in records), 3),
        "reversal_rate_percent": round(100 * mean(row["reversed"] for row in records), 3),
        "false_break_rate_percent": round(100 * mean(row["broken"] for row in records), 3),
        "breakdown_followthrough_percent": round(100 * mean(row["return_percent"] < 0 for row in records), 3),
        "average_return_percent": round(mean(returns), 4),
        "median_return_percent": round(median(returns), 4),
        "average_mfe_percent": round(mean(float(row["mfe_percent"]) for row in records), 4),
        "average_mae_percent": round(mean(float(row["mae_percent"]) for row in records), 4),
    }


def evaluate_floor_history(
    frame: pd.DataFrame,
    timeframe: str,
    *,
    horizon_bars: int = 12,
    evaluation_bars: int = 180,
    step: int = 3,
    preset: FloorPreset | None = None,
) -> dict[str, Any]:
    """Replay detection on truncated prefixes and measure only subsequent outcomes.

    Samples are deliberately non-overlapping per stage/floor zone.  MFE and MAE are both
    reported because their ordering inside a future candle is unknowable from OHLC alone.
    """
    if horizon_bars < 1 or step < 1:
        raise ValueError("horizon_bars and step must be positive")
    if len(frame) < 100 + horizon_bars:
        return {"samples": 0, "by_stage": {}, "reason": "INSUFFICIENT_HISTORY"}
    preset = preset or PRESETS["BALANCED"]
    start = max(80, len(frame) - horizon_bars - evaluation_bars)
    last_sample: dict[tuple[str, str, float], int] = {}
    records: list[dict[str, Any]] = []
    for position in range(start, len(frame) - horizon_bars, step):
        prefix = frame.iloc[: position + 1]
        candidates = detect_floor_candidates(prefix, timeframe, data_quality=100)
        future = frame.iloc[position + 1 : position + 1 + horizon_bars]
        if future.empty:
            continue
        entry = float(frame["close"].iloc[position])
        future_high = float(future["high"].max())
        future_low = float(future["low"].min())
        future_close = float(future["close"].iloc[-1])
        for candidate in candidates:
            if candidate.score < preset.min_score:
                continue
            if candidate.floor_type not in preset.floor_types:
                continue
            decision = decide_stage(
                prefix,
                price_low=candidate.price_low,
                price_high=candidate.price_high,
                max_distance_percent=preset.max_distance_percent,
            )
            if decision is None or decision.stage not in preset.stages:
                continue
            if decision.stage == "APPROACHING" and decision.distance_percent > preset.max_distance_percent:
                continue
            key = (decision.stage, candidate.floor_type, round(candidate.price_low, 8))
            if position - last_sample.get(key, -10_000) < horizon_bars:
                continue
            last_sample[key] = position
            atr_value = float(candidate.details.get("atr") or 0)
            touched = future_low <= candidate.price_high
            broken = future_low < candidate.price_low - atr_value * 0.1
            mfe = (future_high - entry) / entry * 100
            mae = (future_low - entry) / entry * 100
            result = (future_close - entry) / entry * 100
            records.append(
                {
                    "position": position,
                    "time": prefix.index[-1].isoformat(),
                    "stage": decision.stage,
                    "floor_type": candidate.floor_type,
                    "score": candidate.score,
                    "distance_percent": decision.distance_percent,
                    "floor_low": candidate.price_low,
                    "floor_high": candidate.price_high,
                    "entry": entry,
                    "touched": bool(touched),
                    "broken": bool(broken),
                    "reversed": bool(result > 0 and mfe >= 1),
                    "return_percent": result,
                    "mfe_percent": mfe,
                    "mae_percent": mae,
                }
            )
    stages = sorted({record["stage"] for record in records})
    floor_types = sorted({record["floor_type"] for record in records})
    return {
        "method": "truncated-prefix causal replay; future bars used only for outcomes",
        "timeframe": timeframe,
        "horizon_bars": horizon_bars,
        "evaluation_bars": evaluation_bars,
        "step": step,
        "preset": preset.name,
        "samples": len(records),
        "by_stage": {stage: _metrics([row for row in records if row["stage"] == stage]) for stage in stages},
        "by_floor_type": {
            floor_type: _metrics([row for row in records if row["floor_type"] == floor_type])
            for floor_type in floor_types
        },
        "overall": _metrics(records),
        "limitations": [
            "MFE/MAE ordering within a candle is unknowable from OHLC",
            "Historical replay does not reconstruct historical cross-timeframe cluster membership",
            "Scores remain uncalibrated and must not be interpreted as probabilities",
        ],
    }


async def evaluate_and_persist(
    session: AsyncSession,
    contract: Contract,
    frame: pd.DataFrame,
    timeframe: str,
    *,
    horizon_bars: int = 12,
    evaluation_bars: int = 180,
    preset: FloorPreset | None = None,
    now: datetime | None = None,
) -> FloorEvaluationRun:
    now = now or datetime.now(tz=UTC)
    metrics = evaluate_floor_history(
        frame,
        timeframe,
        horizon_bars=horizon_bars,
        evaluation_bars=evaluation_bars,
        preset=preset,
    )
    row = FloorEvaluationRun(
        symbol=contract.symbol,
        timeframe=timeframe,
        horizon_bars=horizon_bars,
        started_at=now,
        finished_at=datetime.now(tz=UTC),
        metrics=metrics,
        data_fingerprint=fingerprint_frame(frame),
    )
    session.add(row)
    await session.flush()
    return row


__all__ = ["evaluate_and_persist", "evaluate_floor_history"]
