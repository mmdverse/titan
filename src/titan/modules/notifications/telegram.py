import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from time import monotonic
from typing import Any

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import (
    ATLAlert,
    Contract,
    MarketAnomaly,
    MarketCondition,
    NotificationSetting,
    ShortTermSignal,
    Signal,
    TelegramDelivery,
)
from titan.modules.notifications.templates import (
    atl_message,
    market_message,
    signal_message,
    signal_outcome,
    symbol_fa,
    technical_name_fa,
    timeframe_fa,
)

CATEGORIES = ("TRADE_SIGNALS", "MARKET_ANOMALIES", "ATL_ALERTS")
DELIVERY_CATEGORIES = {
    "SIGNAL": "TRADE_SIGNALS",
    "SHORT_TERM_SIGNAL": "TRADE_SIGNALS",
    "SHORT_TERM_WARNING": "TRADE_SIGNALS",
    "SHORT_TERM_OUTCOME": "TRADE_SIGNALS",
    "PAPER_TRADE": "TRADE_SIGNALS",
    "FLOOR_ALERT": "FLOOR_ALERTS",
    "ATL_ALERT": "ATL_ALERTS",
    "MARKET_ANOMALY": "MARKET_ANOMALIES",
    "MARKET_CONDITION": "MARKET_ANOMALIES",
}
_send_lock = asyncio.Lock()
_last_chat_send: dict[int, float] = {}


class _ExpiredSignal(Exception):
    """Do not send a signal after its actionable window."""


class _DeferredSignal(Exception):
    """Market data is temporarily insufficient for a safe send."""


def _safe_error(exc: Exception, token: str) -> str:
    """Avoid persisting the Telegram bot token embedded in HTTPX request URLs."""
    text = str(exc)
    if token:
        text = text.replace(token, "[REDACTED]")
    return text[:1000]


def _telegram_http_error(response: httpx.Response) -> str:
    """Classify known Telegram errors without storing response text or credentials."""
    try:
        description = str(response.json().get("description", "")).lower()
    except (ValueError, AttributeError):
        description = ""
    reasons = (
        ("parse entities", "parse_entities"),
        ("message to be replied not found", "reply_not_found"),
        ("reply message not found", "reply_not_found"),
        ("message thread not found", "thread_not_found"),
        ("chat not found", "chat_not_found"),
        ("message is too long", "message_too_long"),
        ("not enough rights", "insufficient_rights"),
        ("bot was blocked", "bot_blocked"),
        ("too many requests", "rate_limited"),
    )
    reason = next((name for phrase, name in reasons if phrase in description), "unclassified")
    return f"Telegram HTTP {response.status_code}: {reason}"


async def get_notification_settings(
    session: AsyncSession, settings: Settings
) -> dict[str, NotificationSetting]:
    rows = (
        await session.scalars(select(NotificationSetting).where(NotificationSetting.category.in_(CATEGORIES)))
    ).all()
    result = {row.category: row for row in rows}
    for category in CATEGORIES:
        if category not in result:
            row = NotificationSetting(
                category=category,
                enabled=bool(settings.telegram_enabled) and category != "ATL_ALERTS",
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=list(settings.telegram_chat_ids),
            )
            session.add(row)
            result[category] = row
    await session.flush()
    return result


def notification_dict(row: NotificationSetting) -> dict[str, Any]:
    return {
        "category": row.category,
        "enabled": row.enabled,
        "sensitivity": row.sensitivity,
        "min_score": float(row.min_score),
        "timeframes": list(row.timeframes or []),
        "stages": list(row.stages or []),
        "chat_ids": list(row.chat_ids or []),
        "independent_channel": True,
    }


def _signal_text(signal: Signal, symbol: str, tick_size: Any = None) -> str:
    return signal_message(
        direction=signal.direction,
        symbol=symbol,
        timeframe=signal.timeframe,
        entry_low=signal.entry_low,
        entry_high=signal.entry_high,
        targets=[signal.tp1, signal.tp2, signal.tp3],
        stop=signal.stop_loss,
        risk_reward=signal.risk_reward,
        score=signal.signal_score,
        issued_at=signal.created_at or signal.data_timestamp,
        expires_at=signal.expires_at,
        tick_size=tick_size,
        score_scale=1.0,
    )


def _origin_reply_map(deliveries: Sequence[TelegramDelivery], targets: list[int]) -> dict[int, int]:
    by_chat: dict[int, int] = {}
    for row in deliveries:
        if row.telegram_message_id:
            by_chat[int(row.chat_id)] = int(row.telegram_message_id)
    return {chat_id: by_chat[chat_id] for chat_id in targets if chat_id in by_chat}


async def _deliver(
    session: AsyncSession,
    settings: Settings,
    *,
    dedupe_key: str,
    message_type: str,
    text: str,
    payload: dict[str, Any],
    chat_ids: list[int] | None = None,
    reply_to_by_chat: dict[int, int] | None = None,
) -> dict[str, Any]:
    if message_type == "FLOOR_ALERT":
        return {"status": "DISABLED", "reason": "floor market engine retired"}
    if not settings.telegram_enabled:
        return {"status": "DISABLED"}
    targets = list(settings.telegram_chat_ids if chat_ids is None else chat_ids)
    if not targets:
        return {"status": "DISABLED", "reason": "No chat ids configured for category"}
    results: list[dict[str, Any]] = []
    # Telegram HTTP must finish well inside PostgreSQL's 15s idle_in_transaction_session_timeout:
    # callers hold transaction-scoped advisory locks (pg_advisory_xact_lock) across _deliver, so
    # we must NOT commit mid-flight and must never sleep 30s+ on 429 while holding _send_lock or
    # an open DB transaction. Longer rate-limit backoffs are deferred to retry_failed_deliveries
    # (60s outbox tick, attempts < 6).
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
        for chat_id in targets:
            # Acquire _send_lock before running any SQL in _deliver so lock waiters never start
            # a new transaction on this session while blocked behind another send.
            async with _send_lock:
                key = f"{dedupe_key}:{chat_id}"
                existing = await session.scalar(
                    select(TelegramDelivery).where(TelegramDelivery.dedupe_key == key)
                )
                if existing is not None and existing.status == "SENT":
                    results.append({"chat_id": chat_id, "status": "DUPLICATE"})
                    continue
                delivery = existing or TelegramDelivery(
                    dedupe_key=key,
                    chat_id=str(chat_id),
                    message_type=message_type,
                    payload=payload,
                    status="PENDING",
                    attempts=0,
                )
                if existing is None:
                    session.add(delivery)
                delivery.attempts += 1
                reply_to_message_id = (reply_to_by_chat or {}).get(chat_id)
                delivery.payload = {
                    **payload,
                    "_text": text,
                    **({"reply_to_message_id": reply_to_message_id} if reply_to_message_id else {}),
                }
                try:
                    body: dict[str, Any] | None = None
                    for attempt in range(2):
                        wait = 1.1 - (monotonic() - _last_chat_send.get(chat_id, 0.0))
                        if wait > 0:
                            await asyncio.sleep(wait)
                        if message_type == "SHORT_TERM_SIGNAL":
                            signal_id = payload.get("signal_id")
                            signal = await session.get(ShortTermSignal, signal_id) if signal_id else None
                            if signal is None:
                                raise _ExpiredSignal("signal missing")
                            await session.refresh(signal)
                            deadline = signal.expires_at
                            if deadline.tzinfo is None:
                                deadline = deadline.replace(tzinfo=UTC)
                            if signal.status != "NEW" or datetime.now(tz=UTC) >= deadline:
                                raise _ExpiredSignal("entry expired or signal no longer new")
                            if (signal.context or {}).get("selection_queue_v1"):
                                from titan.modules.short_term.delivery_guard import (
                                    check_candidate_for_delivery,
                                )

                                validity = await check_candidate_for_delivery(session, signal)
                                if validity == "INVALID":
                                    raise _ExpiredSignal("entry no longer actionable")
                                if validity == "DEFER":
                                    raise _DeferredSignal("market data incomplete or stale")
                                from titan.db.models import ShortTermSelectionCandidate
                                from titan.modules.short_term.selection import reserve_direction_slot

                                queued = await session.get(ShortTermSelectionCandidate, signal.id)
                                if queued is None or queued.state not in {"SELECTED", "DISPATCHED"}:
                                    raise _ExpiredSignal("signal not selected")
                                if not await reserve_direction_slot(session, queued, signal, wait=False):
                                    raise _DeferredSignal("directional rate limit")
                        send_payload: dict[str, Any] = {
                            "chat_id": chat_id,
                            "text": text,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True,
                        }
                        if reply_to_message_id:
                            send_payload["reply_to_message_id"] = reply_to_message_id
                        response = await client.post(
                            f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                            json=send_payload,
                        )
                        _last_chat_send[chat_id] = monotonic()
                        if response.status_code == 429:
                            try:
                                retry_after = int(
                                    response.json().get("parameters", {}).get("retry_after", 30)
                                )
                            except (ValueError, TypeError):
                                retry_after = 30
                            if attempt == 0 and retry_after <= 2:
                                await asyncio.sleep(max(retry_after, 1) + 0.2)
                                continue
                            # Defer longer flood-waits to the 60s outbox retry tick instead of
                            # holding an open DB transaction + advisory lock across a 30s sleep.
                            raise RuntimeError("Telegram HTTP 429: rate_limited")
                        if response.status_code >= 400:
                            raise RuntimeError(_telegram_http_error(response))
                        response.raise_for_status()
                        response_body = response.json()
                        if not response_body.get("ok"):
                            raise RuntimeError(str(response_body.get("description", "Telegram send failed")))
                        body = response_body
                        break
                    if body is None:
                        raise RuntimeError("Telegram send retries exhausted")
                    delivery.status = "SENT"
                    delivery.sent_at = datetime.now(tz=UTC)
                    delivery.telegram_message_id = str(body.get("result", {}).get("message_id", ""))
                    delivery.error = None
                    results.append({"chat_id": chat_id, "status": "SENT"})
                except _ExpiredSignal as exc:
                    delivery.status = "CANCELLED"
                    delivery.error = str(exc)
                    results.append({"chat_id": chat_id, "status": "CANCELLED"})
                except Exception as exc:
                    error = _safe_error(exc, settings.telegram_bot_token)
                    delivery.status = "FAILED"
                    delivery.error = error
                    results.append({"chat_id": chat_id, "status": "FAILED", "error": error})
    await session.flush()
    return {"status": "PROCESSED", "deliveries": results}


async def notify_signal(
    session: AsyncSession, settings: Settings, signal: Signal, symbol: str
) -> dict[str, Any]:
    category = await session.scalar(
        select(NotificationSetting).where(NotificationSetting.category == "TRADE_SIGNALS")
    )
    if category is not None and not category.enabled:
        return {"status": "DISABLED", "category": "TRADE_SIGNALS"}
    contract = await session.get(Contract, signal.contract_id)
    return await _deliver(
        session,
        settings,
        dedupe_key=f"signal:{signal.id}",
        message_type="SIGNAL",
        text=_signal_text(signal, symbol, contract.tick_size if contract is not None else None),
        payload={"signal_id": signal.id, "symbol": symbol, "direction": signal.direction},
        chat_ids=(list(category.chat_ids or settings.telegram_chat_ids) if category is not None else None),
    )


async def notify_atl_alert(session: AsyncSession, settings: Settings, alert_id: int) -> dict[str, Any]:
    row = await session.get(ATLAlert, alert_id)
    if row is None:
        return {"status": "NOT_FOUND"}
    contract = await session.get(Contract, row.contract_id)
    if contract is None:
        return {"status": "NOT_FOUND"}
    category = (await get_notification_settings(session, settings))["ATL_ALERTS"]
    if not category.enabled:
        return {"status": "DISABLED", "category": "ATL_ALERTS"}
    text = atl_message(
        event_type=row.event_type,
        symbol=contract.symbol,
        current_price=row.current_price,
        previous_atl=row.previous_atl,
        new_atl=row.new_atl,
        history_first_at=row.history_first_at,
        history_complete=row.history_is_complete,
        timeframe=row.timeframe,
        tick_size=contract.tick_size,
        penetration_low=(row.details or {}).get("penetration_low"),
    )
    result = await _deliver(
        session,
        settings,
        dedupe_key=f"atl-alert:{row.event_key}",
        message_type="ATL_ALERT",
        text=text,
        payload={"alert_id": row.id, "contract_id": row.contract_id, "event_type": row.event_type},
        chat_ids=list(category.chat_ids or settings.telegram_chat_ids),
    )
    if any(item.get("status") == "SENT" for item in result.get("deliveries", [])):
        row.notified_at = datetime.now(tz=UTC)
        await session.flush()
    return result


async def notify_anomaly(session: AsyncSession, settings: Settings, anomaly_id: int) -> dict[str, Any]:
    row = await session.get(MarketAnomaly, anomaly_id)
    if row is None:
        return {"status": "NOT_FOUND"}
    contract = await session.get(Contract, row.contract_id)
    if contract is None:
        return {"status": "NOT_FOUND"}
    categories = await get_notification_settings(session, settings)
    category = categories["MARKET_ANOMALIES"]
    if not category.enabled:
        return {"status": "DISABLED", "category": "MARKET_ANOMALIES"}
    if float(row.score) < float(category.min_score):
        return {"status": "FILTERED", "reason": "score"}
    text = market_message(
        "⚠️ ناهنجاری بازار",
        [
            f"ارز: {contract.symbol}",
            f"نوع: {technical_name_fa(row.anomaly_type)}",
            f"شدت: {technical_name_fa(row.severity)}",
            f"امتیاز: {float(row.score):.1f} از ۱۰۰",
        ],
    )
    result = await _deliver(
        session,
        settings,
        dedupe_key=f"anomaly:{row.id}",
        message_type="MARKET_ANOMALY",
        text=text,
        payload={"anomaly_id": row.id, "symbol": contract.symbol, "type": row.anomaly_type},
        chat_ids=list(category.chat_ids or settings.telegram_chat_ids),
    )
    if any(item.get("status") == "SENT" for item in result.get("deliveries", [])):
        row.notified_at = datetime.now(tz=UTC)
    return result


def _short_term_text(signal: ShortTermSignal, symbol: str, tick_size: Any = None) -> str:
    return signal_message(
        direction=signal.direction,
        symbol=symbol,
        timeframe=signal.timeframe,
        entry_low=signal.entry_low,
        entry_high=signal.entry_high,
        targets=[signal.tp1, signal.tp2, signal.tp3],
        stop=signal.stop_loss,
        risk_reward=signal.risk_reward,
        score=signal.score,
        issued_at=signal.signal_time,
        expires_at=signal.expires_at,
        tick_size=tick_size,
        score_scale=100.0,
    ) + (
        "\n\n⏳ مهلت بالا فقط برای ورود است؛ پس از ورود، اهداف و حد ضرر جداگانه پیگیری می‌شوند."
        " زمان صدور، زمان بسته‌شدن کندل مبنای سیگنال است."
        if (signal.context or {}).get("entry_policy") == "INVALIDATION_OR_24H_V1"
        else ""
    )


async def notify_market_condition(
    session: AsyncSession, settings: Settings, condition_id: int
) -> dict[str, Any]:
    row = await session.get(MarketCondition, condition_id)
    if row is None:
        return {"status": "NOT_FOUND"}
    categories = await get_notification_settings(session, settings)
    category = categories["MARKET_ANOMALIES"]
    if not category.enabled:
        return {"status": "DISABLED", "category": "MARKET_ANOMALIES"}
    if float(row.score) < float(category.min_score):
        return {"status": "FILTERED", "reason": "score"}
    text = market_message(
        "📊 وضعیت کلی بازار",
        [
            f"شرط بازار: {technical_name_fa(row.condition_type)}",
            f"شدت: {technical_name_fa(row.severity)}",
            f"امتیاز: {float(row.score):.1f} از ۱۰۰",
        ],
    )
    result = await _deliver(
        session,
        settings,
        dedupe_key=f"market-condition:{row.id}",
        message_type="MARKET_CONDITION",
        text=text,
        payload={
            "condition_id": row.id,
            "type": row.condition_type,
            "score": float(row.score),
        },
        chat_ids=list(category.chat_ids or settings.telegram_chat_ids),
    )
    if any(item.get("status") == "SENT" for item in result.get("deliveries", [])):
        row.notified_at = datetime.now(tz=UTC)
        await session.flush()
    return result


async def dispatch_market_conditions(
    session: AsyncSession, settings: Settings, condition_ids: list[int]
) -> list[dict[str, Any]]:
    return [await notify_market_condition(session, settings, item) for item in condition_ids]


async def _existing_signal_deliveries(
    session: AsyncSession, signal: ShortTermSignal, targets: list[int], *, wait: bool = True
) -> dict[int, tuple[ShortTermSignal, TelegramDelivery]] | None:
    """Find a still-tracked previously delivered signal for each recipient.

    A dedicated advisory lock serializes send decisions on PostgreSQL without
    locking contract ingestion. Retry batches use nonblocking acquisition to avoid
    cross-contract deadlocks. No internal signals or outcome tracking are removed. Same-direction signals take
    precedence if a recipient has several legacy active messages for this asset.
    """
    if not targets:
        return {}
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        key = func.hashtextextended(f"titan:signal-delivery:{signal.contract_id}", 0)
        if wait:
            await session.execute(select(func.pg_advisory_xact_lock(key)))
        elif not await session.scalar(select(func.pg_try_advisory_xact_lock(key))):
            return None
    now = datetime.now(tz=UTC)
    pairs = (
        await session.execute(
            select(ShortTermSignal, TelegramDelivery)
            .join(TelegramDelivery, TelegramDelivery.payload["signal_id"].as_string() == ShortTermSignal.id)
            .where(
                ShortTermSignal.contract_id == signal.contract_id,
                ShortTermSignal.id != signal.id,
                or_(
                    ShortTermSignal.status.in_(("ACTIVE", "TP1_HIT", "TP2_HIT")),
                    (ShortTermSignal.status == "NEW") & (ShortTermSignal.expires_at > now),
                ),
                TelegramDelivery.message_type == "SHORT_TERM_SIGNAL",
                TelegramDelivery.status == "SENT",
                TelegramDelivery.chat_id.in_([str(target) for target in targets]),
            )
            .order_by(TelegramDelivery.sent_at.desc(), TelegramDelivery.id.desc())
        )
    ).all()
    result: dict[int, tuple[ShortTermSignal, TelegramDelivery]] = {}
    for previous, delivery in pairs:
        chat = int(delivery.chat_id)
        current = result.get(chat)
        if current is None or (
            current[0].direction != signal.direction and previous.direction == signal.direction
        ):
            result[chat] = (previous, delivery)
    return result


async def _send_opposite_warning(
    session: AsyncSession,
    settings: Settings,
    signal: ShortTermSignal,
    previous: ShortTermSignal,
    delivery: TelegramDelivery,
    symbol: str,
) -> dict[str, Any]:
    chat_id = int(delivery.chat_id)
    direction = "لانگ" if signal.direction == "LONG" else "شورت"
    original = "لانگ" if previous.direction == "LONG" else "شورت"
    text = (
        "<b>⚠️ هشدار تغییر شرایط</b>\n\n"
        f"در {symbol_fa(symbol)} نشانهٔ {direction} در تایم‌فریم {timeframe_fa(signal.timeframe)} "
        f"بر خلاف سیگنال {original} قبلی دیده شد.\n"
        "این پیام سیگنال ورود جدید نیست؛ سیگنال قبلی همچنان جداگانه پیگیری می‌شود."
    )
    return await _deliver(
        session,
        settings,
        dedupe_key=f"short-term-warning:{previous.id}:{signal.direction}",
        message_type="SHORT_TERM_WARNING",
        text=text,
        payload={"signal_id": signal.id, "original_signal_id": previous.id, "direction": signal.direction},
        chat_ids=[chat_id],
        reply_to_by_chat=(
            {chat_id: int(delivery.telegram_message_id)} if delivery.telegram_message_id else None
        ),
    )


async def notify_short_term_signal(
    session: AsyncSession, settings: Settings, signal_id: str
) -> dict[str, Any]:
    row = await session.get(ShortTermSignal, signal_id)
    if row is None:
        return {"status": "NOT_FOUND"}
    expires = row.expires_at.replace(tzinfo=UTC) if row.expires_at.tzinfo is None else row.expires_at
    if row.status != "NEW" or datetime.now(tz=UTC) >= expires:
        return {"status": "FILTERED", "reason": "entry_opportunity_expired_or_not_new"}
    if (row.context or {}).get("selection_queue_v1"):
        from titan.db.models import ShortTermSelectionCandidate

        queued = await session.get(ShortTermSelectionCandidate, row.id)
        if queued is None or queued.state != "SELECTED":
            return {"status": "FILTERED", "reason": "not_selected"}
    contract = await session.get(Contract, row.contract_id)
    if contract is None:
        return {"status": "NOT_FOUND"}
    categories = await get_notification_settings(session, settings)
    category = categories["TRADE_SIGNALS"]
    if not category.enabled:
        return {"status": "DISABLED", "category": "TRADE_SIGNALS"}
    if float(row.score) < float(category.min_score):
        return {"status": "FILTERED", "reason": "score"}
    if category.timeframes and row.timeframe not in category.timeframes:
        return {"status": "FILTERED", "reason": "timeframe"}
    if category.stages and row.status not in category.stages:
        return {"status": "FILTERED", "reason": "stage"}
    targets = list(category.chat_ids or settings.telegram_chat_ids)
    existing = await _existing_signal_deliveries(session, row, targets)
    assert existing is not None  # blocking acquisition
    new_targets: list[int] = []
    suppressed: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for chat_id in targets:
        previous_delivery = existing.get(chat_id)
        if previous_delivery is None:
            new_targets.append(chat_id)
            continue
        previous, delivery = previous_delivery
        if previous.direction == row.direction:
            suppressed.append({"chat_id": chat_id, "status": "SUPPRESSED_DUPLICATE"})
        else:
            warnings.append(
                await _send_opposite_warning(session, settings, row, previous, delivery, contract.symbol)
            )
            suppressed.append({"chat_id": chat_id, "status": "OPPOSITE_WARNING"})
    result: dict[str, Any] = (
        await _deliver(
            session,
            settings,
            dedupe_key=f"short-term:{row.id}",
            message_type="SHORT_TERM_SIGNAL",
            text=_short_term_text(row, contract.symbol, contract.tick_size),
            payload={
                "signal_id": row.id,
                "symbol": contract.symbol,
                "direction": row.direction,
                "timeframe": row.timeframe,
                "setup": row.setup,
                "score": float(row.score),
            },
            chat_ids=new_targets,
        )
        if new_targets
        else {"status": "PROCESSED", "deliveries": []}
    )
    result.setdefault("deliveries", []).extend(suppressed)
    result["warnings"] = warnings
    if any(item.get("status") == "SENT" for item in result.get("deliveries", [])):
        sent_rows = (
            await session.scalars(
                select(TelegramDelivery).where(
                    TelegramDelivery.message_type == "SHORT_TERM_SIGNAL",
                    TelegramDelivery.dedupe_key.like(f"short-term:{row.id}:%"),
                    TelegramDelivery.status == "SENT",
                    TelegramDelivery.sent_at.is_not(None),
                )
            )
        ).all()
        sent_times = [delivery.sent_at for delivery in sent_rows if delivery.sent_at is not None]
        if sent_times:
            row.notified_at = min(sent_times)
        await session.flush()
    return result


async def dispatch_short_term_signals(
    session: AsyncSession, settings: Settings, signal_ids: list[str]
) -> list[dict[str, Any]]:
    return [await notify_short_term_signal(session, settings, signal_id) for signal_id in signal_ids]


def _short_term_outcome_text(row: ShortTermSignal, contract: Contract, status: str) -> str:
    prices = {"TP1_HIT": row.tp1, "TP2_HIT": row.tp2, "TP3_HIT": row.tp3, "STOPPED": row.stop_loss}
    return signal_outcome(
        direction=row.direction,
        symbol=contract.symbol,
        event=status,
        exit_price=prices.get(status),
        timeframe=row.timeframe,
        tick_size=contract.tick_size,
        uncertain_entry=(
            bool((row.context or {}).get("lifecycle_uncertain_entry"))
            or "lifecycle_checkpoint_v1" not in (row.context or {})
        ),
    )


async def notify_short_term_transition(
    session: AsyncSession,
    settings: Settings,
    *,
    signal_id: str,
    previous_status: str,
    status: str,
) -> dict[str, Any]:
    allowed = {"ACTIVE", "TP1_HIT", "TP2_HIT", "TP3_HIT", "STOPPED", "EXPIRED", "INVALIDATED"}
    if status not in allowed:
        return {"status": "IGNORED", "reason": "non-notifiable lifecycle transition"}
    row = await session.get(ShortTermSignal, signal_id)
    if row is None:
        return {"status": "NOT_FOUND"}
    contract = await session.get(Contract, row.contract_id)
    if contract is None:
        return {"status": "NOT_FOUND"}
    category = await session.scalar(
        select(NotificationSetting).where(NotificationSetting.category == "TRADE_SIGNALS")
    )
    if category is not None and not category.enabled:
        return {"status": "DISABLED", "category": "TRADE_SIGNALS"}
    origin_rows = (
        await session.scalars(
            select(TelegramDelivery).where(
                TelegramDelivery.dedupe_key.like(f"short-term:{row.id}:%"),
                TelegramDelivery.message_type == "SHORT_TERM_SIGNAL",
                TelegramDelivery.status == "SENT",
            )
        )
    ).all()
    targets = (
        list(category.chat_ids or settings.telegram_chat_ids)
        if category is not None
        else list(settings.telegram_chat_ids)
    )
    reply_map = _origin_reply_map(origin_rows, targets)
    if not reply_map:
        return {"status": "ORIGINAL_MESSAGE_NOT_FOUND"}
    targets = list(reply_map)
    return await _deliver(
        session,
        settings,
        dedupe_key=f"short-term-event:{row.id}:{status}",
        message_type="SHORT_TERM_OUTCOME",
        text=_short_term_outcome_text(row, contract, status),
        payload={
            "signal_id": row.id,
            "symbol": contract.symbol,
            "previous_status": previous_status,
            "status": status,
        },
        chat_ids=targets,
        reply_to_by_chat=_origin_reply_map(origin_rows, targets),
    )


async def notify_trade_event(
    session: AsyncSession,
    settings: Settings,
    *,
    trade_id: int,
    symbol: str,
    event_type: str,
    details: dict[str, Any],
    signal_id: str | None = None,
) -> dict[str, Any]:
    category = await session.scalar(
        select(NotificationSetting).where(NotificationSetting.category == "TRADE_SIGNALS")
    )
    if category is not None and not category.enabled:
        return {"status": "DISABLED", "category": "TRADE_SIGNALS"}
    targets = (
        list(category.chat_ids or settings.telegram_chat_ids)
        if category is not None
        else list(settings.telegram_chat_ids)
    )
    origin_rows: list[TelegramDelivery] = []
    outcome_tick_size = None
    if signal_id:
        signal_row = await session.get(Signal, signal_id)
        signal_contract = await session.get(Contract, signal_row.contract_id) if signal_row else None
        outcome_tick_size = signal_contract.tick_size if signal_contract is not None else None
        origin_rows = list(
            (
                await session.scalars(
                    select(TelegramDelivery).where(
                        TelegramDelivery.dedupe_key.like(f"signal:{signal_id}:%"),
                        TelegramDelivery.message_type == "SIGNAL",
                        TelegramDelivery.status == "SENT",
                    )
                )
            ).all()
        )
    reply_map = _origin_reply_map(origin_rows, targets)
    if not reply_map:
        return {"status": "ORIGINAL_MESSAGE_NOT_FOUND"}
    targets = list(reply_map)
    exit_price = details.get("price", details.get("exit_price"))
    text = signal_outcome(
        direction=str(details.get("direction", "LONG")),
        symbol=symbol,
        event=event_type,
        exit_price=exit_price,
        realized_pnl=details.get("net_pnl_final", details.get("net_pnl")),
        final=bool(details.get("final")),
        tick_size=outcome_tick_size,
    )
    return await _deliver(
        session,
        settings,
        dedupe_key=(
            f"signal-outcome:{signal_id}:{event_type}" if signal_id else f"trade:{trade_id}:{event_type}"
        ),
        message_type="PAPER_TRADE",
        text=text,
        payload={
            "trade_id": trade_id,
            "signal_id": signal_id,
            "symbol": symbol,
            "event_type": event_type,
            **details,
        },
        chat_ids=targets,
        reply_to_by_chat=_origin_reply_map(origin_rows, targets),
    )


async def retry_failed_deliveries(
    session: AsyncSession, settings: Settings, *, limit: int = 10
) -> dict[str, int]:
    rows = (
        await session.scalars(
            select(TelegramDelivery)
            .where(
                TelegramDelivery.status == "FAILED",
                TelegramDelivery.attempts < 6,
                # Telegram explicitly rejected the original reply target. Repeating
                # the same reply cannot restore it, and sending without a reply
                # would break the user's threading requirement. Retain the failure.
                or_(
                    TelegramDelivery.error.is_(None),
                    TelegramDelivery.error != "Telegram HTTP 400: reply_not_found",
                ),
            )
            .order_by(TelegramDelivery.created_at)
            .limit(max(1, limit * 3))
            .with_for_update(skip_locked=True)
        )
    ).all()
    attempted = 0
    sent = 0
    for delivery in rows:
        if delivery.message_type == "FLOOR_ALERT":
            delivery.status = "CANCELLED"
            delivery.error = "Floor market engine retired"
            continue
        signal: ShortTermSignal | None = None
        category_name = DELIVERY_CATEGORIES.get(delivery.message_type)
        if category_name is not None:
            category = await session.scalar(
                select(NotificationSetting).where(NotificationSetting.category == category_name)
            )
            if category is not None and not category.enabled:
                delivery.status = "CANCELLED"
                delivery.error = "Notification category disabled"
                continue
        if delivery.message_type == "SHORT_TERM_SIGNAL":
            signal_id = (delivery.payload or {}).get("signal_id")
            signal = await session.get(ShortTermSignal, signal_id) if signal_id else None
            expires = signal.expires_at if signal else None
            if expires is not None and expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            if signal is None or signal.status != "NEW" or expires is None or datetime.now(tz=UTC) >= expires:
                delivery.status = "CANCELLED"
                delivery.error = "Entry opportunity expired or no longer new"
                continue
            if (signal.context or {}).get("selection_queue_v1"):
                from titan.db.models import ShortTermSelectionCandidate
                from titan.modules.short_term.delivery_guard import check_candidate_for_delivery
                from titan.modules.short_term.selection import reserve_direction_slot

                queued = await session.scalar(
                    select(ShortTermSelectionCandidate)
                    .where(ShortTermSelectionCandidate.signal_id == signal.id)
                    .with_for_update(skip_locked=True)
                )
                if queued is None or queued.state != "DISPATCHED":
                    continue
                signal = await session.scalar(
                    select(ShortTermSignal)
                    .where(ShortTermSignal.id == signal.id)
                    .with_for_update(skip_locked=True)
                )
                if signal is None:
                    continue
                check = await check_candidate_for_delivery(session, signal)
                if check == "DEFER":
                    continue
                if check == "INVALID":
                    delivery.status = "CANCELLED"
                    delivery.error = "Entry no longer actionable before retry"
                    continue
                if not await reserve_direction_slot(session, queued, signal, wait=False):
                    continue
            existing = await _existing_signal_deliveries(session, signal, [int(delivery.chat_id)], wait=False)
            if existing is None:
                continue  # another transaction owns this contract; retry on the next run
            prior = existing.get(int(delivery.chat_id))
            if prior is not None:
                previous, original = prior
                if previous.direction != signal.direction:
                    contract = await session.get(Contract, signal.contract_id)
                    if contract is not None:
                        await _send_opposite_warning(
                            session, settings, signal, previous, original, contract.symbol
                        )
                delivery.status = "CANCELLED"
                delivery.error = "Existing tracked signal for this asset and recipient"
                continue
        if delivery.message_type == "SHORT_TERM_WARNING":
            parent_id = (delivery.payload or {}).get("original_signal_id")
            new_id = (delivery.payload or {}).get("signal_id")
            parent = await session.get(ShortTermSignal, parent_id) if parent_id else None
            candidate = await session.get(ShortTermSignal, new_id) if new_id else None
            category = await session.scalar(
                select(NotificationSetting).where(NotificationSetting.category == "TRADE_SIGNALS")
            )
            if (
                parent is None
                or parent.status not in {"NEW", "ACTIVE", "TP1_HIT", "TP2_HIT"}
                or candidate is None
                or candidate.status != "NEW"
                or (category is not None and not category.enabled)
            ):
                delivery.status = "CANCELLED"
                delivery.error = "Warning is no longer applicable"
                continue
            parent_deadline = (
                parent.expires_at.replace(tzinfo=UTC)
                if parent.expires_at.tzinfo is None
                else parent.expires_at
            )
            candidate_deadline = (
                candidate.expires_at.replace(tzinfo=UTC)
                if candidate.expires_at.tzinfo is None
                else candidate.expires_at
            )
            if (parent.status == "NEW" and datetime.now(tz=UTC) >= parent_deadline) or datetime.now(
                tz=UTC
            ) >= candidate_deadline:
                delivery.status = "CANCELLED"
                delivery.error = "Warning entry window expired"
                continue
        text = (delivery.payload or {}).get("_text")
        reply_to = (delivery.payload or {}).get("reply_to_message_id")
        if delivery.message_type == "SHORT_TERM_OUTCOME":
            payload = delivery.payload or {}
            outcome_id = payload.get("signal_id")
            outcome_signal = await session.get(ShortTermSignal, outcome_id) if outcome_id else None
            status = payload.get("status")
            valid_statuses = {"ACTIVE", "TP1_HIT", "TP2_HIT", "TP3_HIT", "STOPPED", "EXPIRED", "INVALIDATED"}
            origin = await session.scalar(
                select(TelegramDelivery).where(
                    TelegramDelivery.dedupe_key == f"short-term:{outcome_id}:{delivery.chat_id}",
                    TelegramDelivery.message_type == "SHORT_TERM_SIGNAL",
                    TelegramDelivery.status == "SENT",
                )
            )
            contract = await session.get(Contract, outcome_signal.contract_id) if outcome_signal else None
            if (
                outcome_signal is None
                or contract is None
                or status not in valid_statuses
                or origin is None
                or not origin.telegram_message_id
                or reply_to is None
                or str(reply_to) != origin.telegram_message_id
            ):
                delivery.status = "CANCELLED"
                delivery.error = "Original reply target or outcome unavailable"
                continue
            # Stored retry text can predate uncertainty fixes. Rebuild it from
            # the current signal instead of resending a misleading old claim.
            text = _short_term_outcome_text(outcome_signal, contract, status)
        if not text:
            continue
        base_key = delivery.dedupe_key.rsplit(":", 1)[0]
        result = await _deliver(
            session,
            settings,
            dedupe_key=base_key,
            message_type=delivery.message_type,
            text=str(text),
            payload=dict(delivery.payload or {}),
            chat_ids=[int(delivery.chat_id)],
            reply_to_by_chat=({int(delivery.chat_id): int(reply_to)} if reply_to is not None else None),
        )
        attempted += 1
        delivered = sum(1 for item in result.get("deliveries", []) if item.get("status") == "SENT")
        sent += delivered
        if delivered and signal is not None and signal.notified_at is None:
            signal.notified_at = delivery.sent_at or datetime.now(tz=UTC)
        if attempted >= limit:
            break
    return {"attempted": attempted, "sent": sent}


async def dispatch_atl_alerts(
    session: AsyncSession, settings: Settings, alert_ids: list[int]
) -> list[dict[str, Any]]:
    return [await notify_atl_alert(session, settings, alert_id) for alert_id in alert_ids]


async def dispatch_anomalies(
    session: AsyncSession, settings: Settings, anomaly_ids: list[int]
) -> list[dict[str, Any]]:
    return [await notify_anomaly(session, settings, anomaly_id) for anomaly_id in anomaly_ids]


__all__ = [
    "CATEGORIES",
    "dispatch_anomalies",
    "dispatch_atl_alerts",
    "dispatch_market_conditions",
    "dispatch_short_term_signals",
    "get_notification_settings",
    "notification_dict",
    "notify_anomaly",
    "notify_atl_alert",
    "notify_market_condition",
    "notify_short_term_signal",
    "notify_short_term_transition",
    "notify_signal",
    "notify_trade_event",
    "retry_failed_deliveries",
]
