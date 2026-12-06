"""Interactive per-chat signal confirmation gate, live-guard entry, and O(symbol) monitoring.

Unconfirmed offers never consume exchange lifecycle polling:
- Delivery attaches inline buttons (enter / skip) and creates an AWAITING subscription
  whose 15-minute deadline is anchored to first offer time (not shifted by retries).
- Clicking "enter" validates recent 1m bars + live Toobit price outside any DB transaction,
  records the real entry price, edits the message in place (removing buttons), and starts
  per-user TP/SL monitoring.
- Clicking "skip", timeout (15m), or a late/invalid entry deletes the Telegram message
  on both sides and closes the signal once no chat is awaiting or actively entered.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import (
    Contract,
    MarketCandle,
    ShortTermSelectionCandidate,
    ShortTermSignal,
    ShortTermSignalSubscription,
    ShortTermSubscriptionEvent,
    TelegramDelivery,
)
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient
from titan.exchange.toobit.rate_limit import PRIORITY_CRITICAL
from titan.modules.notifications.telegram import (
    _short_term_text,
    delete_telegram_message,
    edit_telegram_message,
)
from titan.modules.notifications.templates import (
    price_with_tick,
    symbol_fa,
    timeframe_fa,
    timestamp_fa,
)

ACTIVE_MONITOR_STATUSES = ("ENTERED", "TP1_HIT", "TP2_HIT")
TERMINAL_MONITOR_STATUSES = ("STOPPED", "TP3_HIT", "TIME_STOP")
_FINAL_SIGNAL_STATUSES = {"STOPPED", "TP3_HIT", "CLOSED", "EXPIRED", "INVALIDATED", "REJECTED"}


def aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def minute_floor(value: datetime) -> datetime:
    return aware(value).replace(second=0, microsecond=0)


def is_interactive(signal: ShortTermSignal) -> bool:
    return bool((signal.context or {}).get("interactive_gate_v1"))


def signal_keyboard(signal_id: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ وارد میشم", "callback_data": f"st:in:{signal_id}"},
                {"text": "❌ وارد نمیشم", "callback_data": f"st:skip:{signal_id}"},
            ]
        ]
    }


def parse_signal_callback(data: str) -> tuple[str, str] | None:
    for prefix, action in (("st:in:", "enter"), ("st:skip:", "skip")):
        if data.startswith(prefix):
            signal_id = data[len(prefix) :]
            if len(signal_id) == 36 and signal_id.count("-") == 4:
                return action, signal_id
    return None


@dataclass(frozen=True)
class LiveGuardResult:
    verdict: str  # VALID | TOO_LATE | DEFER
    price: float | None = None
    effective_rr: float | None = None
    reason_code: str | None = None
    reason_fa: str | None = None


def evaluate_live_entry_price(
    *,
    direction: str,
    entry_low: float,
    entry_high: float,
    stop_loss: float,
    tp1: float,
    live_price: float,
    tolerance_bps: int = 50,
    min_effective_rr: float = 1.0,
) -> LiveGuardResult:
    live_price = float(live_price)
    entry_low = float(entry_low)
    entry_high = float(entry_high)
    stop_loss = float(stop_loss)
    tp1 = float(tp1)
    if live_price <= 0:
        return LiveGuardResult("DEFER", reason_code="NO_PRICE", reason_fa="قیمت معتبر دریافت نشد.")
    long = direction == "LONG"
    if long and live_price <= stop_loss:
        return LiveGuardResult(
            "TOO_LATE",
            live_price,
            reason_code="SL_REACHED",
            reason_fa="قیمت به حد ضرر رسیده یا عبور کرده است.",
        )
    if not long and live_price >= stop_loss:
        return LiveGuardResult(
            "TOO_LATE",
            live_price,
            reason_code="SL_REACHED",
            reason_fa="قیمت به حد ضرر رسیده یا عبور کرده است.",
        )
    if long and live_price >= tp1:
        return LiveGuardResult(
            "TOO_LATE",
            live_price,
            reason_code="TP1_REACHED",
            reason_fa="قیمت از تارگت اول (TP1) عبور کرده است.",
        )
    if not long and live_price <= tp1:
        return LiveGuardResult(
            "TOO_LATE",
            live_price,
            reason_code="TP1_REACHED",
            reason_fa="قیمت از تارگت اول (TP1) عبور کرده است.",
        )
    tol_dec = Decimal(tolerance_bps) / Decimal(10_000)
    price_dec = Decimal(str(live_price))
    lower_dec = Decimal(str(entry_low)) * (Decimal(1) - tol_dec)
    upper_dec = Decimal(str(entry_high)) * (Decimal(1) + tol_dec)
    if price_dec > upper_dec:
        return LiveGuardResult(
            "TOO_LATE",
            live_price,
            reason_code="ABOVE_ZONE",
            reason_fa=(
                f"قیمت فعلی ({live_price:g}) بیش از {tolerance_bps / 100:.2f}٪ بالای ناحیهٔ ورود "
                f"({entry_low:g} – {entry_high:g}) است."
            ),
        )
    if price_dec < lower_dec:
        return LiveGuardResult(
            "TOO_LATE",
            live_price,
            reason_code="BELOW_ZONE",
            reason_fa=(
                f"قیمت فعلی ({live_price:g}) بیش از {tolerance_bps / 100:.2f}٪ پایین‌تر از ناحیهٔ ورود "
                f"({entry_low:g} – {entry_high:g}) رفته و ساختار ورود معتبر نیست."
            ),
        )
    risk = abs(live_price - stop_loss)
    reward = abs(tp1 - live_price)
    effective_rr = reward / risk if risk > 0 else 0.0
    if effective_rr < min_effective_rr:
        return LiveGuardResult(
            "TOO_LATE",
            live_price,
            effective_rr,
            reason_code="RR_DEGRADED",
            reason_fa=f"نسبت سود به ضرر مؤثر تا TP1 در قیمت فعلی به ۱:{effective_rr:.2f} کاهش یافته است.",
        )
    return LiveGuardResult("VALID", live_price, effective_rr)


@dataclass(frozen=True)
class MonitorStep:
    cursor: datetime
    highest_tp: int
    status: str
    closed: bool
    last_price: float | None
    events: tuple[tuple[str, float], ...]


def evaluate_subscription_bars(
    *,
    direction: str,
    stop_loss: float,
    targets: tuple[float | None, float | None, float | None],
    entry_price: float,
    highest_tp: int,
    current_status: str,
    cursor: datetime,
    bars: list[tuple[datetime, datetime, float, float, float, bool]],
    now: datetime,
    expires_at: datetime,
) -> MonitorStep:
    """Advance one user's position across 1m (open_time, close_time, high, low, close, is_closed).

    Conservative intrabar rule: if a bar touches stop-loss, stop is taken before any new
    target in that same bar because OHLC does not reveal tick ordering. The forming bar
    (close_time > now) updates hits immediately but keeps ``cursor`` at its open_time so
    expanding wicks later in the same minute are still evaluated without duplicate events.
    """
    now = aware(now)
    expires_at = aware(expires_at)
    new_cursor = aware(cursor)
    tp_level = highest_tp
    status = current_status
    last_price: float | None = None
    events: list[tuple[str, float]] = []
    closed = False
    long = direction == "LONG"
    end_open = minute_floor(now)

    for open_t, close_t, high, low, close, is_closed in sorted(bars, key=lambda b: b[0]):
        open_t = aware(open_t)
        close_t = aware(close_t)
        if open_t < new_cursor or open_t > end_open or open_t > expires_at:
            continue
        if not (0 < low <= high and low <= close <= high):
            continue
        last_price = close
        stopped = low <= stop_loss if long else high >= stop_loss
        if stopped:
            status = "STOPPED"
            closed = True
            events.append(("STOPPED", stop_loss))
            if is_closed and close_t <= now:
                new_cursor = close_t
            break
        while tp_level < 3:
            target = targets[tp_level]
            if target is None:
                tp_level += 1
                continue
            hit = high >= target if long else low <= target
            if not hit:
                break
            tp_level += 1
            status = f"TP{tp_level}_HIT"
            events.append((status, target))
            if tp_level == 3:
                closed = True
                break
        if is_closed and close_t <= now:
            new_cursor = close_t
        if closed:
            break

    if not closed and now >= expires_at:
        status = "TIME_STOP"
        closed = True
        events.append(("TIME_STOP", last_price if last_price is not None else entry_price))
    return MonitorStep(new_cursor, tp_level, status, closed, last_price, tuple(events))


def _effective_rr(direction: str, entry: float, stop: float, target: float) -> float:
    risk = abs(entry - stop)
    return abs(target - entry) / risk if risk > 0 else 0.0


def _move_percent(direction: str, entry: float, mark: float) -> float:
    if entry <= 0:
        return 0.0
    raw = (mark - entry) / entry * 100.0
    return raw if direction == "LONG" else -raw


def _r_multiple(direction: str, entry: float, stop: float, mark: float) -> float:
    risk = abs(entry - stop)
    if risk <= 0:
        return 0.0
    signed = (mark - entry) if direction == "LONG" else (entry - mark)
    return signed / risk


def offer_text(base_text: str, deadline: datetime) -> str:
    return (
        f"{base_text}\n\n"
        f"⏳ <b>مهلت تعیین تکلیف: تا {timestamp_fa(deadline)}</b>\n"
        "با «✅ وارد میشم» قیمت لحظه‌ای بررسی و فقط برای شما پایش می‌شود.\n"
        "با «❌ وارد نمیشم» یا پایان مهلت، این پیام به‌طور کامل حذف می‌شود."
    )


def tracked_text(
    base_text: str,
    signal: ShortTermSignal,
    sub: ShortTermSignalSubscription,
    *,
    tick_size: Any = None,
) -> str:
    entry = float(sub.entry_price or signal.entry_high)
    stop = float(signal.stop_loss)
    targets = [signal.tp1, signal.tp2, signal.tp3]
    mark = float(sub.last_price or sub.entry_price or signal.entry_high)
    rr = _effective_rr(signal.direction, entry, stop, float(signal.tp1))
    move = _move_percent(signal.direction, entry, mark)
    dir_fa = "لانگ" if signal.direction == "LONG" else "شورت"
    tp_line = " | ".join(
        f"TP{i}: {price_with_tick(t, tick_size)} {'✅' if sub.highest_tp >= i else '⬜'}"
        for i, t in enumerate(targets, start=1)
        if t is not None
    )
    if sub.monitor_status == "STOPPED":
        state = "🛑 <b>بسته شد — حد ضرر (SL)</b>"
    elif sub.monitor_status == "TP3_HIT":
        state = "🏁 <b>بسته شد — هر ۳ تارگت محقق شد</b>"
    elif sub.monitor_status == "TIME_STOP":
        state = "⏱ <b>پایان پایش — مهلت ۲۴ ساعته تمام شد</b>"
    else:
        state = f"📡 <b>در حال پایش ({dir_fa})</b>"
    r_now = _r_multiple(signal.direction, entry, stop, mark)
    sign = "+" if move >= 0 else ""
    r_sign = "+" if r_now >= 0 else ""
    return (
        f"{base_text}\n\n"
        "────────────────\n"
        "✅ <b>شما وارد این معامله شدید</b>\n"
        f"💵 قیمت ورود واقعی شما: <b>{price_with_tick(entry, tick_size)}</b>\n"
        f"⚖️ R:R مؤثر تا TP1: <b>۱:{rr:.2f}</b>\n"
        f"🎯 {tp_line}\n"
        f"{state}\n"
        f"📈 بازده از ورود شما: <b>{sign}{move:.2f}٪</b> ({r_sign}{r_now:.2f}R)"
    )


def outcome_reply_text(
    signal: ShortTermSignal,
    contract: Contract,
    sub: ShortTermSignalSubscription,
    event_type: str,
    price: float | None,
) -> str:
    entry = float(sub.entry_price or signal.entry_high)
    stop = float(signal.stop_loss)
    mark = price if price is not None else float(sub.last_price or entry)
    move = _move_percent(signal.direction, entry, mark)
    r_mult = _r_multiple(signal.direction, entry, stop, mark)
    sign = "+" if move >= 0 else ""
    r_sign = "+" if r_mult >= 0 else ""
    dir_fa = "🟢 لانگ" if signal.direction == "LONG" else "🔴 شورت"
    header = {
        "TP1_HIT": "✅ <b>تارگت ۱ (TP1) زده شد</b>",
        "TP2_HIT": "✅✅ <b>تارگت ۲ (TP2) زده شد</b>",
        "TP3_HIT": "🏁 <b>تارگت ۳ (TP3) زده شد — پایان کامل</b>",
        "STOPPED": "🛑 <b>حد ضرر (SL) فعال شد</b>",
        "TIME_STOP": "⏱ <b>پایان مهلت ۲۴ ساعته پایش</b>",
    }.get(event_type, "🔔 <b>به‌روزرسانی معامله</b>")
    price_label = "قیمت هدف" if event_type.startswith("TP") else "قیمت مرجع"
    return (
        f"{header}\n"
        f"{dir_fa} <b>{symbol_fa(contract.symbol)}</b> [{timeframe_fa(signal.timeframe)}]\n"
        f"{price_label}: <b>{price_with_tick(mark, contract.tick_size)}</b>\n"
        f"ورود شما: {price_with_tick(entry, contract.tick_size)}\n"
        f"نتیجه از ورود شما: <b>{sign}{move:.2f}٪</b> ({r_sign}{r_mult:.2f}R)"
    )


def decision_deadline(signal: ShortTermSignal, first_offered_at: datetime, timeout_minutes: int) -> datetime:
    candidate = aware(first_offered_at) + timedelta(minutes=timeout_minutes)
    return min(candidate, aware(signal.expires_at))


async def ensure_subscriptions(
    session: AsyncSession,
    settings: Settings,
    signal: ShortTermSignal,
    chat_ids: list[int],
    *,
    first_offered_at: datetime,
) -> list[ShortTermSignalSubscription]:
    if not is_interactive(signal):
        return []
    deadline = decision_deadline(signal, first_offered_at, settings.short_term_decision_timeout_minutes)
    created: list[ShortTermSignalSubscription] = []
    for chat_id in chat_ids:
        delivery = await session.scalar(
            select(TelegramDelivery).where(
                TelegramDelivery.dedupe_key == f"short-term:{signal.id}:{chat_id}",
                TelegramDelivery.status == "SENT",
            )
        )
        if delivery is None:
            continue
        key = str(chat_id)
        sub = await session.get(ShortTermSignalSubscription, (signal.id, key))
        if sub is None:
            sub = ShortTermSignalSubscription(
                signal_id=signal.id,
                chat_id=key,
                origin_delivery_id=delivery.id,
                decision="AWAITING",
                decision_deadline=deadline,
                monitor_status="NONE",
                highest_tp=0,
                context={},
            )
            session.add(sub)
            await session.flush()
        created.append(sub)
    return created


async def _close_signal_if_unattended(session: AsyncSession, signal_id: str, now: datetime) -> bool:
    remaining = await session.scalar(
        select(func.count())
        .select_from(ShortTermSignalSubscription)
        .where(
            ShortTermSignalSubscription.signal_id == signal_id,
            or_(
                ShortTermSignalSubscription.decision == "AWAITING",
                (ShortTermSignalSubscription.decision == "ENTERED")
                & (ShortTermSignalSubscription.monitor_status.in_(ACTIVE_MONITOR_STATUSES)),
            ),
        )
    )
    if remaining:
        return False
    signal = await session.scalar(
        select(ShortTermSignal).where(ShortTermSignal.id == signal_id).with_for_update()
    )
    if signal is None or signal.status in _FINAL_SIGNAL_STATUSES:
        return True
    summary = (
        await session.execute(
            select(ShortTermSignalSubscription.monitor_status, func.count())
            .where(
                ShortTermSignalSubscription.signal_id == signal_id,
                ShortTermSignalSubscription.decision == "ENTERED",
            )
            .group_by(ShortTermSignalSubscription.monitor_status)
        )
    ).all()
    counts = {row[0]: int(row[1]) for row in summary}
    if counts.get("TP3_HIT"):
        signal.status = "TP3_HIT"
    elif counts.get("STOPPED"):
        signal.status = "STOPPED"
    else:
        signal.status = "CLOSED"
    signal.context = {
        **(signal.context or {}),
        "interactive_closed_at": now.isoformat(),
        "interactive_summary": counts,
    }
    signal.updated_at = now
    candidate = await session.get(ShortTermSelectionCandidate, signal_id)
    if candidate is not None and candidate.state == "SELECTED":
        candidate.state = "CANCELLED"
    return True


async def sweep_expired_decisions(
    database: Database,
    settings: Settings,
    *,
    now: datetime | None = None,
    limit: int = 40,
) -> dict[str, Any]:
    now = aware(now or datetime.now(UTC))
    async with database.session() as session:
        rows = (
            await session.execute(
                select(ShortTermSignalSubscription.signal_id, ShortTermSignalSubscription.chat_id)
                .where(
                    or_(
                        (ShortTermSignalSubscription.decision == "AWAITING")
                        & (ShortTermSignalSubscription.decision_deadline <= now),
                        (ShortTermSignalSubscription.decision == "EXPIRED_TIMEOUT")
                        & ShortTermSignalSubscription.context["timeout_delete_pending"]
                        .as_boolean()
                        .is_(True),
                    )
                )
                .order_by(ShortTermSignalSubscription.decision_deadline)
                .limit(limit)
            )
        ).all()
    deleted = retry = finalized = 0
    affected: set[str] = set()
    for signal_id, chat_id in rows:
        # Claim the expiry before HTTP. A concurrent entry and expiry must serialize;
        # otherwise a message for a successfully entered position could be deleted.
        async with database.session() as session:
            sub = await session.scalar(
                select(ShortTermSignalSubscription)
                .where(
                    ShortTermSignalSubscription.signal_id == signal_id,
                    ShortTermSignalSubscription.chat_id == chat_id,
                )
                .with_for_update(skip_locked=True)
            )
            if sub is None:
                continue
            if sub.decision == "AWAITING" and aware(sub.decision_deadline) <= now:
                sub.decision = "EXPIRED_TIMEOUT"
                sub.decision_at = now
                sub.updated_at = now
                sub.context = {**(sub.context or {}), "timeout_delete_pending": True}
                finalized += 1
                affected.add(signal_id)
                await _close_signal_if_unattended(session, signal_id, now)
            elif sub.decision != "EXPIRED_TIMEOUT" or not (sub.context or {}).get("timeout_delete_pending"):
                continue
            delivery = (
                await session.get(TelegramDelivery, sub.origin_delivery_id)
                if sub.origin_delivery_id
                else None
            )
            message_id = delivery.telegram_message_id if delivery is not None else None
        # The durable flag survives crashes, outages, disabled Telegram and restarts.
        outcome = await delete_telegram_message(settings, chat_id, message_id) if message_id else "RETRY"
        if outcome not in {"DELETED", "NOT_FOUND"}:
            retry += 1
            continue
        if outcome == "DELETED":
            deleted += 1
        async with database.session() as session:
            sub = await session.scalar(
                select(ShortTermSignalSubscription)
                .where(
                    ShortTermSignalSubscription.signal_id == signal_id,
                    ShortTermSignalSubscription.chat_id == chat_id,
                )
                .with_for_update()
            )
            if sub is not None and sub.decision == "EXPIRED_TIMEOUT":
                sub.context = {
                    **(sub.context or {}),
                    "timeout_delete_pending": False,
                    "timeout_delete_result": outcome,
                }

    # Close undeliverable orphan offers (category disabled / score filtered / anti-spam
    # suppressed on every chat) that have no AWAITING or active ENTERED subscription;
    # legacy lifecycle intentionally ignores interactive_gate_v1 rows.
    cutoff = now - timedelta(minutes=settings.short_term_decision_timeout_minutes)
    live_sub = (
        select(ShortTermSignalSubscription.signal_id)
        .where(
            ShortTermSignalSubscription.signal_id == ShortTermSignal.id,
            or_(
                ShortTermSignalSubscription.decision == "AWAITING",
                (ShortTermSignalSubscription.decision == "ENTERED")
                & ShortTermSignalSubscription.monitor_status.in_(ACTIVE_MONITOR_STATUSES),
            ),
        )
        .correlate(ShortTermSignal)
    )
    orphan_closed = 0
    async with database.session() as session:
        orphans = (
            await session.scalars(
                select(ShortTermSignal)
                .where(
                    ShortTermSignal.status == "NEW",
                    ShortTermSignal.context["interactive_gate_v1"].as_boolean().is_(True),
                    or_(
                        ShortTermSignal.expires_at <= now,
                        ShortTermSignal.created_at <= cutoff,
                    ),
                    ~live_sub.exists(),
                )
                .order_by(ShortTermSignal.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for sig in orphans:
            sig.status = "EXPIRED"
            sig.updated_at = now
            sig.context = {
                **(sig.context or {}),
                "interactive_closed_reason": "NO_ACTIVE_SUBSCRIBERS",
                "interactive_closed_at": now.isoformat(),
            }
            candidate = await session.get(ShortTermSelectionCandidate, sig.id)
            if candidate is not None and candidate.state in {"PENDING", "SELECTED"}:
                candidate.state = "CANCELLED"
            orphan_closed += 1
    return {
        "examined": len(rows),
        "telegram_deleted": deleted,
        "expired": finalized,
        "orphans_closed": orphan_closed,
        "retry": retry,
        "signals_touched": len(affected),
    }


def _bar_touched_sl_or_tp1(
    direction: str, high: float, low: float, stop_loss: float, tp1: float
) -> str | None:
    long = direction == "LONG"
    if (low <= stop_loss) if long else (high >= stop_loss):
        return "SL_REACHED"
    if (high >= tp1) if long else (low <= tp1):
        return "TP1_REACHED"
    return None


async def _live_entry_guard(
    database: Database,
    client: ToobitPublicClient,
    *,
    signal_id: str,
    symbol: str,
    direction: str,
    data_timestamp: datetime,
    entry_low: float,
    entry_high: float,
    stop_loss: float,
    tp1: float,
    tolerance_bps: int,
    now: datetime,
) -> LiveGuardResult:
    start = minute_floor(data_timestamp)
    end = minute_floor(now)
    live_start = max(start, end - timedelta(minutes=60))
    contract_id_row: int | None = None
    async with database.session() as session:
        contract_id_row = await session.scalar(select(Contract.id).where(Contract.symbol == symbol))
        if contract_id_row is None:
            return LiveGuardResult("DEFER", reason_fa="قرارداد یافت نشد؛ دوباره تلاش کنید.")
        rows = (
            await session.execute(
                select(MarketCandle.open_time, MarketCandle.high, MarketCandle.low)
                .where(
                    MarketCandle.contract_id == contract_id_row,
                    MarketCandle.timeframe == "1m",
                    MarketCandle.is_closed.is_(True),
                    MarketCandle.open_time >= start,
                    MarketCandle.open_time < live_start,
                )
                .order_by(MarketCandle.open_time)
                .limit(1441)
            )
        ).all()
        await session.rollback()  # release DB connection before any exchange HTTP
    cursor = start
    for open_t, high, low in rows:
        if aware(open_t) != cursor:
            return LiveGuardResult("DEFER", reason_fa="دادهٔ کندل میانی کامل نیست؛ کمی بعد تلاش کنید.")
        hit = _bar_touched_sl_or_tp1(direction, float(high), float(low), stop_loss, tp1)
        if hit == "SL_REACHED":
            return LiveGuardResult(
                "TOO_LATE", reason_code=hit, reason_fa="پس از صدور سیگنال، قیمت به حد ضرر رسیده است."
            )
        if hit == "TP1_REACHED":
            return LiveGuardResult(
                "TOO_LATE", reason_code=hit, reason_fa="پس از صدور سیگنال، قیمت قبلاً TP1 را زده است."
            )
        cursor += timedelta(minutes=1)
    if cursor != live_start:
        return LiveGuardResult("DEFER", reason_fa="کندل‌های اخیر هنوز کامل نشده‌اند؛ چند ثانیه دیگر تلاش کنید.")

    try:
        live_bars, tickers = await asyncio.wait_for(
            asyncio.gather(
                client.klines(
                    symbol,
                    "1m",
                    start_time=int(live_start.timestamp() * 1000),
                    limit=61,
                    server_now=now,
                    priority=PRIORITY_CRITICAL,
                ),
                client.tickers(symbol),
            ),
            timeout=8.0,
        )
    except Exception:
        return LiveGuardResult("DEFER", reason_fa="پاسخ توبیت دریافت نشد؛ لطفاً دوباره بزنید.")

    by_open = {aware(bar.open_time): bar for bar in live_bars}
    while cursor <= end:
        bar = by_open.get(cursor)
        if bar is None:
            return LiveGuardResult("DEFER", reason_fa="کندل لحظه‌ای ناقص است؛ دوباره تلاش کنید.")
        hit = _bar_touched_sl_or_tp1(direction, float(bar.high), float(bar.low), stop_loss, tp1)
        if hit == "SL_REACHED":
            return LiveGuardResult(
                "TOO_LATE", reason_code=hit, reason_fa="قیمت در کندل جاری/اخیر به حد ضرر رسیده است."
            )
        if hit == "TP1_REACHED":
            return LiveGuardResult(
                "TOO_LATE", reason_code=hit, reason_fa="قیمت در کندل جاری/اخیر قبلاً TP1 را لمس کرده است."
            )
        cursor += timedelta(minutes=1)

    ticker = tickers[0] if isinstance(tickers, list) and tickers else {}
    raw_ts = ticker.get("t") or ticker.get("time")
    if raw_ts is not None:
        try:
            age_ms = abs(int(now.timestamp() * 1000) - int(float(raw_ts)))
            if age_ms > 90_000:
                return LiveGuardResult("DEFER", reason_fa="تیکر قیمت توبیت قدیمی است؛ دوباره تلاش کنید.")
        except (TypeError, ValueError):
            pass
    raw_price = ticker.get("lastPrice") or ticker.get("last_price") or ticker.get("last") or ticker.get("c")
    if raw_price is None:
        return LiveGuardResult("DEFER", reason_fa="قیمت لحظه‌ای در پاسخ توبیت موجود نیست؛ دوباره تلاش کنید.")
    try:
        live_price = float(raw_price)
    except (TypeError, ValueError):
        return LiveGuardResult("DEFER", reason_fa="قیمت لحظه‌ای معتبر دریافت نشد؛ دوباره تلاش کنید.")
    return evaluate_live_entry_price(
        direction=direction,
        entry_low=entry_low,
        entry_high=entry_high,
        stop_loss=stop_loss,
        tp1=tp1,
        live_price=live_price,
        tolerance_bps=tolerance_bps,
    )


def _already_decided_result(
    signal: ShortTermSignal,
    contract: Contract | None,
    sub: ShortTermSignalSubscription,
    base_text: str,
) -> dict[str, Any]:
    """Classify a subscription that already left AWAITING (including post-FOR UPDATE re-read)."""
    if sub.decision == "ENTERED":
        text = (
            tracked_text(base_text, signal, sub, tick_size=contract.tick_size)
            if contract is not None
            else None
        )
        if sub.monitor_status in TERMINAL_MONITOR_STATUSES:
            return {
                "outcome": "ALREADY_CLOSED",
                "toast": "معاملهٔ شما در این سیگنال بسته شده است.",
                "edit_text": text,
                "delete": False,
            }
        return {
            "outcome": "ALREADY_ENTERED",
            "toast": "این معامله قبلاً برای شما ثبت شده و در حال پایش است.",
            "edit_text": text,
            "delete": False,
        }
    if sub.decision == "SKIPPED":
        return {"outcome": "SKIPPED", "toast": "این سیگنال قبلاً برای شما رد شده است.", "delete": True}
    return {
        "outcome": "ALREADY_CLOSED",
        "toast": "مهلت این سیگنال تمام شده یا ورود آن دیگر معتبر نیست.",
        "delete": True,
    }


async def resolve_user_decision(
    database: Database,
    settings: Settings,
    client: ToobitPublicClient,
    *,
    signal_id: str,
    chat_id: int,
    action: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Three-phase per-chat decision; no DB transaction or lock is held across HTTP."""
    now = aware(now or datetime.now(UTC))
    chat_key = str(chat_id)
    async with database.session() as session:
        sub = await session.get(ShortTermSignalSubscription, (signal_id, chat_key))
        signal = await session.get(ShortTermSignal, signal_id)
        if sub is None or signal is None:
            return {"outcome": "NOT_FOUND", "toast": "این سیگنال دیگر در دسترس نیست."}
        if sub.decision != "AWAITING":
            contract = await session.get(Contract, signal.contract_id)
            base = (
                _short_term_text(signal, contract.symbol, contract.tick_size) if contract is not None else ""
            )
            return _already_decided_result(signal, contract, sub, base)
        if now >= aware(sub.decision_deadline) or now >= aware(signal.expires_at):
            sub = await session.scalar(
                select(ShortTermSignalSubscription)
                .where(
                    ShortTermSignalSubscription.signal_id == signal_id,
                    ShortTermSignalSubscription.chat_id == chat_key,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if sub is None:
                return {"outcome": "NOT_FOUND", "toast": "این سیگنال دیگر در دسترس نیست."}
            if sub.decision != "AWAITING":
                contract = await session.get(Contract, signal.contract_id)
                base = _short_term_text(signal, contract.symbol, contract.tick_size) if contract else ""
                return _already_decided_result(signal, contract, sub, base)
            sub.decision = "EXPIRED_TIMEOUT"
            sub.decision_at = now
            sub.updated_at = now
            sub.context = {**(sub.context or {}), "timeout_delete_pending": True}
            await _close_signal_if_unattended(session, signal_id, now)
            return {
                "outcome": "EXPIRED_TIMEOUT",
                "toast": "⏰ مهلت ۱۵ دقیقه‌ای تعیین تکلیف به پایان رسید.",
                "delete": True,
            }
        contract = await session.get(Contract, signal.contract_id)
        if contract is None:
            return {"outcome": "NOT_FOUND", "toast": "قرارداد یافت نشد."}
        base_text = _short_term_text(signal, contract.symbol, contract.tick_size)
        if action == "skip":
            locked_sub = await session.scalar(
                select(ShortTermSignalSubscription)
                .where(
                    ShortTermSignalSubscription.signal_id == signal_id,
                    ShortTermSignalSubscription.chat_id == chat_key,
                )
                .with_for_update()
            )
            if locked_sub is None:
                return {"outcome": "NOT_FOUND", "toast": "این سیگنال دیگر در دسترس نیست."}
            if locked_sub.decision != "AWAITING":
                return _already_decided_result(signal, contract, locked_sub, base_text)
            locked_sub.decision = "SKIPPED"
            locked_sub.decision_at = now
            locked_sub.updated_at = now
            await _close_signal_if_unattended(session, signal_id, now)
            return {"outcome": "SKIPPED", "toast": "سیگنال برای شما حذف شد.", "delete": True}
        snap_symbol: str = contract.symbol
        snap_direction: str = signal.direction
        snap_data_ts: datetime = aware(signal.data_timestamp)
        snap_entry_low = float(signal.entry_low)
        snap_entry_high = float(signal.entry_high)
        snap_stop_loss = float(signal.stop_loss)
        snap_tp1 = float(signal.tp1)

    guard = await _live_entry_guard(
        database,
        client,
        signal_id=signal_id,
        symbol=snap_symbol,
        direction=snap_direction,
        data_timestamp=snap_data_ts,
        entry_low=snap_entry_low,
        entry_high=snap_entry_high,
        stop_loss=snap_stop_loss,
        tp1=snap_tp1,
        tolerance_bps=settings.short_term_entry_slippage_tolerance_bps,
        now=now,
    )
    if guard.verdict == "DEFER":
        return {
            "outcome": "DEFER",
            "toast": guard.reason_fa or "دادهٔ قیمت موقتاً در دسترس نیست؛ دوباره تلاش کنید.",
            "delete": False,
        }

    async with database.session() as session:
        signal = await session.get(ShortTermSignal, signal_id)
        contract = await session.get(Contract, signal.contract_id) if signal is not None else None
        if signal is None or contract is None:
            return {"outcome": "NOT_FOUND", "toast": "سیگنال یافت نشد."}
        if guard.verdict == "TOO_LATE":
            locked_sub = await session.scalar(
                select(ShortTermSignalSubscription)
                .where(
                    ShortTermSignalSubscription.signal_id == signal_id,
                    ShortTermSignalSubscription.chat_id == chat_key,
                )
                .with_for_update()
            )
            if locked_sub is not None and locked_sub.decision != "AWAITING":
                base = _short_term_text(signal, contract.symbol, contract.tick_size)
                return _already_decided_result(signal, contract, locked_sub, base)
            if locked_sub is not None:
                locked_sub.decision = "TOO_LATE"
                locked_sub.decision_at = now
                locked_sub.updated_at = now
                locked_sub.context = {"reason": guard.reason_code}
                await _close_signal_if_unattended(session, signal_id, now)
            return {
                "outcome": "TOO_LATE",
                "toast": f"⏰ ورود معتبر نیست:\n{guard.reason_fa}",
                "show_alert": True,
                "delete": True,
            }
        assert guard.price is not None
        sub = await session.scalar(
            select(ShortTermSignalSubscription)
            .where(
                ShortTermSignalSubscription.signal_id == signal_id,
                ShortTermSignalSubscription.chat_id == chat_key,
            )
            .with_for_update()
        )
        if sub is None:
            return {"outcome": "NOT_FOUND", "toast": "این سیگنال دیگر در دسترس نیست."}
        if sub.decision != "AWAITING":
            base = _short_term_text(signal, contract.symbol, contract.tick_size)
            return _already_decided_result(signal, contract, sub, base)
        entry_dec = Decimal(str(guard.price))
        sub.decision = "ENTERED"
        sub.decision_at = now
        sub.entry_price = entry_dec
        sub.last_price = entry_dec
        sub.monitor_status = "ENTERED"
        sub.bars_cursor = minute_floor(now)
        sub.updated_at = now
        sub.context = {"effective_rr": guard.effective_rr}
        if signal.status == "NEW":
            signal.status = "ACTIVE"
            signal.context = {**(signal.context or {}), "first_user_entry_at": now.isoformat()}
        signal.updated_at = now
        text = tracked_text(base_text, signal, sub, tick_size=contract.tick_size)
    return {
        "outcome": "ENTERED",
        "toast": f"✅ ورود شما روی {price_with_tick(entry_dec, contract.tick_size)} ثبت شد؛ پایش شروع شد.",
        "edit_text": text,
        "delete": False,
    }


async def _record_event(
    session: AsyncSession,
    *,
    signal_id: str,
    chat_id: str,
    event_type: str,
    previous_status: str,
    price: float | None,
) -> None:
    values: dict[str, Any] = {
        "signal_id": signal_id,
        "chat_id": chat_id,
        "event_type": event_type,
        "previous_status": previous_status,
        "price": Decimal(str(price)) if price is not None else None,
        "dispatch_status": "PENDING",
        "details": {},
    }
    if session.get_bind().dialect.name == "postgresql":
        stmt = (
            pg_insert(ShortTermSubscriptionEvent)
            .values(values)
            .on_conflict_do_nothing(constraint="uq_st_sub_event")
        )
        await session.execute(stmt)
        return
    existing = await session.scalar(
        select(ShortTermSubscriptionEvent.id).where(
            ShortTermSubscriptionEvent.signal_id == signal_id,
            ShortTermSubscriptionEvent.chat_id == chat_id,
            ShortTermSubscriptionEvent.event_type == event_type,
        )
    )
    if existing is None:
        session.add(ShortTermSubscriptionEvent(**values))


async def monitor_interactive_signals(
    database: Database,
    client: ToobitPublicClient,
    *,
    now: datetime | None = None,
    max_symbols: int = 24,
) -> dict[str, Any]:
    """Fetch one bounded 1m kline page per distinct entered symbol, then apply transitions in one tx."""
    now = aware(now or datetime.now(UTC))
    async with database.session() as session:
        targets = (
            await session.execute(
                select(
                    Contract.id,
                    Contract.symbol,
                    func.min(ShortTermSignalSubscription.bars_cursor),
                )
                .join(ShortTermSignal, ShortTermSignal.contract_id == Contract.id)
                .join(
                    ShortTermSignalSubscription,
                    ShortTermSignalSubscription.signal_id == ShortTermSignal.id,
                )
                .where(
                    ShortTermSignalSubscription.decision == "ENTERED",
                    ShortTermSignalSubscription.monitor_status.in_(ACTIVE_MONITOR_STATUSES),
                    ShortTermSignalSubscription.bars_cursor.is_not(None),
                )
                .group_by(Contract.id, Contract.symbol)
                .order_by(func.min(ShortTermSignalSubscription.bars_cursor).asc())
                .limit(max_symbols)
            )
        ).all()
    if not targets:
        return {"symbols": 0, "checked": 0, "transitions": 0}

    async def fetch(contract_id: int, symbol: str, cursor: datetime) -> tuple[int, list[Any]]:
        start = minute_floor(cursor)
        elapsed_min = max(0, int((minute_floor(now) - start).total_seconds() // 60))
        limit = min(1000, max(4, elapsed_min + 2))
        try:
            bars = await asyncio.wait_for(
                client.klines(
                    symbol,
                    "1m",
                    start_time=int(start.timestamp() * 1000),
                    limit=limit,
                    server_now=now,
                    priority=PRIORITY_CRITICAL,
                ),
                timeout=8.0,
            )
            return contract_id, bars
        except Exception:
            return contract_id, []

    fetched = dict(
        await asyncio.gather(*(fetch(cid, sym, cur) for cid, sym, cur in targets if cur is not None))
    )
    checked = transitions = 0
    touched_signals: set[str] = set()
    async with database.session() as session:
        for contract_id, _symbol, _cursor in targets:
            raw_bars = fetched.get(contract_id) or []
            if not raw_bars:
                continue
            bars = [
                (
                    aware(bar.open_time),
                    aware(bar.close_time),
                    float(bar.high),
                    float(bar.low),
                    float(bar.close),
                    bool(bar.is_closed),
                )
                for bar in raw_bars
            ]
            rows = (
                await session.execute(
                    select(ShortTermSignalSubscription, ShortTermSignal)
                    .join(ShortTermSignal, ShortTermSignal.id == ShortTermSignalSubscription.signal_id)
                    .where(
                        ShortTermSignal.contract_id == contract_id,
                        ShortTermSignalSubscription.decision == "ENTERED",
                        ShortTermSignalSubscription.monitor_status.in_(ACTIVE_MONITOR_STATUSES),
                    )
                    .with_for_update(of=ShortTermSignalSubscription, skip_locked=True)
                )
            ).all()
            for sub, signal in rows:
                if sub.bars_cursor is None or sub.entry_price is None:
                    continue
                checked += 1
                step = evaluate_subscription_bars(
                    direction=signal.direction,
                    stop_loss=float(signal.stop_loss),
                    targets=(
                        float(signal.tp1) if signal.tp1 is not None else None,
                        float(signal.tp2) if signal.tp2 is not None else None,
                        float(signal.tp3) if signal.tp3 is not None else None,
                    ),
                    entry_price=float(sub.entry_price),
                    highest_tp=int(sub.highest_tp or 0),
                    current_status=sub.monitor_status,
                    cursor=sub.bars_cursor,
                    bars=bars,
                    now=now,
                    expires_at=aware(signal.expires_at),
                )
                previous_status = sub.monitor_status
                changed = bool(step.events) or step.cursor != aware(sub.bars_cursor)
                if step.last_price is not None and (
                    changed
                    or sub.last_price is None
                    or (sub.updated_at is not None and now - aware(sub.updated_at) >= timedelta(minutes=1))
                ):
                    sub.last_price = Decimal(str(step.last_price))
                    changed = True
                if not changed:
                    continue
                sub.bars_cursor = step.cursor
                sub.highest_tp = step.highest_tp
                sub.monitor_status = step.status
                sub.updated_at = now
                if step.closed:
                    sub.closed_at = now
                running_prev = previous_status
                for event_type, event_price in step.events:
                    await _record_event(
                        session,
                        signal_id=signal.id,
                        chat_id=sub.chat_id,
                        event_type=event_type,
                        previous_status=running_prev,
                        price=event_price,
                    )
                    running_prev = event_type
                transitions += len(step.events)
                touched_signals.add(signal.id)
        for signal_id in touched_signals:
            await _close_signal_if_unattended(session, signal_id, now)
    return {"symbols": len(targets), "checked": checked, "transitions": transitions}


async def _send_reply_once(
    settings: Settings, chat_id: int, reply_to_message_id: int, text: str
) -> tuple[str, str | None, str | None]:
    """Send an audible threaded reply with ZERO open DB session/transaction."""
    import httpx

    from titan.modules.notifications.telegram import (
        _last_chat_send,
        _safe_error,
        _send_lock,
        _telegram_http_error,
    )

    if not settings.telegram_enabled or not settings.telegram_bot_token:
        return "DISABLED", None, None
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_to_message_id": reply_to_message_id,
    }
    async with _send_lock:
        wait = 1.1 - (monotonic() - _last_chat_send.get(chat_id, 0.0))
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
                response = await client.post(
                    f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                    json=payload,
                )
            _last_chat_send[chat_id] = monotonic()
            if response.status_code >= 400:
                return (
                    "FAILED",
                    None,
                    _safe_error(RuntimeError(_telegram_http_error(response)), settings.telegram_bot_token),
                )
            body = response.json()
            if not body.get("ok"):
                return (
                    "FAILED",
                    None,
                    _safe_error(
                        RuntimeError(str(body.get("description", "Telegram send failed"))),
                        settings.telegram_bot_token,
                    ),
                )
            return "SENT", str(body.get("result", {}).get("message_id", "")), None
        except Exception as exc:
            return "FAILED", None, _safe_error(exc, settings.telegram_bot_token)


async def dispatch_interactive_events(
    database: Database,
    settings: Settings,
    *,
    limit: int = 20,
) -> dict[str, Any]:
    """Three-phase outbox: claim+commit -> Telegram HTTP (no DB) -> finalize+commit.

    Never holds ``FOR UPDATE`` or an open PostgreSQL transaction across Telegram HTTP.
    Stale ``DISPATCHING`` claims (>120s, e.g. worker crash mid-HTTP) are reclaimed safely;
    ``editMessageText`` is idempotent and the reply delivery row is deduped by origin msg id.
    """
    if limit < 1:
        raise ValueError("limit must be positive")
    now = datetime.now(UTC)
    stale_before = (now - timedelta(seconds=120)).isoformat()
    async with database.session() as session:
        stale = (
            await session.scalars(
                select(ShortTermSubscriptionEvent).where(
                    ShortTermSubscriptionEvent.dispatch_status == "DISPATCHING"
                )
            )
        ).all()
        for row in stale:
            claimed_raw = (row.details or {}).get("claimed_at")
            try:
                claimed = aware(datetime.fromisoformat(str(claimed_raw)))
            except (TypeError, ValueError):
                claimed = now - timedelta(seconds=121)
            if claimed.isoformat() <= stale_before:
                row.dispatch_status = "PENDING"
        ids = list(
            (
                await session.scalars(
                    select(ShortTermSubscriptionEvent.id)
                    .where(ShortTermSubscriptionEvent.dispatch_status == "PENDING")
                    .order_by(ShortTermSubscriptionEvent.id)
                    .limit(limit)
                )
            ).all()
        )

    results: list[str] = []
    for event_id in ids:
        # Phase 1: claim row + render texts + commit (releases all locks before HTTP).
        snap: dict[str, Any] | None = None
        async with database.session() as session:
            event = await session.scalar(
                select(ShortTermSubscriptionEvent)
                .where(
                    ShortTermSubscriptionEvent.id == event_id,
                    ShortTermSubscriptionEvent.dispatch_status == "PENDING",
                )
                .with_for_update(skip_locked=True)
            )
            if event is None:
                continue
            sub = await session.get(ShortTermSignalSubscription, (event.signal_id, event.chat_id))
            signal = await session.get(ShortTermSignal, event.signal_id)
            contract = await session.get(Contract, signal.contract_id) if signal is not None else None
            origin = (
                await session.get(TelegramDelivery, sub.origin_delivery_id)
                if sub is not None and sub.origin_delivery_id is not None
                else None
            )
            if (
                sub is None
                or signal is None
                or contract is None
                or origin is None
                or not origin.telegram_message_id
            ):
                event.dispatch_status = "SUPPRESSED"
                results.append("SUPPRESSED")
                continue
            base = _short_term_text(signal, contract.symbol, contract.tick_size)
            snap = {
                "signal_id": str(event.signal_id),
                "chat_id": int(event.chat_id),
                "msg_id": int(origin.telegram_message_id),
                "event_type": str(event.event_type),
                "symbol": str(contract.symbol),
                "main_text": tracked_text(base, signal, sub, tick_size=contract.tick_size),
                "reply_text": outcome_reply_text(
                    signal,
                    contract,
                    sub,
                    event.event_type,
                    float(event.price) if event.price is not None else None,
                ),
            }
            event.dispatch_status = "DISPATCHING"
            event.details = {**(event.details or {}), "claimed_at": now.isoformat()}
            await session.commit()

        # Phase 2: pure Telegram HTTP with NO DB session, transaction, or row lock open.
        chat_id = int(snap["chat_id"])
        msg_id = int(snap["msg_id"])
        edit_state = await edit_telegram_message(settings, chat_id, msg_id, str(snap["main_text"]))
        reply_state: str | None = None
        reply_msg_id: str | None = None
        reply_error: str | None = None
        if edit_state in {"EDITED", "UNCHANGED"}:
            reply_state, reply_msg_id, reply_error = await _send_reply_once(
                settings, chat_id, msg_id, str(snap["reply_text"])
            )

        # Phase 3: persist reply delivery outbox record + finalize event status.
        async with database.session() as session:
            event = await session.get(ShortTermSubscriptionEvent, event_id)
            if event is None:
                continue
            if edit_state == "RETRY":
                event.dispatch_status = "PENDING"
                results.append("RETRY")
                continue
            if edit_state in {"DISABLED", "NOT_FOUND"}:
                event.dispatch_status = "SUPPRESSED"
                results.append("DISABLED" if edit_state == "DISABLED" else "ORIGINAL_MESSAGE_NOT_FOUND")
                continue
            key = f"st-user-event:{snap['signal_id']}:{chat_id}:{snap['event_type']}"
            dedupe_key = f"{key}:{chat_id}"
            delivery = await session.scalar(
                select(TelegramDelivery).where(TelegramDelivery.dedupe_key == dedupe_key)
            )
            outbox_payload = {
                "signal_id": snap["signal_id"],
                "event_type": snap["event_type"],
                "symbol": snap["symbol"],
                "_text": snap["reply_text"],
                "reply_to_message_id": msg_id,
            }
            if delivery is None:
                delivery = TelegramDelivery(
                    dedupe_key=dedupe_key,
                    chat_id=str(chat_id),
                    message_type="SHORT_TERM_INTERACTIVE_OUTCOME",
                    payload=outbox_payload,
                    status="PENDING",
                    attempts=0,
                )
                session.add(delivery)
            delivery.payload = outbox_payload
            if reply_state == "SENT":
                delivery.status = "SENT"
                delivery.attempts = int(delivery.attempts or 0) + 1
                delivery.telegram_message_id = reply_msg_id
                delivery.sent_at = datetime.now(UTC)
                delivery.error = None
            else:
                if delivery.status != "SENT":
                    delivery.status = "FAILED" if reply_state == "FAILED" else "CANCELLED"
                    delivery.attempts = int(delivery.attempts or 0) + 1
                    delivery.error = reply_error or "Reply send skipped"
            # Main message is now updated in place; any reply transport failure is retried
            # independently by retry_failed_deliveries without re-editing or duplicating.
            event.dispatch_status = "DISPATCHED"
            results.append("SENT" if reply_state == "SENT" else str(reply_state))
    return {"examined": len(ids), "results": results}


__all__ = [
    "ACTIVE_MONITOR_STATUSES",
    "TERMINAL_MONITOR_STATUSES",
    "LiveGuardResult",
    "MonitorStep",
    "decision_deadline",
    "dispatch_interactive_events",
    "ensure_subscriptions",
    "evaluate_live_entry_price",
    "evaluate_subscription_bars",
    "is_interactive",
    "monitor_interactive_signals",
    "offer_text",
    "outcome_reply_text",
    "parse_signal_callback",
    "resolve_user_decision",
    "signal_keyboard",
    "sweep_expired_decisions",
    "tracked_text",
]
