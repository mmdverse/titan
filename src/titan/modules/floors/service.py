from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import (
    Contract,
    FloorAlert,
    FloorAlertEvent,
    FloorLevel,
    FloorSettings,
)
from titan.db.session import Database
from titan.exchange.toobit.client import INTERVAL_MS, ToobitPublicClient
from titan.modules.floors.config import (
    FLOOR_TIMEFRAMES,
    FloorPreset,
    get_floor_settings,
)
from titan.modules.floors.engine import FloorCandidate, decide_stage, detect_floor_candidates
from titan.modules.market_data.collector import (
    candles_to_frame,
    recent_candles,
    sync_candles,
)
from titan.modules.market_data.validation import validate_candles


def _decimal(value: Any) -> Decimal:
    return Decimal(str(round(float(value), 12)))


def _safe_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _safe_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_json(item) for item in value]
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if isinstance(value, (pd.Timestamp,)):
        return value.isoformat()
    if hasattr(value, "item"):
        try:
            return value.item()
        except (ValueError, TypeError):
            pass
    return value


def _identity(contract_id: int, timeframe: str, candidate: FloorCandidate) -> str:
    price = format(candidate.price_low, ".12g")
    origin = candidate.origin_time.isoformat()
    return f"{contract_id}:{timeframe}:{candidate.floor_type}:{origin}:{price}"


def _frame_is_stale(frame: pd.DataFrame, timeframe: str, now: datetime) -> bool:
    if frame.empty:
        return True
    last_open = frame.index[-1]
    if isinstance(last_open, pd.Timestamp):
        last_open = last_open.to_pydatetime()
    if last_open.tzinfo is None:
        last_open = last_open.replace(tzinfo=UTC)
    last_close = last_open + timedelta(milliseconds=INTERVAL_MS[timeframe])
    allowed = max(timedelta(minutes=5), timedelta(milliseconds=INTERVAL_MS[timeframe] * 3))
    return now - last_close > allowed


async def load_validated_frame(
    session: AsyncSession,
    contract: Contract,
    timeframe: str,
    *,
    now: datetime,
    limit: int = 500,
    min_bars: int = 80,
) -> tuple[pd.DataFrame | None, dict[str, Any]]:
    candles = await recent_candles(session, contract.id, timeframe, limit=limit, closed_only=True)
    validation = validate_candles(candles, timeframe, now=now)
    health = {
        "timeframe": timeframe,
        "status": validation.status,
        "score": validation.score,
        "bars": validation.valid_count,
        "missing": validation.missing_bar_count,
        "issues": [issue.code for issue in validation.issues[:20]],
    }
    if not validation.is_usable or validation.valid_count < min_bars:
        health["usable"] = False
        health["reason"] = "INSUFFICIENT_OR_INVALID_CLOSED_CANDLES"
        return None, health
    frame = candles_to_frame(validation.candles)
    if _frame_is_stale(frame, timeframe, now):
        health["usable"] = False
        health["reason"] = "STALE_CLOSED_CANDLES"
        return None, health
    health["usable"] = True
    health["last_open_time"] = frame.index[-1].isoformat()
    health["stale"] = False
    return frame, health


async def _upsert_levels(
    session: AsyncSession,
    contract: Contract,
    timeframe: str,
    candidates: list[FloorCandidate],
    *,
    now: datetime,
) -> dict[str, int]:
    existing_rows = (
        await session.scalars(
            select(FloorLevel).where(
                FloorLevel.contract_id == contract.id,
                FloorLevel.timeframe == timeframe,
            )
        )
    ).all()
    # Include inactive history: identity_key is unique, and a broken/expired floor may be
    # detected again.  Reusing its row avoids a unique-key crash and preserves its history.
    existing = {row.identity_key: row for row in existing_rows}
    seen: set[str] = set()
    created = updated = 0
    expires_delta = max(timedelta(days=7), timedelta(milliseconds=INTERVAL_MS[timeframe] * 500))
    for candidate in candidates:
        key = _identity(contract.id, timeframe, candidate)
        seen.add(key)
        row = existing.get(key)
        if row is None:
            row = FloorLevel(
                identity_key=key,
                contract_id=contract.id,
                timeframe=timeframe,
                floor_type=candidate.floor_type,
                status="ACTIVE",
                price_low=_decimal(candidate.price_low),
                price_high=_decimal(candidate.price_high),
                reference_price=_decimal(candidate.reference_price),
                strength_score=_decimal(candidate.score),
                components=_safe_json(candidate.components),
                touches=candidate.touches,
                reaction_percent=_decimal(candidate.reaction_percent),
                origin_time=candidate.origin_time,
                confirmed_at=candidate.confirmed_at,
                first_seen_at=now,
                last_seen_at=now,
                expires_at=now + expires_delta,
                is_active=True,
                details=_safe_json({**candidate.details, "reasons": candidate.reasons}),
            )
            session.add(row)
            existing[key] = row
            created += 1
        else:
            # The zone and first causal confirmation are immutable once observed.  Scores and
            # touch statistics may evolve, but historical floor boundaries never repaint.
            row.is_active = True
            row.strength_score = _decimal(candidate.score)
            row.components = _safe_json(candidate.components)
            row.touches = candidate.touches
            row.reaction_percent = _decimal(candidate.reaction_percent)
            row.last_seen_at = now
            row.expires_at = now + expires_delta
            row.status = "ACTIVE"
            original_details = dict(row.details or {})
            original_details.update(
                _safe_json(
                    {
                        "current_atr": candidate.details.get("atr"),
                        "relative_volume": candidate.details.get("relative_volume"),
                        "rsi": candidate.details.get("rsi"),
                        "close_location": candidate.details.get("close_location"),
                        "reasons": candidate.reasons,
                    }
                )
            )
            row.details = original_details
            updated += 1
    expired = 0
    for key, row in existing.items():
        if not row.is_active:
            continue
        if key not in seen and row.expires_at is not None:
            expires = row.expires_at
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            if expires <= now:
                row.is_active = False
                row.status = "EXPIRED"
                expired += 1
    await session.flush()
    return {"created": created, "updated": updated, "expired": expired, "seen": len(seen)}


def _zones_touch(a: FloorLevel, b: FloorLevel) -> bool:
    a_low, a_high = float(a.price_low), float(a.price_high)
    b_low, b_high = float(b.price_low), float(b.price_high)
    a_atr = float((a.details or {}).get("atr") or 0)
    b_atr = float((b.details or {}).get("atr") or 0)
    tolerance = max(a_atr * 0.25, b_atr * 0.25, float(a.reference_price) * 0.0005)
    return min(a_high, b_high) - max(a_low, b_low) >= -tolerance


def _zone_touches_cluster(row: FloorLevel, cluster: list[FloorLevel]) -> bool:
    """Require a common overlap, not a transitive chain of pairwise touches.

    Pairwise-only clustering can merge a whole wide price range into one "confluence"
    cluster (A touches B, B touches C, therefore A/B/C).  Intersecting the complete
    cluster keeps the confluence region economically meaningful.
    """
    common_low = max(float(row.price_low), *(float(item.price_low) for item in cluster))
    common_high = min(float(row.price_high), *(float(item.price_high) for item in cluster))
    row_atr = float((row.details or {}).get("atr") or 0)
    cluster_atr = max(float((item.details or {}).get("atr") or 0) for item in cluster)
    tolerance = max(row_atr * 0.25, cluster_atr * 0.25, float(row.reference_price) * 0.0005)
    return common_high - common_low >= -tolerance


async def cluster_contract_levels(session: AsyncSession, contract: Contract) -> dict[str, Any]:
    """Cluster overlapping floor zones across timeframes and expose confluence factors."""
    rows = (
        await session.scalars(
            select(FloorLevel)
            .where(
                FloorLevel.contract_id == contract.id,
                FloorLevel.is_active.is_(True),
            )
            .order_by(FloorLevel.reference_price)
        )
    ).all()
    clusters: list[list[FloorLevel]] = []
    for row in rows:
        placed = False
        for cluster in clusters:
            if _zone_touches_cluster(row, cluster):
                cluster.append(row)
                placed = True
                break
        if not placed:
            clusters.append([row])
    multi_timeframe = 0
    for cluster in clusters:
        timeframes = sorted({row.timeframe for row in cluster})
        if len(timeframes) > 1:
            multi_timeframe += 1
        low = min(float(row.price_low) for row in cluster)
        high = max(float(row.price_high) for row in cluster)
        cluster_id = f"cluster:{contract.id}:{min(row.id or 0 for row in cluster)}"
        confluence = min(1.0, 0.2 + 0.2 * len(timeframes))
        for row in cluster:
            components = dict(row.components or {})
            components["confluence"] = {
                "value": len(timeframes),
                "factor": confluence,
                "points": round(15 * confluence, 4),
                "max_points": 15.0,
                "explanation": f"Floor confluence across {', '.join(timeframes)}",
            }
            row.components = components
            row.strength_score = _decimal(
                min(100.0, sum(float(item.get("points", 0)) for item in components.values()))
            )
            row.details = _safe_json(
                {
                    **(row.details or {}),
                    "cluster_id": cluster_id,
                    "cluster_timeframes": timeframes,
                    "cluster_size": len(cluster),
                    "cluster_low": low,
                    "cluster_high": high,
                }
            )
    await session.flush()
    return {
        "active_levels": len(rows),
        "clusters": len(clusters),
        "multi_timeframe_clusters": multi_timeframe,
    }


async def expire_floor_alerts(session: AsyncSession, *, now: datetime) -> int:
    """Expire stale active alerts and preserve an immutable lifecycle event."""
    rows = (
        await session.scalars(
            select(FloorAlert).where(
                FloorAlert.status.in_(["NEW", "UPDATED", "CONFIRMED"]),
                FloorAlert.expires_at.is_not(None),
                FloorAlert.expires_at <= now,
            )
        )
    ).all()
    for alert in rows:
        alert.status = "EXPIRED"
        alert.last_updated_at = now
        session.add(
            FloorAlertEvent(
                alert_id=alert.id,
                event_type="EXPIRED",
                event_time=now,
                price=alert.price,
                score=alert.score,
                details={"stage": alert.stage, "reason": "Alert validity window elapsed"},
            )
        )
    if rows:
        await session.flush()
    return len(rows)


async def _alert_for_level(
    session: AsyncSession,
    contract: Contract,
    level: FloorLevel,
    frame: pd.DataFrame,
    settings_row: FloorSettings,
    *,
    now: datetime,
) -> tuple[FloorAlert | None, bool]:
    decision = decide_stage(
        frame,
        price_low=float(level.price_low),
        price_high=float(level.price_high),
        max_distance_percent=float(settings_row.max_distance_percent),
    )
    dedupe_key = f"floor-level:{level.id}"
    alert = await session.scalar(select(FloorAlert).where(FloorAlert.dedupe_key == dedupe_key))

    # A breakdown is a risk event for an already tracked floor.  It must update the existing
    # alert even when the floor's score has since fallen below the notification threshold.
    if decision is not None and decision.stage == "BROKEN":
        level.status = "BROKEN"
        level.is_active = False
        if alert is None or alert.status in {"CLOSED", "EXPIRED"}:
            return alert, False
        previous_stage = alert.stage
        alert.stage = "BROKEN"
        alert.status = "BROKEN"
        alert.price = _decimal(frame["close"].iloc[-1])
        alert.distance_percent = _decimal(decision.distance_percent)
        alert.score = level.strength_score
        alert.reasons = list(decision.reasons) + list((level.details or {}).get("reasons") or [])
        alert.last_updated_at = now
        alert.details = _safe_json(
            {
                **(alert.details or {}),
                "previous_stage": previous_stage,
                "stage_changed_at": now,
                "last_closed_candle": frame.index[-1],
                "not_a_buy_signal": True,
            }
        )
        session.add(
            FloorAlertEvent(
                alert_id=alert.id,
                event_type="STAGE_CHANGED" if previous_stage != "BROKEN" else "BROKEN_RECONFIRMED",
                event_time=now,
                price=alert.price,
                score=alert.score,
                details={"stage": "BROKEN", "reasons": decision.reasons},
            )
        )
        await session.flush()
        return alert, previous_stage != "BROKEN"

    if decision is None or decision.stage not in set(settings_row.stages or []):
        return alert, False
    if level.floor_type not in set(settings_row.floor_types or []):
        return alert, False
    score = float(level.strength_score)
    if score < float(settings_row.min_score):
        return alert, False
    if decision.stage == "APPROACHING" and decision.distance_percent > float(
        settings_row.max_distance_percent
    ):
        return alert, False
    confirming = list((level.details or {}).get("cluster_timeframes") or [level.timeframe])
    if len(confirming) < settings_row.min_confirmations:
        return alert, False

    reactivated = alert is not None and alert.status in {"EXPIRED", "CLOSED"}
    status = (
        "CONFIRMED"
        if decision.stage == "CONFIRMED_REVERSAL"
        else "NEW"
        if alert is None or reactivated
        else "UPDATED"
    )
    reasons = list(decision.reasons) + list((level.details or {}).get("reasons") or [])
    values = {
        "contract_id": contract.id,
        "floor_level_id": level.id,
        "timeframe": level.timeframe,
        "floor_type": level.floor_type,
        "stage": decision.stage,
        "status": status,
        "score": _decimal(score),
        "price": _decimal(frame["close"].iloc[-1]),
        "floor_low": level.price_low,
        "floor_high": level.price_high,
        "distance_percent": _decimal(decision.distance_percent),
        "touches": level.touches,
        "reaction_percent": level.reaction_percent,
        "volume_state": (
            "ELEVATED" if float((level.details or {}).get("relative_volume") or 0) >= 1.5 else "NORMAL"
        ),
        "momentum_state": (
            "BULLISH_REJECTION" if decision.stage in {"PROBABLE_FLOOR", "CONFIRMED_REVERSAL"} else "NEUTRAL"
        ),
        "confirming_timeframes": confirming,
        "reasons": reasons,
        "details": _safe_json(
            {
                "cluster_id": (level.details or {}).get("cluster_id"),
                "score_components": level.components,
                "calibration": "UNcalibrated analytical score",
                "causal_confirmed_at": level.confirmed_at,
                "last_closed_candle": frame.index[-1],
                "not_a_buy_signal": True,
            }
        ),
        "last_updated_at": now,
        "expires_at": now
        + max(timedelta(hours=6), timedelta(milliseconds=INTERVAL_MS[level.timeframe] * 30)),
    }
    created = alert is None or reactivated
    if alert is None:
        alert = FloorAlert(
            dedupe_key=dedupe_key,
            first_seen_at=now,
            **values,
        )
        session.add(alert)
        await session.flush()
        event_type = "CREATED"
        meaningful = True
    elif reactivated:
        alert.first_seen_at = now
        alert.notified_at = None
        for key, value in values.items():
            setattr(alert, key, value)
        event_type = "REACTIVATED"
        meaningful = True
    else:
        previous_stage = alert.stage
        previous_score = float(alert.score)
        previous_timeframes = set(alert.confirming_timeframes or [])
        stage_changed = previous_stage != decision.stage
        meaningful = (
            stage_changed
            or abs(score - previous_score) >= 5
            or level.touches > alert.touches
            or set(confirming) != previous_timeframes
        )
        if not meaningful:
            # Keep a still-valid alert alive even when its public state has not materially
            # changed.  Without this, a quiet floor would expire and be re-announced as new.
            alert.expires_at = values["expires_at"]
            return alert, False
        for key, value in values.items():
            setattr(alert, key, value)
        event_type = "STAGE_CHANGED" if stage_changed else "MEANINGFUL_UPDATE"
        if stage_changed:
            alert.details = _safe_json(
                {**alert.details, "previous_stage": previous_stage, "stage_changed_at": now}
            )
    session.add(
        FloorAlertEvent(
            alert_id=alert.id,
            event_type=event_type,
            event_time=now,
            price=_decimal(frame["close"].iloc[-1]),
            score=_decimal(score),
            details={
                "stage": decision.stage,
                "status": status,
                "confirming_timeframes": confirming,
                "reasons": reasons[:10],
            },
        )
    )
    await session.flush()
    last_notified = alert.notified_at
    if last_notified is not None and last_notified.tzinfo is None:
        last_notified = last_notified.replace(tzinfo=UTC)
    cooldown_elapsed = (
        last_notified is None
        or (now - last_notified).total_seconds() >= settings_row.min_alert_interval_seconds
    )
    should_notify = meaningful and (created or cooldown_elapsed)
    return alert, should_notify


async def scan_contract_floors(
    session: AsyncSession,
    contract: Contract,
    settings_row: FloorSettings,
    *,
    now: datetime,
    timeframes: tuple[str, ...] = FLOOR_TIMEFRAMES,
    limit: int = 500,
) -> dict[str, Any]:
    """Scan one contract across all requested timeframes without any Core-tier dependency."""
    await expire_floor_alerts(session, now=now)
    selected = tuple(dict.fromkeys(timeframes))
    invalid = set(selected) - set(FLOOR_TIMEFRAMES)
    if invalid:
        raise ValueError(f"unsupported floor timeframes: {sorted(invalid)}")
    frames: dict[str, pd.DataFrame] = {}
    health: dict[str, Any] = {}
    level_counts = {"created": 0, "updated": 0, "expired": 0, "seen": 0}
    for timeframe in selected:
        frame, frame_health = await load_validated_frame(session, contract, timeframe, now=now, limit=limit)
        health[timeframe] = frame_health
        if frame is None:
            continue
        frames[timeframe] = frame
        candidates = detect_floor_candidates(frame, timeframe, data_quality=float(frame_health["score"]))
        counts = await _upsert_levels(session, contract, timeframe, candidates, now=now)
        for key in level_counts:
            level_counts[key] += counts[key]
    clusters = await cluster_contract_levels(session, contract)
    alerts: list[FloorAlert] = []
    notify_ids: list[int] = []
    if settings_row.is_active:
        levels = (
            await session.scalars(
                select(FloorLevel).where(
                    FloorLevel.contract_id == contract.id,
                    FloorLevel.is_active.is_(True),
                    FloorLevel.timeframe.in_(selected),
                )
            )
        ).all()
        for level in levels:
            frame = frames.get(level.timeframe)
            if frame is None:
                continue
            alert, should_notify = await _alert_for_level(
                session, contract, level, frame, settings_row, now=now
            )
            if alert is not None:
                alerts.append(alert)
                if should_notify:
                    notify_ids.append(alert.id)
    return {
        "symbol": contract.symbol,
        "timeframes_scanned": list(frames),
        "health": health,
        "levels": level_counts,
        "clusters": clusters,
        "alerts": len(alerts),
        "notify_alert_ids": notify_ids,
        "alert_ids": [alert.id for alert in alerts],
    }


async def _monitorable_contracts(
    session: AsyncSession,
    *,
    after_id: int = 0,
    limit: int | None = None,
) -> list[Contract]:
    query = (
        select(Contract)
        .where(
            Contract.id > after_id,
            Contract.is_active.is_(True),
            Contract.is_crypto.is_(True),
            Contract.contract_type == "PERPETUAL",
        )
        .order_by(Contract.id)
    )
    if limit is not None:
        query = query.limit(limit)
    return list((await session.scalars(query)).all())


async def scan_market_floors(
    database: Database,
    *,
    timeframes: tuple[str, ...] = FLOOR_TIMEFRAMES,
    batch_size: int = 50,
    after_id: int = 0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Independently scan a rotating batch of every eligible crypto contract.

    There is deliberately no Core/Watchlist filter and no 50-asset ceiling.  The caller may
    persist ``next_after_id`` to rotate through the entire dynamic universe.
    """
    now = now or datetime.now(tz=UTC)
    async with database.session() as session:
        settings_row = await get_floor_settings(session)
        assert settings_row is not None
        contracts = await _monitorable_contracts(session, after_id=after_id, limit=max(1, batch_size))
        if not contracts and after_id:
            contracts = await _monitorable_contracts(session, after_id=0, limit=max(1, batch_size))
            after_id = 0
        reports = []
        notify_ids: list[int] = []
        for contract in contracts:
            try:
                async with session.begin_nested():
                    report = await scan_contract_floors(
                        session, contract, settings_row, now=now, timeframes=timeframes
                    )
            except Exception as exc:
                report = {
                    "symbol": contract.symbol,
                    "status": "FAILED",
                    "error": str(exc)[:500],
                    "timeframes_scanned": [],
                    "levels": {"created": 0, "updated": 0, "expired": 0, "seen": 0},
                    "alerts": 0,
                    "notify_alert_ids": [],
                    "alert_ids": [],
                }
            reports.append(report)
            notify_ids.extend(report["notify_alert_ids"])
        total_monitorable = len(
            (
                await session.scalars(
                    select(Contract.id).where(
                        Contract.is_active.is_(True),
                        Contract.is_crypto.is_(True),
                        Contract.contract_type == "PERPETUAL",
                    )
                )
            ).all()
        )
        next_after_id = contracts[-1].id if contracts else 0
        return {
            "observed_at": now,
            "requested_after_id": after_id,
            "next_after_id": next_after_id,
            "batch_contracts": len(contracts),
            "failed_contracts": sum(1 for item in reports if item.get("status") == "FAILED"),
            "total_monitorable_crypto_contracts": total_monitorable,
            "timeframes": list(timeframes),
            "levels_created": sum(item["levels"]["created"] for item in reports),
            "alerts": sum(item["alerts"] for item in reports),
            "notify_alert_ids": notify_ids,
            "reports": reports,
        }


async def sync_shared_market_candles(
    database: Database,
    client: ToobitPublicClient,
    settings: Settings,
    *,
    timeframes: tuple[str, ...] = FLOOR_TIMEFRAMES,
    target_bars: int = 600,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Acquire each candle once into the shared store for all three engines.

    Floor monitoring, deep trading and general monitoring all read ``market_candles``.  This
    function is the single REST acquisition path; none of the engines downloads private copies.
    """
    now = now or await client.server_time()
    async with database.session() as session:
        contracts = await _monitorable_contracts(session)
    semaphore = asyncio.Semaphore(max(1, settings.toobit_max_concurrency))

    async def sync_one(contract: Contract, timeframe: str) -> dict[str, Any]:
        async with semaphore:
            async with database.session() as session:
                current = await session.get(Contract, contract.id)
                if current is None:
                    return {"symbol": contract.symbol, "timeframe": timeframe, "status": "SKIPPED"}
                try:
                    result = await sync_candles(
                        session,
                        client,
                        current,
                        timeframe,
                        target_bars=target_bars,
                        now=now,
                    )
                    validation = result["validation"]
                    return {
                        "symbol": contract.symbol,
                        "timeframe": timeframe,
                        "status": validation.status,
                        "bars": validation.valid_count,
                        "inserted": result["inserted"],
                        "updated": result["updated"],
                    }
                except Exception as exc:
                    return {
                        "symbol": contract.symbol,
                        "timeframe": timeframe,
                        "status": "FAILED",
                        "error": str(exc)[:500],
                    }

    tasks = [sync_one(contract, timeframe) for contract in contracts for timeframe in timeframes]
    results = await asyncio.gather(*tasks)
    failed = [item for item in results if item["status"] == "FAILED"]
    return {
        "observed_at": now,
        "contracts": len(contracts),
        "timeframes": list(timeframes),
        "jobs": len(results),
        "failed": len(failed),
        "errors": failed[:30],
        "reports": results,
    }


async def apply_floor_preset(
    session: AsyncSession, preset: FloorPreset, *, manual: dict[str, Any] | None = None
) -> FloorSettings:
    row = await get_floor_settings(session)
    assert row is not None
    values: dict[str, Any] = {
        "profile": preset.name,
        "min_score": preset.min_score,
        "max_distance_percent": preset.max_distance_percent,
        "min_confirmations": preset.min_confirmations,
        "min_alert_interval_seconds": preset.min_alert_interval_seconds,
        "timeframes": list(preset.timeframes),
        "floor_types": list(preset.floor_types),
        "stages": list(preset.stages),
        "is_active": True,
    }
    if manual:
        values.update(manual)
        values["profile"] = "CUSTOM"
    for key, value in values.items():
        setattr(row, key, value)
    await session.flush()
    return row


def fingerprint_frame(frame: pd.DataFrame) -> str:
    digest = hashlib.sha256()
    digest.update(str(tuple(frame.columns)).encode())
    digest.update(pd.util.hash_pandas_object(frame, index=True).to_numpy().tobytes())
    return digest.hexdigest()


__all__ = [
    "apply_floor_preset",
    "cluster_contract_levels",
    "expire_floor_alerts",
    "fingerprint_frame",
    "load_validated_frame",
    "scan_contract_floors",
    "scan_market_floors",
    "sync_shared_market_candles",
]
