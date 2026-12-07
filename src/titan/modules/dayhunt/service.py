"""Persistence and scan flow for the Day Hunt engine (موتور شکار روز).

Same bot, same worker, same delivery/lifecycle stack as the short-term engine.
The engine is governed by its own singleton ``day_hunt_settings`` row
(toggle: Telegram ⚙️ تنظیمات → «موتور شکار روز»).

Hard rule (owner, 2026-12-07): a candidate reaches Telegram ONLY if its
(setup, direction, timeframe) slice holds a VALIDATED verdict in
``titan.modules.sniper.validation`` and the owner has signed off. Until then
it is suppressed and counted, never persisted, never sent.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import Contract, DayHuntSettings, MarketTicker, ShortTermSignal
from titan.db.session import Database
from titan.exchange.toobit.client import INTERVAL_MS
from titan.modules.dayhunt.detector import detect_dayhunt_ignition
from titan.modules.market_data.collector import candles_to_frame, recent_candles
from titan.modules.market_data.validation import validate_candles
from titan.modules.short_term.service import select_signal_universe
from titan.modules.sniper.live import SniperCandidate, evaluate_structure
from titan.modules.sniper.validation import REJECTION_EVIDENCE, family_verdict

logger = logging.getLogger(__name__)

EXPIRY_TTL_1D = timedelta(days=15)
DAYHUNT_HISTORY_BARS = 400


def _decimal(value: Any) -> Decimal:
    return Decimal(str(round(float(value), 12)))


async def get_day_hunt_settings(session: AsyncSession, *, create: bool = True) -> DayHuntSettings | None:
    row = await session.scalar(select(DayHuntSettings).order_by(DayHuntSettings.id).limit(1))
    if row is None and create:
        row = DayHuntSettings(
            id=1,
            enabled=False,
            min_quote_volume_24h=1_000_000,
            cooldown_minutes=1440,
            max_signals_per_scan=5,
        )
        session.add(row)
        await session.flush()
    return row


def day_hunt_settings_dict(row: DayHuntSettings) -> dict[str, Any]:
    return {
        "enabled": row.enabled,
        "min_quote_volume_24h": float(row.min_quote_volume_24h),
        "cooldown_minutes": row.cooldown_minutes,
        "max_signals_per_scan": row.max_signals_per_scan,
        "note": (
            "Day Hunt scans closed 1d bars for volatility-compression ignition. "
            "Signals are delivered only for VALIDATED slices (owner-approved); "
            "see docs/reports/2026-12-07-sniper-backtest_FA.md."
        ),
    }


def resample_weekly(frame: pd.DataFrame) -> pd.DataFrame:
    """Aggregate closed daily bars into weekly (Sun..Sat) OHLCV bars (causal)."""
    weekly = frame.resample("W-SUN", label="left", closed="left").agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
            "quote_volume": "sum",
        }
    )
    weekly = weekly.dropna(subset=["open", "high", "low", "close"])
    last_daily = frame.index[-1]
    if len(weekly) and weekly.index[-1] + pd.Timedelta(days=7) > last_daily + pd.Timedelta(days=1):
        weekly = weekly.iloc[:-1]
    return weekly


def _load_daily_frame(candles: list[Any], *, now: datetime) -> pd.DataFrame | None:
    validation = validate_candles(candles, "1d", now=now)
    if not validation.is_usable or validation.valid_count < 210 or validation.score < 85:
        return None
    frame = candles_to_frame(validation.candles)
    if frame.empty:
        return None
    last_open = frame.index[-1].to_pydatetime()
    if last_open.tzinfo is None:
        last_open = last_open.replace(tzinfo=UTC)
    last_close = last_open + timedelta(milliseconds=INTERVAL_MS["1d"])
    if now - last_close > timedelta(hours=3):
        return None
    return frame


def evaluate_day_hunt(
    frame: pd.DataFrame,
    *,
    now: datetime,
) -> tuple[Any | None, list[dict[str, Any]]]:
    """Evaluate the latest closed 1d bar. Pure and causal.

    Returns (candidate, suppressed). Candidate is a SniperCandidate-like dict
    only when a (setup, direction, '1d') slice is VALIDATED; otherwise the
    detection is suppressed and nothing is persisted.
    """
    suppressed: list[dict[str, Any]] = []
    weekly = resample_weekly(frame)
    if len(weekly) < 10:
        return None, [{"timeframe": "1d", "reason": "HTF_FRAME_UNAVAILABLE", "context_tf": "1w"}]
    weekly_states = evaluate_structure(weekly, k=2)
    htf_trend = weekly_states[-1].trend
    if htf_trend == "RANGE":
        return None, [{"timeframe": "1d", "reason": "HTF_RANGE_NO_TRADE", "context_tf": "1w"}]
    direction = "LONG" if htf_trend == "UP" else "SHORT"
    states = evaluate_structure(frame, k=2)
    index = len(frame) - 1
    sig = detect_dayhunt_ignition(frame, states, index, direction=direction)
    if sig is None:
        return None, suppressed
    verdict = family_verdict(sig.setup, sig.direction, "1d")
    signal_bar = frame.index[index]
    if signal_bar.tzinfo is None:
        signal_bar = signal_bar.tz_localize(UTC)
    signal_time = (signal_bar + timedelta(milliseconds=INTERVAL_MS["1d"])).to_pydatetime()
    if verdict != "VALIDATED":
        suppressed.append(
            {
                "timeframe": "1d",
                "setup": sig.setup,
                "direction": sig.direction,
                "reason": "NOT_VALIDATED",
                "evidence": REJECTION_EVIDENCE,
                "net_rr": float(sig.net_rr),
            }
        )
        logger.info(
            "dayhunt_candidate_suppressed",
            extra={
                "setup": sig.setup,
                "direction": sig.direction,
                "net_rr": float(sig.net_rr),
            },
        )
        return None, suppressed
    score = 0.0
    for reason in sig.reasons:
        if reason.startswith("score="):
            try:
                score = float(reason.split("=", 1)[1])
            except ValueError:
                score = 0.0
    entry = float(sig.entry_stop)
    candidate = SniperCandidate(
        setup=sig.setup,
        direction=sig.direction,
        timeframe="1d",
        score=score,
        entry_low=entry,
        entry_high=entry,
        stop_loss=float(sig.stop_loss),
        tp1=float(sig.target),
        tp2=float(sig.target),
        tp3=float(sig.target),
        risk_reward=float(sig.net_rr),
        signal_time=signal_time,
        expires_at=signal_time + EXPIRY_TTL_1D,
        reasons=list(sig.reasons) + [f"HTF_1w_{htf_trend}_ALIGNED"],
        indicators={
            "engine": "dayhunt",
            "net_rr": float(sig.net_rr),
            "htf_timeframe": "1w",
            "htf_trend": htf_trend,
            "structure_trend": states[index].trend,
        },
        context={
            "engine": "dayhunt",
            "dayhunt_setup": sig.setup,
            "validation_verdict": verdict,
            "htf_timeframe": "1w",
            "htf_trend": htf_trend,
        },
    )
    return candidate, suppressed


async def _cooldown_active(
    session: AsyncSession,
    contract_id: int,
    direction: str,
    *,
    now: datetime,
    cooldown_minutes: int,
) -> bool:
    if cooldown_minutes <= 0:
        return False
    since = now - timedelta(minutes=cooldown_minutes)
    existing = await session.scalar(
        select(ShortTermSignal.id)
        .where(
            ShortTermSignal.contract_id == contract_id,
            ShortTermSignal.setup == "DAYHUNT_IGNITION",
            ShortTermSignal.direction == direction,
            ShortTermSignal.created_at >= since,
        )
        .limit(1)
    )
    return existing is not None


async def scan_contract_day_hunt(
    session: AsyncSession,
    contract: Contract,
    settings_row: DayHuntSettings,
    *,
    now: datetime,
    ticker: MarketTicker | None = None,
) -> dict[str, Any]:
    if ticker is not None:
        if ticker.is_stale:
            return {"symbol": contract.symbol, "status": "SKIPPED", "reason": "STALE_TICKER"}
        if ticker.quote_volume_24h is not None and float(ticker.quote_volume_24h) < float(
            settings_row.min_quote_volume_24h
        ):
            return {"symbol": contract.symbol, "status": "SKIPPED", "reason": "INSUFFICIENT_LIQUIDITY"}
    candles = await recent_candles(session, contract.id, "1d", limit=DAYHUNT_HISTORY_BARS, closed_only=True)
    frame = _load_daily_frame(candles, now=now)
    if frame is None:
        return {
            "symbol": contract.symbol,
            "status": "SKIPPED",
            "reason": "FRAME_UNAVAILABLE",
            "candidates_suppressed": 0,
            "signals_created": 0,
            "signal_ids": [],
        }
    candidate, suppressed = evaluate_day_hunt(frame, now=now)
    created_ids: list[str] = []
    if candidate is not None:
        if await _cooldown_active(
            session, contract.id, candidate.direction, now=now, cooldown_minutes=settings_row.cooldown_minutes
        ):
            suppressed.append(
                {
                    "timeframe": "1d",
                    "setup": candidate.setup,
                    "direction": candidate.direction,
                    "reason": "COOLDOWN",
                }
            )
        else:
            dedupe = (
                f"dayhunt:{contract.id}:1d:{candidate.direction}:"
                f"{candidate.setup}:{candidate.signal_time.isoformat()}"
            )
            existing = await session.scalar(
                select(ShortTermSignal.id).where(ShortTermSignal.dedupe_key == dedupe)
            )
            if existing is None:
                row = ShortTermSignal(
                    contract_id=contract.id,
                    setup=candidate.setup,
                    direction=candidate.direction,
                    timeframe="1d",
                    status="NEW",
                    score=_decimal(candidate.score),
                    entry_low=_decimal(candidate.entry_low),
                    entry_high=_decimal(candidate.entry_high),
                    stop_loss=_decimal(candidate.stop_loss),
                    tp1=_decimal(candidate.tp1),
                    tp2=_decimal(candidate.tp2),
                    tp3=_decimal(candidate.tp3),
                    risk_reward=_decimal(candidate.risk_reward),
                    signal_time=candidate.signal_time,
                    data_timestamp=candidate.signal_time,
                    expires_at=candidate.expires_at,
                    reasons=candidate.reasons,
                    indicators=candidate.indicators,
                    context=candidate.context,
                    dedupe_key=dedupe,
                )
                session.add(row)
                await session.flush()
                created_ids.append(row.id)
    if suppressed:
        logger.info(
            "dayhunt_scan_suppressed",
            extra={
                "symbol": contract.symbol,
                "suppressed": suppressed[:10],
                "suppressed_count": len(suppressed),
            },
        )
    return {
        "symbol": contract.symbol,
        "status": "SCANNED",
        "candidates_suppressed": len(suppressed),
        "suppressed": suppressed,
        "signals_created": len(created_ids),
        "signal_ids": created_ids,
    }


async def scan_day_hunt_market(
    database: Database,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Scan the universe, persist validated Day Hunt signals, dispatch to Telegram.

    Live contract (owner order, 2026-12-07): only (setup, direction, timeframe)
    slices with a VALIDATED verdict can finalize a signal; everything else is
    suppressed and silent. Validated signals are sent immediately; there is no
    send-rate budget and no selection window.
    """
    now = now or datetime.now(tz=UTC)
    async with database.session() as session:
        settings_row = await get_day_hunt_settings(session)
        assert settings_row is not None
        if not settings_row.enabled:
            return {"status": "DISABLED", "observed_at": now}
        universe = await select_signal_universe(session, limit=settings.short_term_max_contracts)
        all_ids: list[str] = []
        reports: list[dict[str, Any]] = []
        suppressed_total = 0
        sent_results: list[dict[str, Any]] = []
        created_total = 0
        for contract, ticker in universe:
            if created_total >= settings_row.max_signals_per_scan:
                break
            try:
                async with session.begin_nested():
                    report = await scan_contract_day_hunt(
                        session, contract, settings_row, now=now, ticker=ticker
                    )
            except Exception as exc:
                report = {
                    "symbol": contract.symbol,
                    "status": "FAILED",
                    "error": str(exc)[:500],
                    "signals_created": 0,
                    "signal_ids": [],
                }
            reports.append(report)
            suppressed_total += int(report.get("candidates_suppressed") or 0)
            new_ids = list(report.get("signal_ids", []))
            all_ids.extend(new_ids)
            created_total += len(new_ids)
            if new_ids:
                # Make validated signals durable before any network send.
                await session.commit()
                for signal_id in new_ids:
                    try:
                        sent_results.append(await _notify(session, settings, signal_id))
                    except Exception:
                        sent_results.append({"status": "DISPATCH_FAILED", "signal_id": signal_id})
        return {
            "status": "COMPLETED",
            "observed_at": now,
            "universe_candidates": len(universe),
            "contracts_scanned": len(reports),
            "failed_contracts": sum(1 for item in reports if item.get("status") == "FAILED"),
            "signals_created": len(all_ids),
            "signal_ids": all_ids,
            "candidates_suppressed": suppressed_total,
            "notifications": sent_results,
            "reports": reports,
        }


async def _notify(session: AsyncSession, settings: Settings, signal_id: str) -> dict[str, Any]:
    from titan.modules.notifications.telegram import notify_short_term_signal

    return await notify_short_term_signal(session, settings, signal_id)
