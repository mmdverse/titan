"""Daily live-results report (گزارش روزانهٔ نتایج زنده).

Once per day (04:30 UTC ≈ 08:00 Tehran) the owner receives one Persian digest that
states what the engines actually did in the last 24 hours and how the live gated
Hunter signals compare with the battery anchor they were validated against.

Honesty rules baked into the text:
- KPIs use only the gated era (signals carrying ``quality_gates`` evidence) so the
  comparison with the battery anchor is like-for-like.
- Realized R is net of the recorded cost estimate, mirroring the battery's ``_net_r``.
- Small samples are labelled as such; nothing is presented as proof of profitability.
- The BTC line is a descriptive regime sensor, not a trading instruction.

Pure builders take plain inputs so they can be unit-tested without a database; the
``collect_*`` helpers do the reads; ``dispatch_daily_results_report`` delivers once a day
behind the DAILY_REPORT toggle.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html import escape
from math import inf
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import Contract, HunterSignal, MarketCandle, ShortTermSignal, ShortTermSubscriptionEvent
from titan.modules.notifications import telegram

WINDOW_HOURS = 24
BTC_SYMBOL = "BTC-SWAP-USDT"
DAYHUNT_SETUP = "DAYHUNT_IGNITION"
HUNTER_OPEN = "SIGNALLED"
HUNTER_RESOLVED = ("TP_HIT", "SL_HIT")
SHORT_OPEN = ("NEW", "ACTIVE")
MIN_KPI_SAMPLE = 30
REGIME_7D_PCT = 5.0
REGIME_24H_PCT = 2.0

# Battery anchor: 15m, confirmation entry, gated (RR≥6, skip 04/23 UTC, skip Mondays).
# Source: battery run on 2026-11-03..2026-12-11 (CRASH window only; see validation report).
ANCHOR_N = 662
ANCHOR_WR = 13.6
ANCHOR_PF = 1.50
ANCHOR_AVG_R = 0.54


@dataclass(frozen=True)
class HunterOutcome:
    symbol: str
    direction: str
    status: str
    net_r: float
    closed_at: datetime | None
    gated: bool


@dataclass(frozen=True)
class HunterSnapshot:
    """Gated-era figures only (signals carrying quality_gates evidence).

    Pre-gate signals are counted separately so they never leak into KPIs.
    """

    new_24h: int = 0
    decisions_24h: dict[str, int] = field(default_factory=dict)
    open_now: int = 0
    resolved_24h: list[HunterOutcome] = field(default_factory=list)
    gated_resolved: list[HunterOutcome] = field(default_factory=list)
    pre_gate_new_24h: int = 0
    pre_gate_resolved_24h: int = 0
    pre_gate_r_24h: float = 0.0


@dataclass(frozen=True)
class EngineSnapshot:
    shortterm_new_24h: int = 0
    dayhunt_new_24h: int = 0
    open_now: int = 0
    events_24h: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class BtcDrift:
    ret_24h_pct: float | None = None
    ret_7d_pct: float | None = None


def compute_net_r(
    *,
    direction: str,
    entry: float,
    sl: float,
    tp: float,
    status: str,
    costs_pct: float | None,
) -> float | None:
    """Net realized R for a resolved signal; None while open or malformed.

    Gross: SL = -1R, TP = reward/risk. Cost is deducted in R units as in the battery's
    ``_net_r``: costs_pct / risk_pct. ``direction`` is accepted for auditability only; the
    stop/target geometry already encodes it.
    """
    del direction
    if status not in HUNTER_RESOLVED or entry <= 0:
        return None
    risk = abs(entry - sl)
    if risk <= 0:
        return None
    gross = -1.0 if status == "SL_HIT" else abs(tp - entry) / risk
    risk_pct = risk / entry * 100.0
    cost_r = (costs_pct or 0.0) / risk_pct if risk_pct > 0 else 0.0
    return gross - cost_r


def kpis(values: list[float]) -> dict[str, float | int | None]:
    """Win rate, profit factor, average R and max drawdown (in R, fixed 1R per signal)."""
    n = len(values)
    if n == 0:
        return {"n": 0, "wr": None, "pf": None, "avg_r": None, "max_dd": None}
    wins = [v for v in values if v > 0]
    losses = [v for v in values if v < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    if gross_loss > 0:
        pf: float = gross_win / gross_loss
    else:
        pf = inf if gross_win > 0 else 0.0
    equity = peak = max_dd = 0.0
    for value in values:
        equity += value
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {
        "n": n,
        "wr": len(wins) / n * 100.0,
        "pf": pf,
        "avg_r": sum(values) / n,
        "max_dd": max_dd,
    }


def regime_label(drift: BtcDrift) -> str:
    if drift.ret_24h_pct is None or drift.ret_7d_pct is None:
        return "نامشخص (کندل ساعتی BTC کافی نیست)"
    if drift.ret_7d_pct <= -REGIME_7D_PCT and drift.ret_24h_pct <= -REGIME_24H_PCT:
        return "ریزشی"
    if drift.ret_7d_pct >= REGIME_7D_PCT and drift.ret_24h_pct >= REGIME_24H_PCT:
        return "صعودی"
    return "خنثی / نوسانی"


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:+.1f}%"


def _num(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "—"
    if value == inf:
        return "∞"
    return f"{value:.{digits}f}"


def _sample_note(n: int) -> str:
    if n < MIN_KPI_SAMPLE:
        return f"نمونه کم (n={n} < {MIN_KPI_SAMPLE}): هنوز قضاوت نکنید"
    return f"n={n}"


def build_daily_results_report(
    *,
    now: datetime,
    btc: BtcDrift,
    hunter: HunterSnapshot,
    engines: EngineSnapshot,
) -> str:
    """Compose the Persian HTML digest. Always returns text (a quiet day is still reported)."""
    since = now - timedelta(hours=WINDOW_HOURS)
    gated_kpi = kpis([o.net_r for o in hunter.gated_resolved])
    decisions = hunter.decisions_24h
    tp_24h = sum(1 for o in hunter.resolved_24h if o.status == "TP_HIT")
    sl_24h = sum(1 for o in hunter.resolved_24h if o.status == "SL_HIT")

    parts = [
        "<b>📊 گزارش روزانهٔ نتایج زنده</b>",
        f"پنجره: {since:%Y-%m-%d %H:%M} تا {now:%Y-%m-%d %H:%M} UTC",
        "",
        "<b>🧭 حسگر رژیم BTC</b>",
        f"۲۴ ساعت: {_pct(btc.ret_24h_pct)} · ۷ روز: {_pct(btc.ret_7d_pct)} · وضعیت: {regime_label(btc)}",
        "ℹ️ توصیفی است؛ مبنای جهت‌گیری یا فیلتر جهت نیست.",
        "",
        "<b>🏹 موتور Hunter (سیگنال‌های 15m، فقط دورهٔ گیت‌دار)</b>",
        (
            f"• سیگنال جدید ۲۴ساعته: {hunter.new_24h} · "
            f"✅ وارد شدم: {decisions.get('ENTERED', 0)} · ⛔ رد: {decisions.get('SKIPPED', 0)} · "
            f"⏱ بی‌پاسخ: {decisions.get('TIMEOUT', 0)} · ⏳ در انتظار: {decisions.get('AWAITING', 0)}"
        ),
        (
            f"• بسته‌شده ۲۴ساعته: TP {tp_24h} · SL {sl_24h} · "
            f"جمع R خالص: {_num(sum(o.net_r for o in hunter.resolved_24h))}R"
        ),
        f"• در حال اجرا (باز): {hunter.open_now}",
    ]
    if hunter.pre_gate_new_24h or hunter.pre_gate_resolved_24h:
        parts.append(
            f"• پیش از استقرار گیت (از KPI و نتایج حذف‌شده): {hunter.pre_gate_new_24h} جدید · "
            f"{hunter.pre_gate_resolved_24h} بسته‌شده · جمع R خالص: {_num(hunter.pre_gate_r_24h)}R"
        )
    parts += [
        "",
        "<b>📐 KPI زنده در برابر مرجع بک‌تست (گیت‌دار)</b>",
        f"• زنده: {_sample_note(int(gated_kpi['n'] or 0))}",
        (
            f"  WR {_num(gated_kpi['wr'], 1)}% · PF {_num(gated_kpi['pf'])} · "
            f"avgR {_num(gated_kpi['avg_r'])}R · maxDD {_num(gated_kpi['max_dd'], 1)}R"
        ),
        (
            f"• مرجع: n={ANCHOR_N} · WR {ANCHOR_WR:.1f}% · PF {ANCHOR_PF:.2f} · "
            f"avgR +{ANCHOR_AVG_R:.2f}R (بک‌تست روی بازهٔ بحرانی ۳ نوامبر تا ۱۱ دسامبر ۲۰۲۶)"
        ),
    ]
    if hunter.resolved_24h:
        parts += ["", "<b>🔎 نتایج بسته‌شدهٔ ۲۴ساعت اخیر</b>"]
        for outcome in hunter.resolved_24h[:8]:
            tag = "TP" if outcome.status == "TP_HIT" else "SL"
            parts.append(
                f" · {escape(outcome.symbol)} {('▲' if outcome.direction == 'up' else '▼')} "
                f"{tag} {_num(outcome.net_r)}R"
            )

    parts += [
        "",
        "<b>⚡ موتورهای کوتاه‌مدت و شکار روز</b>",
        (
            f"• کوتاه‌مدت جدید: {engines.shortterm_new_24h} · "
            f"شکار روز (DAYHUNT) جدید: {engines.dayhunt_new_24h} · باز: {engines.open_now}"
        ),
    ]
    if engines.events_24h:
        events = " · ".join(f"{escape(k)}: {v}" for k, v in sorted(engines.events_24h.items()))
        parts.append(f"• رویدادهای پیگیری ۲۴ساعته: {events}")
    else:
        parts.append("• رویداد پیگیری ۲۴ساعته: ثبت نشد")

    parts += [
        "",
        "⚠️ نکات:",
        "• نتایج کارمزد-خالص تقریبی است؛ اجرای واقعی یا معامله‌ای انجام نشده (TRADING خاموش).",
        "• RR≥۱:۴ اثبات نشده است؛ آستانهٔ فعلی برنامه‌ریزی‌شدهٔ خالص RR≥۶ است.",
        "• ℹ️ این گزارش اطلاعاتی است؛ توصیهٔ معاملاتی نیست.",
    ]
    return "\n".join(parts)


def _aware(value: datetime | None) -> datetime | None:
    """Postgres returns aware datetimes; SQLite (tests) returns naive UTC."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _is_gated(row: HunterSignal) -> bool:
    return ((row.evidence or {}).get("quality_gates")) is not None


def _hunter_outcome(row: HunterSignal) -> HunterOutcome | None:
    evidence = row.evidence or {}
    costs = evidence.get("costs_pct")
    net_r = compute_net_r(
        direction=row.direction,
        entry=float(row.detected_price),
        sl=float(row.sl_price),
        tp=float(row.tp_price),
        status=row.status,
        costs_pct=float(costs) if costs is not None else None,
    )
    if net_r is None:
        return None
    return HunterOutcome(
        symbol=row.symbol,
        direction=row.direction,
        status=row.status,
        net_r=net_r,
        closed_at=_aware(row.closed_at),
        gated=_is_gated(row),
    )


async def collect_hunter_snapshot(session: AsyncSession, *, now: datetime) -> HunterSnapshot:
    since = now - timedelta(hours=WINDOW_HOURS)
    new_rows = (await session.scalars(select(HunterSignal).where(HunterSignal.detected_at >= since))).all()
    gated_new = [r for r in new_rows if _is_gated(r)]
    decisions: dict[str, int] = {}
    for row in gated_new:
        key = row.user_decision or "AWAITING"
        decisions[key] = decisions.get(key, 0) + 1
    open_now = int(
        await session.scalar(
            select(func.count()).select_from(HunterSignal).where(HunterSignal.status == HUNTER_OPEN)
        )
        or 0
    )
    resolved_rows = (
        await session.scalars(
            select(HunterSignal)
            .where(HunterSignal.status.in_(HUNTER_RESOLVED))
            .order_by(HunterSignal.detected_at, HunterSignal.id)
        )
    ).all()
    outcomes = [o for o in (_hunter_outcome(r) for r in resolved_rows) if o is not None]
    closed_24h = [o for o in outcomes if o.closed_at is not None and o.closed_at >= since]
    resolved_24h = [o for o in closed_24h if o.gated]
    pre_gate_24h = [o for o in closed_24h if not o.gated]
    return HunterSnapshot(
        new_24h=len(gated_new),
        decisions_24h=decisions,
        open_now=open_now,
        resolved_24h=resolved_24h,
        gated_resolved=[o for o in outcomes if o.gated],
        pre_gate_new_24h=len(new_rows) - len(gated_new),
        pre_gate_resolved_24h=len(pre_gate_24h),
        pre_gate_r_24h=sum(o.net_r for o in pre_gate_24h),
    )


async def collect_engine_snapshot(session: AsyncSession, *, now: datetime) -> EngineSnapshot:
    since = now - timedelta(hours=WINDOW_HOURS)
    rows = (await session.scalars(select(ShortTermSignal).where(ShortTermSignal.signal_time >= since))).all()
    dayhunt = sum(1 for r in rows if r.setup == DAYHUNT_SETUP)
    open_now = int(
        await session.scalar(
            select(func.count()).select_from(ShortTermSignal).where(ShortTermSignal.status.in_(SHORT_OPEN))
        )
        or 0
    )
    event_rows = (
        await session.execute(
            select(ShortTermSubscriptionEvent.event_type, func.count())
            .where(ShortTermSubscriptionEvent.created_at >= since)
            .group_by(ShortTermSubscriptionEvent.event_type)
        )
    ).all()
    return EngineSnapshot(
        shortterm_new_24h=len(rows) - dayhunt,
        dayhunt_new_24h=dayhunt,
        open_now=open_now,
        events_24h={str(k): int(v) for k, v in event_rows},
    )


async def collect_btc_drift(session: AsyncSession, *, now: datetime) -> BtcDrift:
    contract_id = await session.scalar(select(Contract.id).where(Contract.symbol == BTC_SYMBOL))
    if contract_id is None:
        return BtcDrift()
    rows = (
        await session.execute(
            select(MarketCandle.open_time, MarketCandle.close)
            .where(
                MarketCandle.contract_id == contract_id,
                MarketCandle.timeframe == "1h",
                MarketCandle.open_time >= now - timedelta(days=9),
                MarketCandle.open_time <= now,
            )
            .order_by(MarketCandle.open_time.desc())
            .limit(220)
        )
    ).all()
    if not rows:
        return BtcDrift()
    last_time, last_close = rows[0][0], float(rows[0][1])

    def _close_at(target: datetime) -> float | None:
        for open_time, close in rows:
            if open_time <= target:
                return float(close)
        return None

    ref_24h = _close_at(last_time - timedelta(hours=24))
    ref_7d = _close_at(last_time - timedelta(days=7))
    ret_24h = (last_close / ref_24h - 1) * 100 if ref_24h else None
    ret_7d = (last_close / ref_7d - 1) * 100 if ref_7d else None
    return BtcDrift(ret_24h_pct=ret_24h, ret_7d_pct=ret_7d)


async def build_daily_results_report_from_db(session: AsyncSession, *, now: datetime) -> str:
    return build_daily_results_report(
        now=now,
        btc=await collect_btc_drift(session, now=now),
        hunter=await collect_hunter_snapshot(session, now=now),
        engines=await collect_engine_snapshot(session, now=now),
    )


async def dispatch_daily_results_report(
    session: AsyncSession, settings: Settings, *, now: datetime
) -> dict[str, Any]:
    """Deliver the daily report once per UTC day; gated by the DAILY_REPORT toggle."""
    categories = await telegram.get_notification_settings(session, settings)
    category = categories["DAILY_REPORT"]
    if not category.enabled:
        return {"status": "DISABLED", "category": "DAILY_REPORT"}
    text = await build_daily_results_report_from_db(session, now=now)
    result = await telegram._deliver(
        session,
        settings,
        dedupe_key=f"daily-results-report:{now.date().isoformat()}",
        message_type="DAILY_REPORT",
        text=text,
        payload={"daily_report": True, "date": now.date().isoformat()},
        chat_ids=list(category.chat_ids or settings.telegram_chat_ids),
    )
    if any(item.get("status") == "SENT" for item in result.get("deliveries", [])):
        return {**result, "status": "PROCESSED"}
    return result


__all__ = [
    "BtcDrift",
    "EngineSnapshot",
    "HunterOutcome",
    "HunterSnapshot",
    "build_daily_results_report",
    "build_daily_results_report_from_db",
    "compute_net_r",
    "dispatch_daily_results_report",
    "kpis",
    "regime_label",
]
