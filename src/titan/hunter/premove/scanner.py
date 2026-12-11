"""Pre-move watchlist scanner: feature assembly → rules → shadow episodes (DB only).

Runs inside the tracked ``hunter-premove-scan`` job (60s). Reads closed-candle
aggregates, the fresh 1-minute flow stream (hunter_tick_stats) and OI history —
no Telegram, no signals, no trading path. Every qualified prediction is later
resolved against real price action (out-of-sample validation of the P0-3 rules).

SQL is deliberately portable (PostgreSQL prod + SQLite tests): window functions
and CASE aggregates only, no dialect-specific syntax.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import text

from titan.core.config import Settings
from titan.core.logging import get_logger
from titan.db.models import HunterPremoveWatch
from titan.db.session import Database
from titan.hunter.premove.features import ContextStats, compute_context_features
from titan.hunter.premove.rules import (
    HORIZON_HOURS,
    evaluate_direction,
    resolve_outcome,
)

TERMINAL = ("RESOLVED_WIN", "RESOLVED_LOSS", "RESOLVED_EXPIRED", "WATCH_EXPIRED")
TIMEFRAME_MS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000}


def _f(value: object, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _ts(value: object) -> float:
    """Epoch seconds from a DB timestamp (raw text() rows return str on SQLite)."""
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.timestamp()
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return 0.0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    return 0.0


async def _fetch_stats(session, tf: str, cutoff: datetime) -> dict[int, dict[str, float]]:
    rows = (
        await session.execute(
            text(
                """
                WITH t AS (
                  SELECT contract_id, volume, high, low, close,
                         row_number() OVER (PARTITION BY contract_id ORDER BY open_time DESC) AS rn
                  FROM market_candles
                  WHERE timeframe = :tf AND is_closed = TRUE AND open_time >= :cutoff
                )
                SELECT contract_id,
                  AVG(CASE WHEN rn BETWEEN 13 AND 300 THEN volume END) AS base_vol_mean,
                  MAX(CASE WHEN rn <= 300 THEN high END) AS hi,
                  MIN(CASE WHEN rn <= 300 THEN low END) AS lo,
                  MAX(CASE WHEN rn = 1 THEN close END) AS c1,
                  MAX(CASE WHEN rn = 13 THEN close END) AS c13,
                  MAX(CASE WHEN rn = 49 THEN close END) AS c49,
                  COUNT(CASE WHEN rn <= 12 THEN 1 END) AS pre_n
                FROM t GROUP BY contract_id
                """
            ),
            {"tf": tf, "cutoff": cutoff},
        )
    ).mappings()
    return {
        int(r["contract_id"]): {
            "base_vol_mean": _f(r["base_vol_mean"]),
            "hi": _f(r["hi"]),
            "lo": _f(r["lo"]),
            "c1": _f(r["c1"]),
            "c13": _f(r["c13"]),
            "c49": _f(r["c49"]),
            "pre_n": _f(r["pre_n"]),
        }
        for r in rows
    }


async def _fetch_pre_volumes(session, tf: str, cutoff: datetime) -> dict[int, list[float]]:
    rows = (
        await session.execute(
            text(
                """
                WITH t AS (
                  SELECT contract_id, volume,
                         row_number() OVER (PARTITION BY contract_id ORDER BY open_time DESC) AS rn
                  FROM market_candles
                  WHERE timeframe = :tf AND is_closed = TRUE AND open_time >= :cutoff
                )
                SELECT contract_id, rn, volume FROM t WHERE rn <= 12
                """
            ),
            {"tf": tf, "cutoff": cutoff},
        )
    ).mappings()
    out: dict[int, list[float]] = {}
    for r in rows:
        out.setdefault(int(r["contract_id"]), []).append((int(r["rn"]), _f(r["volume"])))
    for cid in out:
        out[cid] = [v for _rn, v in sorted(out[cid], key=lambda p: -p[0])]  # oldest → newest
    return out


async def _fetch_flow(session, cutoff: datetime) -> dict[int, dict[str, float]]:
    """Last ~65 minutes of 1m flow buckets per contract → live ratio + fresh price."""
    rows = (
        await session.execute(
            text(
                """
                SELECT contract_id, bucket_time, base_volume, close
                FROM hunter_tick_stats
                WHERE bucket_time >= :cutoff
                ORDER BY contract_id, bucket_time
                """
            ),
            {"cutoff": cutoff},
        )
    ).mappings()
    out: dict[int, dict[str, float]] = {}
    for r in rows:
        cid = int(r["contract_id"])
        rec = out.setdefault(cid, {"vol_60m": 0.0, "n": 0, "price": 0.0, "last_ts": 0.0})
        ts = _ts(r["bucket_time"])
        if ts >= rec["last_ts"]:
            rec["last_ts"] = ts
            rec["price"] = _f(r["close"])
        rec["vol_60m"] += _f(r["base_volume"])
        rec["n"] += 1
    return out


async def _fetch_oi(session, cutoff: datetime) -> dict[int, float]:
    """OI percent change over the last hour per contract (rows may be sparse)."""
    rows = (
        await session.execute(
            text(
                """
                SELECT contract_id, observed_at, open_interest
                FROM open_interest_history
                WHERE observed_at >= :cutoff
                ORDER BY contract_id, observed_at
                """
            ),
            {"cutoff": cutoff},
        )
    ).mappings()
    series: dict[int, list[tuple[float, float]]] = {}
    for r in rows:
        ts = _ts(r["observed_at"])
        series.setdefault(int(r["contract_id"]), []).append((ts, _f(r["open_interest"])))
    out: dict[int, float] = {}
    for cid, pts in series.items():
        if not pts or pts[-1][1] <= 0:
            continue
        last_ts, last_val = pts[-1]
        base = None
        for ts, val in pts:
            if ts <= last_ts - 3600:
                base = val
            else:
                break
        if base and base > 0:
            out[cid] = (last_val / base - 1.0) * 100.0
    return out


async def _resolve_pending(session, now: datetime) -> dict[str, int]:
    from sqlalchemy import select

    rows = (
        await session.scalars(
            select(HunterPremoveWatch).where(HunterPremoveWatch.status == "PREDICTED")
        )
    ).all()
    counts = {"RESOLVED_WIN": 0, "RESOLVED_LOSS": 0, "RESOLVED_EXPIRED": 0}
    for row in rows:
        if row.predicted_at is None or row.predicted_price is None:
            continue
        predicted_at = row.predicted_at
        if predicted_at.tzinfo is None:  # SQLite returns naive datetimes
            predicted_at = predicted_at.replace(tzinfo=UTC)
        horizon = float(row.horizon_hours or HORIZON_HOURS.get(row.timeframe, 2.0))
        end = predicted_at + timedelta(hours=horizon)
        if now < end:
            continue
        bars = (
            await session.execute(
                text(
                    """
                    SELECT high, low, close FROM market_candles
                    WHERE contract_id = :cid AND timeframe = '5m' AND is_closed = TRUE
                      AND open_time > :start AND open_time <= :end
                    ORDER BY open_time
                    """
                ),
                {"cid": row.contract_id, "start": predicted_at, "end": end},
            )
        ).all()
        horizon_bars = [(_f(b[0]), _f(b[1]), _f(b[2])) for b in bars]
        status, fav, adv = resolve_outcome(
            float(row.predicted_price), row.direction, horizon_bars
        )
        row.status = status
        row.resolved_at = now
        row.favorable_pct = Decimal(str(fav))
        row.adverse_pct = Decimal(str(adv))
        counts[status] = counts.get(status, 0) + 1
    return counts


async def run_premove_scan(database: Database, settings: Settings, now: datetime | None = None) -> dict:
    log = get_logger("hunter-premove")
    now = now or datetime.now(tz=UTC)
    async with database.session() as session:
        resolved = await _resolve_pending(session, now)

        flow = await _fetch_flow(session, now - timedelta(minutes=65))
        oi = await _fetch_oi(session, now - timedelta(hours=2))

        from sqlalchemy import select

        active_rows = (
            await session.scalars(
                select(HunterPremoveWatch).where(HunterPremoveWatch.status.notin_(TERMINAL))
            )
        ).all()
        active = {(r.contract_id, r.direction, r.timeframe): r for r in active_rows}

        summary = {
            "status": "OK",
            "contexts_evaluated": 0,
            "watch_rows_touched": 0,
            "new_predicted": 0,
            "expired": 0,
            "resolved": resolved,
        }

        for tf in ("5m", "15m", "1h"):
            tf_ms = TIMEFRAME_MS[tf]
            stats = await _fetch_stats(session, tf, now - timedelta(milliseconds=tf_ms * 320))
            pre = await _fetch_pre_volumes(session, tf, now - timedelta(milliseconds=tf_ms * 14))
            for cid, st in stats.items():
                if st["base_vol_mean"] <= 0 or st["hi"] <= 0 or st["pre_n"] < 6:
                    continue
                summary["contexts_evaluated"] += 1
                price = flow.get(cid, {}).get("price", 0.0) or st["c1"]
                live_ratio = None
                if cid in flow and st["base_vol_mean"] > 0:
                    per_min_base = st["base_vol_mean"] / (tf_ms / 300_000.0) / 5.0
                    n = max(1, min(int(flow[cid]["n"]), 60))
                    if per_min_base > 0:
                        live_ratio = flow[cid]["vol_60m"] / (per_min_base * n)
                stats_obj = ContextStats(
                    base_vol_mean=st["base_vol_mean"],
                    high_window=st["hi"],
                    low_window=st["lo"],
                    close_now=st["c1"],
                    close_12_back=st["c13"],
                    close_48_back=st["c49"],
                )
                try:
                    feats = compute_context_features(
                        pre.get(cid, []), stats_obj,
                        price=price if price > 0 else None,
                        live_vol_ratio_1m=live_ratio,
                    )
                except ValueError:
                    continue
                feats["high_window"] = st["hi"]
                feats["low_window"] = st["lo"]
                feats["base_vol_per_min"] = st["base_vol_mean"] / (tf_ms / 60_000.0)
                oi_delta = oi.get(cid)
                for direction in ("up", "down"):
                    assess = evaluate_direction(direction, feats, oi_delta_1h_pct=oi_delta)
                    key = (cid, direction, tf)
                    row = active.get(key)
                    if assess.readiness <= 0:
                        if row is not None and row.status == "WATCHING":
                            row.status = "WATCH_EXPIRED"
                            row.resolved_at = now
                            summary["expired"] += 1
                        continue
                    if row is None:
                        row = HunterPremoveWatch(
                            contract_id=cid,
                            timeframe=tf,
                            direction=direction,
                            status="WATCHING",
                            first_seen_at=now,
                            last_seen_at=now,
                        )
                        session.add(row)
                        active[key] = row
                        summary["watch_rows_touched"] += 1
                    row.last_seen_at = now
                    row.readiness = Decimal(str(round(assess.readiness, 4)))
                    row.signs = dict(assess.signs)
                    row.features = {k: round(v, 6) for k, v in feats.items()}
                    if oi_delta is not None:
                        row.features["oi_delta_1h_pct"] = round(oi_delta, 4)
                    if assess.qualified and row.status == "WATCHING":
                        zone = (price if price > 0 else st["c1"]) * 0.001
                        base_price = price if price > 0 else st["c1"]
                        row.status = "PREDICTED"
                        row.predicted_at = now
                        row.predicted_price = Decimal(str(base_price))
                        row.start_zone_low = Decimal(str(base_price - zone))
                        row.start_zone_high = Decimal(str(base_price + zone))
                        row.horizon_hours = Decimal(str(HORIZON_HOURS[tf]))
                        summary["new_predicted"] += 1
        await session.commit()
    log.info("hunter_premove_scan_done", **{k: v for k, v in summary.items() if k != "status"})
    return summary
