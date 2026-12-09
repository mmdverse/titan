"""C-1 «Crash-Liquid SHORT» research shadow.

Implements EXACTLY the battery pre-registered in docs/reports/2026-12-08-premove-hunter-battery_FA.md:
enter at the NEXT 1d open, exit at NEXT 1d close; SHORT; thresholds frozen at the
battery's full-sample quantiles (thresholds_version="battery-full-sample-v1").

This job writes rows to ``premove_shadow_signals`` ONLY. It never sends Telegram
messages, never touches the sniper pipeline, and never sizes a trade. Promotion
requires the owner's written approval after forward evidence accumulates.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import Contract, MarketCandle, PremoveShadowSignal

ATR_RATIO_MAX = 0.6852791878172587
BREADTH_UP_MAX = 0.189453125
VOL_RATIO_MIN = 1.5
QV_MIN = 10_000_000.0
QV_MID_MAX = 50_000_000.0
THRESHOLDS_VERSION = "battery-full-sample-v1"
MIN_UNIVERSE = 100
WARMUP_BARS = 62  # minimum bars needed to score (needs ATR60)
FETCH_BARS = 200  # fetched per symbol so ATR/vol windows have full prior context
ELIGIBLE_FILTER = (
    Contract.is_active.is_(True),
    Contract.is_crypto.is_(True),
    Contract.contract_type == "PERPETUAL",
)


def _to_float(value: Decimal | float | int | None) -> float:
    return float(value) if value is not None else math.nan


def compute_symbol_features(bars: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Feature vector for the bar at index -1 (already closed). Causal by construction."""
    if len(bars) < WARMUP_BARS:
        return None
    trs: list[float] = []
    prev_close: float | None = None
    for bar in bars:
        high, low, close = _to_float(bar["high"]), _to_float(bar["low"]), _to_float(bar["close"])
        parts = [high - low]
        if prev_close is not None:
            parts.append(abs(high - prev_close))
            parts.append(abs(low - prev_close))
        trs.append(max(parts))
        prev_close = close
    atr10 = sum(trs[-10:]) / 10
    atr60 = sum(trs[-60:]) / 60
    if atr60 <= 0:
        return None
    atr_ratio = atr10 / atr60
    volumes = [_to_float(bar["volume"]) for bar in bars]
    # battery-consistent: vol_ratio = current volume / mean of last 20 (including current)
    vol_sma = sum(volumes[-20:]) / 20
    if vol_sma <= 0:
        return None
    vol_ratio = volumes[-1] / vol_sma
    qv = [_to_float(bar.get("quote_volume")) for bar in bars]
    qv_sma20 = sum(qv[-20:]) / 20
    if math.isnan(qv_sma20):
        qv_sma20 = 0.0
    last_close = _to_float(bars[-1]["close"])
    prev5 = _to_float(bars[-6]["close"])
    ret_5d = last_close / prev5 - 1 if prev5 else math.nan
    closes = [_to_float(bar["close"]) for bar in bars]
    ret_1d = closes[-1] / closes[-2] - 1 if closes[-2] else math.nan
    return {
        "atr_ratio": atr_ratio,
        "vol_ratio": vol_ratio,
        "qv_sma20": qv_sma20,
        "ret_1d": ret_1d,
        "ret_5d": ret_5d,
        "close": last_close,
        "open_next_unknown": True,
    }


def select_c1_candidates(feature_rows: list[dict[str, Any]], breadth_up: float) -> list[dict[str, Any]]:
    # Owner-approved scope (2026-12-08): C-1 Crash-Liquid SHORT, $10M..$50M qv_sma20 tier ONLY.
    if len(feature_rows) < MIN_UNIVERSE or math.isnan(breadth_up) or breadth_up >= BREADTH_UP_MAX:
        return []
    out = []
    for row in feature_rows:
        if (
            row["atr_ratio"] < ATR_RATIO_MAX
            and row["vol_ratio"] > VOL_RATIO_MIN
            and QV_MIN <= row["qv_sma20"] < QV_MID_MAX
        ):
            out.append({**row, "qv_tier": "10-50M", "breadth_up": breadth_up})
    return out


async def _load_bars(
    session: AsyncSession, contract_id: int, limit: int = FETCH_BARS
) -> list[dict[str, Any]]:
    rows = (
        (
            await session.execute(
                select(MarketCandle)
                .where(
                    MarketCandle.contract_id == contract_id,
                    MarketCandle.timeframe == "1d",
                    MarketCandle.is_closed.is_(True),
                )
                .order_by(MarketCandle.open_time.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "open_time": row.open_time,
            "open": row.open,
            "high": row.high,
            "low": row.low,
            "close": row.close,
            "volume": row.volume,
            "quote_volume": row.quote_volume,
        }
        for row in reversed(rows)
    ]


async def compute_c1_signals(session: AsyncSession) -> dict[str, Any]:
    contracts = (await session.execute(select(Contract.id, Contract.symbol).where(*ELIGIBLE_FILTER))).all()
    feature_rows: list[dict[str, Any]] = []
    ret_1d_values: list[float] = []
    for contract_id, symbol in contracts:
        bars = await _load_bars(session, contract_id)
        feats = compute_symbol_features(bars)
        if feats is not None:
            feats["contract_id"] = contract_id
            feats["symbol"] = symbol
            feats["signal_time"] = bars[-1]["open_time"]
            feature_rows.append(feats)
        # battery-consistent breadth: ret_1d of every eligible contract with >=2 bars
        if len(bars) >= 2:
            c_prev, c_last = _to_float(bars[-2]["close"]), _to_float(bars[-1]["close"])
            if c_prev and not math.isnan(c_prev):
                ret_1d_values.append(c_last / c_prev - 1)
    if not feature_rows:
        return {"status": "NO_CANDLES", "inserted": 0}
    ups = sum(1 for r in ret_1d_values if r > 0)
    breadth_up = ups / len(ret_1d_values) if ret_1d_values else math.nan
    signal_time = max(row["signal_time"] for row in feature_rows)
    latest_rows = [r for r in feature_rows if r["signal_time"] == signal_time]
    candidates = select_c1_candidates(latest_rows, breadth_up)
    inserted = 0
    for cand in candidates:
        dedupe = f"c1:{cand['symbol']}:{signal_time.date().isoformat()}"
        exists = await session.scalar(
            select(PremoveShadowSignal.id).where(PremoveShadowSignal.dedupe_key == dedupe)
        )
        if exists:
            continue
        session.add(
            PremoveShadowSignal(
                dedupe_key=dedupe,
                contract_id=cand["contract_id"],
                signal_time=signal_time,
                timeframe="1d",
                direction="SHORT",
                thresholds_version=THRESHOLDS_VERSION,
                features={
                    k: (round(v, 6) if isinstance(v, float) else v)
                    for k, v in cand.items()
                    if k not in {"contract_id", "symbol", "signal_time"}
                },
            )
        )
        inserted += 1
    await session.flush()
    return {
        "status": "OK",
        "signal_time": signal_time.isoformat(),
        "universe": len(latest_rows),
        "breadth_up": round(breadth_up, 4),
        "candidates": len(candidates),
        "inserted": inserted,
    }


async def backfill_c1_outcomes(session: AsyncSession) -> dict[str, Any]:
    """Fill missing legacy hypothetical outcomes using only contiguous closed daily bars.

    These remain historical next-open marks, NOT executable forward returns:
    the C-1 job runs after that open. Existing values are never overwritten.
    Most recent incomplete observations are processed first, with bounded work;
    old unresolved gaps require a separate reconciliation run.
    """
    rows = (
        await session.scalars(
            select(PremoveShadowSignal)
            .where(
                or_(
                    PremoveShadowSignal.exit_close.is_(None),
                    PremoveShadowSignal.ret_1d.is_(None),
                    PremoveShadowSignal.ret_2d.is_(None),
                    PremoveShadowSignal.ret_3d.is_(None),
                    PremoveShadowSignal.ret_5d.is_(None),
                    PremoveShadowSignal.mfe_1d.is_(None),
                    PremoveShadowSignal.mae_1d.is_(None),
                )
            )
            .order_by(PremoveShadowSignal.signal_time.desc(), PremoveShadowSignal.id.desc())
            .limit(500)
        )
    ).all()
    filled = 0
    now = datetime.now(tz=UTC)
    for row in rows:
        bars = (
            (
                await session.execute(
                    select(MarketCandle)
                    .where(
                        MarketCandle.contract_id == row.contract_id,
                        MarketCandle.timeframe == "1d",
                        MarketCandle.is_closed.is_(True),
                        MarketCandle.open_time > row.signal_time,
                    )
                    .order_by(MarketCandle.open_time.asc())
                    .limit(5)
                )
            )
            .scalars()
            .all()
        )
        signal_time = row.signal_time
        if signal_time.tzinfo is None:
            signal_time = signal_time.replace(tzinfo=UTC)  # SQLite test DB
        contiguous: list[MarketCandle] = []
        for bar in bars:
            bar_time = bar.open_time
            if bar_time.tzinfo is None:
                bar_time = bar_time.replace(tzinfo=UTC)
            if bar_time != signal_time + timedelta(days=len(contiguous) + 1):
                break
            values = [_to_float(v) for v in (bar.open, bar.high, bar.low, bar.close)]
            if not all(math.isfinite(v) and v > 0 for v in values):
                break
            if values[2] > min(values[0], values[3]) or values[1] < max(values[0], values[3]):
                break
            contiguous.append(bar)
        if not contiguous:
            continue
        if row.entry_open is not None and row.entry_open != contiguous[0].open:
            continue  # changed historical entry; never mix incompatible labels
        changed = False
        if row.entry_open is None:
            row.entry_open = contiguous[0].open
            changed = True
        entry = _to_float(row.entry_open)
        first = contiguous[0]
        for name, value in (
            ("exit_close", first.close),
            ("ret_1d", Decimal(str(_to_float(first.close) / entry - 1))),
            ("mfe_1d", Decimal(str(1 - _to_float(first.low) / entry))),
            ("mae_1d", Decimal(str(_to_float(first.high) / entry - 1))),
        ):
            if getattr(row, name) is None:
                setattr(row, name, value)
                changed = True
        for idx, name in ((1, "ret_2d"), (2, "ret_3d"), (4, "ret_5d")):
            if len(contiguous) > idx and getattr(row, name) is None:
                setattr(row, name, Decimal(str(_to_float(contiguous[idx].close) / entry - 1)))
                changed = True
        filled += int(changed)
    await session.flush()
    return {"filled": filled, "pending": len(rows) - filled, "checked_at": now.isoformat()}


async def run_c1_shadow(session: AsyncSession) -> dict[str, Any]:
    signals = await compute_c1_signals(session)
    outcomes = await backfill_c1_outcomes(session)
    return {"signals": signals, "outcomes": outcomes}


__all__ = [
    "ATR_RATIO_MAX",
    "BREADTH_UP_MAX",
    "QV_MIN",
    "THRESHOLDS_VERSION",
    "compute_c1_signals",
    "compute_symbol_features",
    "backfill_c1_outcomes",
    "run_c1_shadow",
    "select_c1_candidates",
]
