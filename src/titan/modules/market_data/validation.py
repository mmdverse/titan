from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from statistics import median
from typing import Any

from titan.exchange.toobit.client import INTERVAL_MS
from titan.exchange.toobit.schemas import Candle


@dataclass(frozen=True, slots=True)
class DataIssue:
    code: str
    severity: str
    message: str
    open_time: datetime | None = None


@dataclass(slots=True)
class CandleValidationResult:
    timeframe: str
    input_count: int
    valid_count: int
    duplicate_count: int
    out_of_order_count: int
    invalid_ohlc_count: int
    missing_bar_count: int
    open_candle_count: int
    misaligned_count: int
    abnormal_volume_count: int
    score: float
    status: str
    issues: list[DataIssue] = field(default_factory=list)
    candles: list[Candle] = field(default_factory=list)

    @property
    def is_usable(self) -> bool:
        return self.status in {"PASS", "WARN"} and self.valid_count > 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "timeframe": self.timeframe,
            "input_count": self.input_count,
            "valid_count": self.valid_count,
            "duplicate_count": self.duplicate_count,
            "out_of_order_count": self.out_of_order_count,
            "invalid_ohlc_count": self.invalid_ohlc_count,
            "missing_bar_count": self.missing_bar_count,
            "open_candle_count": self.open_candle_count,
            "misaligned_count": self.misaligned_count,
            "abnormal_volume_count": self.abnormal_volume_count,
            "score": self.score,
            "status": self.status,
            "issues": [
                {
                    "code": issue.code,
                    "severity": issue.severity,
                    "message": issue.message,
                    "open_time": issue.open_time.isoformat() if issue.open_time else None,
                }
                for issue in self.issues[:200]
            ],
        }


def validate_candles(
    candles: list[Candle],
    timeframe: str,
    *,
    now: datetime | None = None,
) -> CandleValidationResult:
    if timeframe not in INTERVAL_MS:
        raise ValueError(f"unsupported timeframe: {timeframe}")
    now = now or datetime.now(tz=UTC)
    issues: list[DataIssue] = []
    if not candles:
        return CandleValidationResult(
            timeframe=timeframe,
            input_count=0,
            valid_count=0,
            duplicate_count=0,
            out_of_order_count=0,
            invalid_ohlc_count=0,
            missing_bar_count=0,
            open_candle_count=0,
            misaligned_count=0,
            abnormal_volume_count=0,
            score=0.0,
            status="FAIL",
            issues=[DataIssue("EMPTY_DATA", "critical", "No candles returned")],
            candles=[],
        )

    out_of_order = sum(
        1
        for previous, current in zip(candles, candles[1:], strict=False)
        if current.open_time < previous.open_time
    )
    if out_of_order:
        issues.append(DataIssue("OUT_OF_ORDER", "warning", f"{out_of_order} candles were out of order"))

    by_time: dict[datetime, Candle] = {}
    duplicates = 0
    for candle in candles:
        if candle.open_time in by_time:
            duplicates += 1
        by_time[candle.open_time] = candle
    if duplicates:
        issues.append(DataIssue("DUPLICATES", "warning", f"{duplicates} duplicate candles removed"))

    ordered = [by_time[key] for key in sorted(by_time)]
    valid: list[Candle] = []
    invalid_ohlc = 0
    open_count = 0
    misaligned = 0
    expected_ms = INTERVAL_MS[timeframe]
    for candle in ordered:
        timestamp_ms = int(candle.open_time.timestamp() * 1000)
        if timestamp_ms % expected_ms != 0:
            misaligned += 1
            issues.append(
                DataIssue("MISALIGNED_TIMESTAMP", "critical", "Open time is not aligned", candle.open_time)
            )
            continue
        prices = (candle.open, candle.high, candle.low, candle.close)
        invalid = (
            any(not value.is_finite() or value <= 0 for value in prices)
            or not candle.volume.is_finite()
            or candle.volume < 0
            or candle.high < candle.low
            or candle.high < max(candle.open, candle.close)
            or candle.low > min(candle.open, candle.close)
            or candle.close_time <= candle.open_time
            or candle.open_time > now
        )
        if invalid:
            invalid_ohlc += 1
            issues.append(
                DataIssue("INVALID_OHLCV", "critical", "OHLCV consistency check failed", candle.open_time)
            )
            continue
        if not candle.is_closed or candle.close_time > now:
            open_count += 1
            continue
        valid.append(candle)

    missing = 0
    for previous, current in zip(valid, valid[1:], strict=False):
        delta_ms = (current.open_time - previous.open_time).total_seconds() * 1000
        if delta_ms > expected_ms:
            count = int(round(delta_ms / expected_ms)) - 1
            missing += max(0, count)
            issues.append(
                DataIssue(
                    "HISTORICAL_GAP",
                    "critical" if count > 2 else "warning",
                    f"{count} candle(s) missing between closed bars",
                    previous.open_time,
                )
            )

    volumes = [float(candle.volume) for candle in valid if candle.volume > 0]
    abnormal = 0
    if len(volumes) >= 20:
        center = median(volumes)
        if center > 0:
            for candle in valid:
                if candle.volume > Decimal(str(center * 100)):
                    abnormal += 1
            if abnormal:
                issues.append(
                    DataIssue("ABNORMAL_VOLUME", "warning", f"{abnormal} extreme volume observations")
                )

    input_count = len(candles)
    score = 100.0
    score -= min(20.0, duplicates * 2.0)
    score -= min(15.0, out_of_order * 2.0)
    score -= min(45.0, invalid_ohlc * 10.0)
    score -= min(30.0, missing * 1.5)
    score -= min(20.0, misaligned * 10.0)
    score -= min(10.0, abnormal * 0.5)
    score = max(0.0, score)

    invalid_ratio = invalid_ohlc / max(1, input_count)
    missing_ratio = missing / max(1, len(valid) + missing)
    if invalid_ratio > 0.001 or missing_ratio > 0.01 or misaligned:
        status = "FAIL"
    elif score < 98 or duplicates or out_of_order or missing or abnormal:
        status = "WARN"
    else:
        status = "PASS"

    return CandleValidationResult(
        timeframe=timeframe,
        input_count=input_count,
        valid_count=len(valid),
        duplicate_count=duplicates,
        out_of_order_count=out_of_order,
        invalid_ohlc_count=invalid_ohlc,
        missing_bar_count=missing,
        open_candle_count=open_count,
        misaligned_count=misaligned,
        abnormal_volume_count=abnormal,
        score=round(score, 4),
        status=status,
        issues=issues,
        candles=valid,
    )


def summarize_stored_window(
    stored_rows: list[tuple[datetime, datetime, Decimal, bool]],
    timeframe: str,
    *,
    reference_candles: list[Candle],
    now: datetime,
) -> CandleValidationResult:
    """Score an already validated persisted window from narrow (time, volume) tuples only.

    Rows in ``market_candles`` are structurally validated before write and deduplicated by
    ``(contract_id, timeframe, open_time)``. Re-reading eight Numeric(38, 18) OHLC/volume columns
    into ORM objects on every minute refresh wastes CPU without changing gap/volume findings.
    ``stored_rows`` must be ascending ``(open_time, close_time, volume, is_closed)`` tuples.
    """
    if timeframe not in INTERVAL_MS:
        raise ValueError(f"unsupported timeframe: {timeframe}")
    if not stored_rows:
        return validate_candles([], timeframe, now=now)

    expected_ms = INTERVAL_MS[timeframe]
    issues: list[DataIssue] = []
    closed_rows = [
        (open_time, volume)
        for open_time, close_time, volume, is_closed in stored_rows
        if is_closed and close_time <= now
    ]
    open_count = len(stored_rows) - len(closed_rows)

    missing = 0
    for (previous_open, _), (current_open, _) in zip(closed_rows, closed_rows[1:], strict=False):
        delta_ms = (current_open - previous_open).total_seconds() * 1000
        if delta_ms > expected_ms:
            count = max(0, int(round(delta_ms / expected_ms)) - 1)
            missing += count
            issues.append(
                DataIssue(
                    "HISTORICAL_GAP",
                    "critical" if count > 2 else "warning",
                    f"{count} candle(s) missing between closed bars",
                    previous_open,
                )
            )

    volumes = [float(volume) for _, volume in closed_rows if volume > 0]
    abnormal = 0
    if len(volumes) >= 20:
        center = median(volumes)
        if center > 0:
            threshold = Decimal(str(center * 100))
            abnormal = sum(1 for _, volume in closed_rows if volume > threshold)
            if abnormal:
                issues.append(
                    DataIssue("ABNORMAL_VOLUME", "warning", f"{abnormal} extreme volume observations")
                )

    valid_count = len(closed_rows)
    score = max(0.0, 100.0 - min(30.0, missing * 1.5) - min(10.0, abnormal * 0.5))
    missing_ratio = missing / max(1, valid_count + missing)
    if missing_ratio > 0.01:
        status = "FAIL"
    elif score < 98 or missing or abnormal:
        status = "WARN"
    else:
        status = "PASS"

    return CandleValidationResult(
        timeframe=timeframe,
        input_count=len(stored_rows),
        valid_count=valid_count,
        duplicate_count=0,
        out_of_order_count=0,
        invalid_ohlc_count=0,
        missing_bar_count=missing,
        open_candle_count=open_count,
        misaligned_count=0,
        abnormal_volume_count=abnormal,
        score=round(score, 4),
        status=status,
        issues=issues,
        candles=reference_candles,
    )
