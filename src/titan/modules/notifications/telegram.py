import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Any

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import (
    ATLAlert,
    ATLContractState,
    Contract,
    HunterSignal,
    MarketAnomaly,
    MarketCondition,
    NotificationSetting,
    ShortTermSignal,
    Signal,
    TelegramDelivery,
)
from titan.modules.atl.engine import is_meaningful_new_low
from titan.modules.notifications.templates import (
    atl_message,
    market_message,
    signal_message,
    signal_outcome,
    symbol_fa,
    technical_name_fa,
    timeframe_fa,
)

CATEGORIES = ("TRADE_SIGNALS", "MARKET_ANOMALIES", "ATL_ALERTS", "DAILY_REPORT")
DELIVERY_CATEGORIES = {
    "SIGNAL": "TRADE_SIGNALS",
    "SHORT_TERM_SIGNAL": "TRADE_SIGNALS",
    "SHORT_TERM_WARNING": "TRADE_SIGNALS",
    "SHORT_TERM_OUTCOME": "TRADE_SIGNALS",
    "SHORT_TERM_INTERACTIVE_OUTCOME": "TRADE_SIGNALS",
    "HUNTER_SIGNAL": "TRADE_SIGNALS",
    "HUNTER_OUTCOME": "TRADE_SIGNALS",
    "PAPER_TRADE": "TRADE_SIGNALS",
    "FLOOR_ALERT": "FLOOR_ALERTS",
    "ATL_ALERT": "ATL_ALERTS",
    "MARKET_ANOMALY": "MARKET_ANOMALIES",
    "MARKET_CONDITION": "MARKET_ANOMALIES",
    "DAILY_REPORT": "DAILY_REPORT",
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


def _telegram_api_description(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    return str(body.get("description") or "").lower()


async def delete_telegram_message(settings: Settings, chat_id: int | str, message_id: int | str) -> str:
    """Delete a bot message for both sides; never leaks the bot token in errors."""
    if not settings.telegram_enabled or not settings.telegram_bot_token:
        return "DISABLED"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{settings.telegram_bot_token}/deleteMessage",
                json={"chat_id": int(chat_id), "message_id": int(message_id)},
            )
    except (httpx.HTTPError, ValueError):
        return "RETRY"
    if response.status_code == 200:
        try:
            if response.json().get("ok"):
                return "DELETED"
        except ValueError:
            return "RETRY"
    if response.status_code == 429:
        return "RETRY"
    description = _telegram_api_description(response)
    if response.status_code == 400 and "message to delete not found" in description:
        return "NOT_FOUND"
    # Permission failures and malformed requests do not mean the message disappeared.
    # Retain the durable deletion request instead of silently treating them as success.
    return "RETRY"


async def edit_telegram_message(
    settings: Settings,
    chat_id: int | str,
    message_id: int | str,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
) -> str:
    """Edit message text/keyboard in place with token-safe outcome classification."""
    if not settings.telegram_enabled or not settings.telegram_bot_token:
        return "DISABLED"
    payload: dict[str, Any] = {
        "chat_id": int(chat_id),
        "message_id": int(message_id),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": reply_markup if reply_markup is not None else {"inline_keyboard": []},
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{settings.telegram_bot_token}/editMessageText",
                json=payload,
            )
    except (httpx.HTTPError, ValueError):
        return "RETRY"
    if response.status_code == 200:
        try:
            if response.json().get("ok"):
                return "EDITED"
        except ValueError:
            return "RETRY"
    if response.status_code == 429:
        return "RETRY"
    description = _telegram_api_description(response)
    if response.status_code == 400:
        if "message is not modified" in description:
            return "UNCHANGED"
        if "message to edit not found" in description or "message can't be edited" in description:
            return "NOT_FOUND"
    if response.status_code in {403, 404}:
        return "NOT_FOUND"
    return "RETRY" if response.status_code >= 500 else "NOT_FOUND"


async def edit_telegram_reply_markup(
    settings: Settings,
    chat_id: int | str,
    message_id: int | str,
    reply_markup: dict[str, Any],
) -> str:
    """Edit only the inline keyboard of a bot message (text stays untouched)."""
    if not settings.telegram_enabled or not settings.telegram_bot_token:
        return "DISABLED"
    payload: dict[str, Any] = {
        "chat_id": int(chat_id),
        "message_id": int(message_id),
        "reply_markup": reply_markup,
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{settings.telegram_bot_token}/editMessageReplyMarkup",
                json=payload,
            )
    except (httpx.HTTPError, ValueError):
        return "RETRY"
    if response.status_code == 200:
        try:
            if response.json().get("ok"):
                return "EDITED"
        except ValueError:
            return "RETRY"
    if response.status_code == 429:
        return "RETRY"
    description = _telegram_api_description(response)
    if response.status_code == 400 and "message is not modified" in description:
        return "UNCHANGED"
    return "NOT_FOUND" if response.status_code in {400, 403, 404} else "RETRY"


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
    reply_markup: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if message_type == "FLOOR_ALERT":
        return {"status": "DISABLED", "reason": "floor market engine retired"}
    if not settings.telegram_enabled:
        return {"status": "DISABLED"}
    effective_markup = reply_markup if reply_markup is not None else payload.get("_reply_markup")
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
                    **({"_reply_markup": effective_markup} if effective_markup is not None else {}),
                }
                try:
                    body: dict[str, Any] | None = None
                    for attempt in range(2):
                        wait = 1.1 - (monotonic() - _last_chat_send.get(chat_id, 0.0))
                        if wait > 0:
                            await asyncio.sleep(wait)
                        if message_type == "SHORT_TERM_SIGNAL":
                            from titan.db.models import ShortTermSignalSubscription
                            from titan.modules.short_term.interactive import (
                                ACTIVE_MONITOR_STATUSES,
                                aware,
                                decision_deadline,
                                is_interactive,
                            )

                            signal_id = payload.get("signal_id")
                            signal = await session.get(ShortTermSignal, signal_id) if signal_id else None
                            if signal is None:
                                raise _ExpiredSignal("signal missing")
                            await session.flush()
                            await session.refresh(signal)
                            deadline = signal.expires_at
                            if deadline.tzinfo is None:
                                deadline = deadline.replace(tzinfo=UTC)
                            if datetime.now(tz=UTC) >= deadline:
                                raise _ExpiredSignal("entry expired")
                            interactive_sig = is_interactive(signal)
                            if interactive_sig:
                                if signal.status not in {"NEW", *ACTIVE_MONITOR_STATUSES}:
                                    raise _ExpiredSignal("interactive signal closed")
                                sub = await session.get(
                                    ShortTermSignalSubscription, (signal.id, str(chat_id))
                                )
                                if sub is not None and sub.decision != "AWAITING":
                                    raise _ExpiredSignal("user already decided")
                                offered_raw = (signal.context or {}).get("first_offered_at")
                                offered = (
                                    aware(datetime.fromisoformat(offered_raw))
                                    if isinstance(offered_raw, str)
                                    else datetime.now(tz=UTC)
                                )
                                if datetime.now(tz=UTC) >= decision_deadline(
                                    signal, offered, settings.short_term_decision_timeout_minutes
                                ):
                                    raise _ExpiredSignal("15-minute decision window elapsed")
                            elif signal.status != "NEW":
                                raise _ExpiredSignal("signal no longer new")
                        send_payload: dict[str, Any] = {
                            "chat_id": chat_id,
                            "text": text,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True,
                        }
                        if reply_to_message_id:
                            send_payload["reply_to_message_id"] = reply_to_message_id
                        if effective_markup is not None:
                            send_payload["reply_markup"] = effective_markup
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
    # Notification policy (owner, 2026-12-11): only the "new low" (کف جدید)
    # message is sent — near/probable/broken chatter stays recorded but silent.
    if row.event_type != "ATL_CONFIRMED":
        return {"status": "SUPPRESSED", "reason": "only new-low messages are sent"}
    contract = await session.get(Contract, row.contract_id)
    if contract is None:
        return {"status": "NOT_FOUND"}
    state = await session.scalar(
        select(ATLContractState).where(ATLContractState.contract_id == row.contract_id)
    )
    # Watermark (owner policy: 2% step, no timing rules): never re-announce a
    # level unless it is at least `atl_notify_step_pct` deeper than the last
    # announced low — this also kills cross-path duplicates.
    last_notified = (state.details or {}).get("last_notified_atl") if state else None
    if last_notified and row.new_atl is not None:
        if not is_meaningful_new_low(last_notified, row.new_atl, settings.atl_notify_step_pct):
            return {"status": "SUPPRESSED", "reason": "not a meaningful new low"}
    category = (await get_notification_settings(session, settings))["ATL_ALERTS"]
    if not category.enabled:
        return {"status": "DISABLED", "category": "ATL_ALERTS"}
    # Commit to announcing this level BEFORE the HTTP call: the outbox retries
    # failed deliveries, but the watermark must advance regardless — otherwise a
    # transient send error re-opens the floodgate on every later tick.
    if state is not None and row.new_atl is not None:
        state.details = {
            **(state.details or {}),
            "last_notified_atl": format(Decimal(str(row.new_atl)), "f"),
            "last_notified_alert_id": row.id,
        }
        await session.flush()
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
        # ATL has no score; the category min_score is intentionally NOT applied here.
        # Tell the operator exactly which verification path produced this alert.
        verification_reason=(row.details or {}).get("history_completeness_reason"),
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
        "⚠️ یه اتفاق غیرعادی توی بازار",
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


def _is_sniper(signal: ShortTermSignal) -> bool:
    return (signal.context or {}).get("engine") == "sniper"


def _sniper_delivery_rejection(signal: ShortTermSignal, now: datetime) -> str | None:
    """Fail closed on stale or inconsistent Sniper signals without using score/100."""
    from titan.modules.sniper.validation import family_verdict

    context = signal.context or {}
    indicators = signal.indicators or {}
    if (
        context.get("validation_verdict") != "VALIDATED"
        or indicators.get("engine") != "sniper"
        or family_verdict(signal.setup, signal.direction, signal.timeframe) != "VALIDATED"
    ):
        return "sniper_not_validated"
    try:
        rr = Decimal(str(signal.risk_reward))
        model_rr = Decimal(str(indicators.get("net_rr")))
    except (InvalidOperation, ValueError, TypeError):
        return "sniper_invalid_rr"
    if not rr.is_finite() or not model_rr.is_finite() or rr < 4 or model_rr < 4:
        return "sniper_invalid_rr"
    if abs(rr - model_rr) > Decimal("0.000001"):
        return "sniper_rr_mismatch"
    signal_time = signal.signal_time
    if signal_time.tzinfo is None:
        signal_time = signal_time.replace(tzinfo=UTC)
    age = now - signal_time
    if age < timedelta(0) or age > timedelta(minutes=15):
        return "sniper_candle_too_old_or_future"
    return None


def _short_term_text(
    signal: ShortTermSignal, symbol: str, tick_size: Any = None, *, estimated_rr: Any = None
) -> str:
    sniper = _is_sniper(signal)
    text = signal_message(
        direction=signal.direction,
        symbol=symbol,
        timeframe=signal.timeframe,
        entry_low=signal.entry_low,
        entry_high=signal.entry_high,
        targets=[signal.tp1, signal.tp2, signal.tp3],
        stop=signal.stop_loss,
        risk_reward=estimated_rr if sniper else signal.risk_reward,
        score=None if sniper else signal.score,
        issued_at=datetime.now(tz=UTC) if sniper else signal.signal_time,
        expires_at=signal.expires_at,
        tick_size=tick_size,
        score_scale=100.0,
        issued_label="زمان آماده‌سازی پیام" if sniper else "زمان صدور",
        candle_close_at=signal.signal_time if sniper else None,
        rr_label="نسبت سود به ضرر برآوردی (R:R)" if sniper else "نسبت سود به ضرر (R:R)",
    )
    if sniper:
        text += (
            "\nاین نسبت برآوردیه: اسپرد فعلی، کارمزد و لغزش ثابت و بودجه فاندینگ ۲۴ ساعت لحاظ شده؛"
            " هزینه و اجرای واقعی ممکنه متفاوت باشه."
        )
    if (signal.context or {}).get("entry_policy") == "INVALIDATION_OR_24H_V1":
        text += (
            "\n\n⏳ مهلت بالا فقط برا وروده؛ بعد از ورود، تارگت‌ها و حد بگایی جداگونه پیگیری می‌شن."
            " زمان صدور، زمان بسته‌شدن کندل مبنای سیگناله."
        )
    return text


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
        "📊 اوضاع بازار",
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
    from titan.db.models import ShortTermSignalSubscription
    from titan.modules.short_term.interactive import ACTIVE_MONITOR_STATUSES, is_interactive

    interactive_ids = list({prev.id for prev, _ in pairs if is_interactive(prev)})
    live_subs: set[tuple[str, str]] = set()
    if interactive_ids:
        sub_rows = (
            await session.execute(
                select(ShortTermSignalSubscription.signal_id, ShortTermSignalSubscription.chat_id).where(
                    ShortTermSignalSubscription.signal_id.in_(interactive_ids),
                    or_(
                        (ShortTermSignalSubscription.decision == "ENTERED")
                        & (ShortTermSignalSubscription.monitor_status.in_(ACTIVE_MONITOR_STATUSES)),
                        (ShortTermSignalSubscription.decision == "AWAITING")
                        & (ShortTermSignalSubscription.decision_deadline > now),
                    ),
                )
            )
        ).all()
        live_subs = {(row[0], row[1]) for row in sub_rows}
    result: dict[int, tuple[ShortTermSignal, TelegramDelivery]] = {}
    for previous, delivery in pairs:
        if is_interactive(previous) and (previous.id, delivery.chat_id) not in live_subs:
            # Skipped, timed-out, too-late, or closed user subscriptions must neither
            # suppress fresh same-direction signals nor emit false opposite warnings.
            continue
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
        "<b>⚠️ حواست به تغییر شرایط باشه</b>\n\n"
        f"برای {symbol_fa(symbol)} نشونه {direction} توی تایم‌فریم {timeframe_fa(signal.timeframe)} "
        f"برخلاف سیگنال {original} قبلی دیده شد.\n"
        "این سیگنال ورود جدید نیست؛ سیگنال قبلی جداگونه پیگیری می‌شه."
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
    session: AsyncSession,
    settings: Settings,
    signal_id: str,
) -> dict[str, Any]:
    row = await session.get(ShortTermSignal, signal_id)
    if row is None:
        return {"status": "NOT_FOUND"}
    expires = row.expires_at.replace(tzinfo=UTC) if row.expires_at.tzinfo is None else row.expires_at
    if row.status != "NEW" or datetime.now(tz=UTC) >= expires:
        return {"status": "FILTERED", "reason": "entry_opportunity_expired_or_not_new"}
    from titan.modules.short_term.interactive import (
        aware,
        decision_deadline,
        ensure_subscriptions,
        is_interactive,
        offer_text,
        signal_keyboard,
    )

    interactive = is_interactive(row)
    first_offered_at = datetime.now(tz=UTC)
    markup: dict[str, Any] | None = None
    if interactive:
        offered_raw = (row.context or {}).get("first_offered_at")
        if isinstance(offered_raw, str):
            first_offered_at = aware(datetime.fromisoformat(offered_raw))
        row.context = {**(row.context or {}), "first_offered_at": first_offered_at.isoformat()}
        deadline = decision_deadline(row, first_offered_at, settings.short_term_decision_timeout_minutes)
        if datetime.now(tz=UTC) >= deadline:
            return {"status": "FILTERED", "reason": "decision_window_elapsed"}
        markup = signal_keyboard(row.id)
    contract = await session.get(Contract, row.contract_id)
    if contract is None:
        return {"status": "NOT_FOUND"}
    categories = await get_notification_settings(session, settings)
    category = categories["TRADE_SIGNALS"]
    if not category.enabled:
        return {"status": "DISABLED", "category": "TRADE_SIGNALS"}
    cost_estimate = None
    if _is_sniper(row):
        now = datetime.now(tz=UTC)
        rejection = _sniper_delivery_rejection(row, now)
        if rejection is not None:
            return {"status": "FILTERED", "reason": rejection}
        from titan.modules.notifications.sniper_delivery_cost import check_costs

        rejection, cost_estimate = await check_costs(session, row, now)
        if rejection is not None:
            return {"status": "FILTERED", "reason": rejection}
        if cost_estimate is None:
            return {"status": "FILTERED", "reason": "sniper_cost_input_missing"}
    elif float(row.score) < float(category.min_score):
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
    base_text = _short_term_text(
        row,
        contract.symbol,
        contract.tick_size,
        estimated_rr=cost_estimate.rr if cost_estimate is not None else None,
    )
    if interactive:
        base_text = offer_text(
            base_text,
            decision_deadline(row, first_offered_at, settings.short_term_decision_timeout_minutes),
        )
    result: dict[str, Any] = (
        await _deliver(
            session,
            settings,
            dedupe_key=f"short-term:{row.id}",
            message_type="SHORT_TERM_SIGNAL",
            text=base_text,
            payload={
                "signal_id": row.id,
                "symbol": contract.symbol,
                "direction": row.direction,
                "timeframe": row.timeframe,
                "setup": row.setup,
                "score": float(row.score),
                **(
                    {
                        "rr_cost_estimate": str(cost_estimate.rr),
                        "spread_at_decision": str(cost_estimate.spread),
                        "funding_budget_24h": str(cost_estimate.funding_budget),
                        "funding_period_hours": cost_estimate.funding_period_hours,
                    }
                    if cost_estimate is not None
                    else {}
                ),
            },
            chat_ids=new_targets,
            reply_markup=markup,
        )
        if new_targets
        else {"status": "PROCESSED", "deliveries": []}
    )
    result.setdefault("deliveries", []).extend(suppressed)
    result["warnings"] = warnings
    if interactive and any(item.get("status") == "SENT" for item in result.get("deliveries", [])):
        await session.flush()
        await ensure_subscriptions(session, settings, row, targets, first_offered_at=first_offered_at)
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


HUNTER_BASIS_FA = {
    "structure_high": "سقف ساختار ۲۴ ساعته",
    "structure_low": "کف ساختار ۲۴ ساعته",
    "range_extension": "امتداد بازهٔ اخیر",
}


def _hunter_text(row: HunterSignal, contract: Contract) -> str:
    text = signal_message(
        direction="LONG" if row.direction == "up" else "SHORT",
        symbol=contract.symbol,
        timeframe=row.timeframe,
        entry_low=row.entry_zone_low,
        entry_high=row.entry_zone_high,
        targets=[row.tp_price],
        stop=row.sl_price,
        risk_reward=row.net_rr,
        score=None,
        issued_at=row.detected_at,
        expires_at=None,
        tick_size=contract.tick_size,
        rr_label="نسبت سود به ضرر خالص (R:R)",
    )
    basis = HUNTER_BASIS_FA.get(row.target_basis, row.target_basis)
    text += (
        f"\n\n🎯 مبنا تارگت: {basis}"
        f"\nحد بگایی روی ساختار واقعی بازار گذاشته شده؛ اگه ساختار بشکنه دیگه سیگنال معتبر نیست."
        f"\nفقط وقتی وارد شو که قیمت هنوز توی محدودهٔ وروده — اگه ازش رد شد، بی‌خیال شو. 🙏"
    )
    return text


def _hunter_outcome_text(row: HunterSignal, contract: Contract, status: str) -> str:
    text = signal_outcome(
        direction="LONG" if row.direction == "up" else "SHORT",
        symbol=contract.symbol,
        event=status,
        exit_price=row.close_price,
        timeframe=row.timeframe,
        tick_size=contract.tick_size,
    )
    if row.close_price is not None and row.detected_price:
        try:
            move = (Decimal(row.close_price) / Decimal(row.detected_price) - 1) * 100
            if row.direction == "down":
                move = -move
            text += f"\nحرکت از لحظهٔ سیگنال: <b>{move:+.2f}%</b>"
        except (InvalidOperation, ValueError, ZeroDivisionError):
            pass
    return text


def _hunter_buttons(signal_id: int) -> dict[str, Any]:
    """Two natural choices: enter the trade or pass (message gets deleted)."""
    return {
        "inline_keyboard": [
            [{"text": "وارد می‌شم ✅", "callback_data": f"hunter-enter:{signal_id}"}],
            [{"text": "وارد نمی‌شم ❌", "callback_data": f"hunter-skip:{signal_id}"}],
        ]
    }


def _hunter_entered_markup(signal_id: int) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "وارد شدی ✅", "callback_data": f"hunter-enter:{signal_id}"}],
        ]
    }


async def notify_hunter_signal(
    session: AsyncSession, settings: Settings, signal_id: int
) -> dict[str, Any]:
    """Instant Telegram send of a finalized hunter signal (mission layer 2)."""
    if not settings.hunter_telegram_enabled:
        return {"status": "DISABLED", "reason": "hunter telegram disabled"}
    row = await session.get(HunterSignal, signal_id)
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
    return await _deliver(
        session,
        settings,
        dedupe_key=f"hunter:{row.id}",
        message_type="HUNTER_SIGNAL",
        text=_hunter_text(row, contract),
        payload={
            "signal_id": row.id,
            "symbol": row.symbol,
            "direction": row.direction,
            "timeframe": row.timeframe,
            "net_rr": str(row.net_rr),
        },
        reply_markup=_hunter_buttons(row.id),
    )


async def notify_hunter_transition(
    session: AsyncSession, settings: Settings, *, signal_id: int, status: str
) -> dict[str, Any]:
    """TP/SL/expiry replies — ONLY for signals the user entered, as a reply on
    the original message. Deleted/skipped/pending signals are never followed up
    and no extra notifications (management nudges, generic news) are ever sent."""
    if not settings.hunter_telegram_enabled:
        return {"status": "DISABLED", "reason": "hunter telegram disabled"}
    if status not in {"TP_HIT", "SL_HIT", "EXPIRED"}:
        return {"status": "SUPPRESSED", "reason": "extra notifications are disabled"}
    row = await session.get(HunterSignal, signal_id)
    if row is None:
        return {"status": "NOT_FOUND"}
    if row.user_decision != "ENTERED":
        return {"status": "NOT_TRACKED", "reason": "user did not enter this signal"}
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
                TelegramDelivery.dedupe_key.like(f"hunter:{row.id}:%"),
                TelegramDelivery.message_type == "HUNTER_SIGNAL",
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
    return await _deliver(
        session,
        settings,
        dedupe_key=f"hunter-event:{row.id}:{status}",
        message_type="HUNTER_OUTCOME",
        text=_hunter_outcome_text(row, contract, status),
        payload={
            "signal_id": row.id,
            "symbol": row.symbol,
            "status": status,
        },
        chat_ids=list(reply_map),
        reply_to_by_chat=reply_map,
    )


async def confirm_hunter_entry(
    session: AsyncSession, settings: Settings, signal_id: int
) -> dict[str, Any]:
    """User pressed «وارد می‌شم»: keep the message, track the trade with replies."""
    row = await session.get(HunterSignal, signal_id)
    if row is None:
        return {"status": "NOT_FOUND"}
    if row.status != "SIGNALLED":
        return {"status": "ALREADY_CLOSED"}
    if row.user_decision is not None:
        return {"status": "ALREADY_DECIDED", "decision": row.user_decision}
    row.user_decision = "ENTERED"
    row.decided_at = datetime.now(tz=UTC)
    await session.flush()
    # Replace the choice buttons with a resolved state marker (message stays).
    deliveries = (
        await session.scalars(
            select(TelegramDelivery).where(
                TelegramDelivery.dedupe_key.like(f"hunter:{row.id}:%"),
                TelegramDelivery.message_type == "HUNTER_SIGNAL",
                TelegramDelivery.status == "SENT",
            )
        )
    ).all()
    for delivery in deliveries:
        if not delivery.telegram_message_id:
            continue
        await edit_telegram_reply_markup(
            settings, delivery.chat_id, delivery.telegram_message_id,
            _hunter_entered_markup(row.id),
        )
    return {"status": "ENTERED"}


async def delete_hunter_messages(
    session: AsyncSession, settings: Settings, signal_id: int
) -> bool:
    """Delete the signal message in every chat; True when nothing is left to delete."""
    deliveries = (
        await session.scalars(
            select(TelegramDelivery).where(
                TelegramDelivery.dedupe_key.like(f"hunter:{signal_id}:%"),
                TelegramDelivery.message_type == "HUNTER_SIGNAL",
                TelegramDelivery.status == "SENT",
            )
        )
    ).all()
    all_done = True
    for delivery in deliveries:
        if not delivery.telegram_message_id:
            continue
        outcome = await delete_telegram_message(
            settings, delivery.chat_id, delivery.telegram_message_id
        )
        if outcome in {"DELETED", "NOT_FOUND", "DISABLED"}:
            delivery.status = "DELETED"
        else:
            all_done = False
    if all_done:
        row = await session.get(HunterSignal, signal_id)
        if row is not None and row.message_deleted_at is None:
            row.message_deleted_at = datetime.now(tz=UTC)
    await session.flush()
    return all_done


async def dismiss_hunter_signal(
    session: AsyncSession, settings: Settings, signal_id: int, *, decision: str
) -> dict[str, Any]:
    """User pressed «وارد نمی‌شم» (SKIPPED) or the decision window elapsed
    (TIMEOUT): delete the message at once and never track the signal again."""
    if decision not in {"SKIPPED", "TIMEOUT"}:
        raise ValueError("decision must be SKIPPED or TIMEOUT")
    row = await session.get(HunterSignal, signal_id)
    if row is None:
        return {"status": "NOT_FOUND"}
    if row.status != "SIGNALLED":
        return {"status": "ALREADY_CLOSED"}
    if row.user_decision is not None:
        return {"status": "ALREADY_DECIDED", "decision": row.user_decision}
    now = datetime.now(tz=UTC)
    row.user_decision = decision
    row.decided_at = now
    row.status = "SKIPPED"
    row.closed_at = now
    await session.flush()
    await delete_hunter_messages(session, settings, signal_id)
    return {"status": "DISMISSED", "decision": decision}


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
    # Fetch candidate IDs without locking the whole batch; lock only one row at a time
    # during DB pre-checks and commit BEFORE _deliver so no FOR UPDATE lock survives into HTTP.
    candidate_ids = list(
        (
            await session.scalars(
                select(TelegramDelivery.id)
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
            )
        ).all()
    )
    attempted = 0
    sent = 0
    for candidate_id in candidate_ids:
        locked = await session.scalar(
            select(TelegramDelivery)
            .where(TelegramDelivery.id == candidate_id, TelegramDelivery.status == "FAILED")
            .with_for_update(skip_locked=True)
        )
        if locked is None:
            continue
        delivery: TelegramDelivery = locked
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
            from titan.db.models import ShortTermSignalSubscription
            from titan.modules.short_term.interactive import (
                ACTIVE_MONITOR_STATUSES,
                aware,
                decision_deadline,
                is_interactive,
            )

            signal_id = (delivery.payload or {}).get("signal_id")
            signal = await session.get(ShortTermSignal, signal_id) if signal_id else None
            expires = signal.expires_at if signal else None
            if expires is not None and expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            now_utc = datetime.now(tz=UTC)
            interactive_retry = signal is not None and is_interactive(signal)
            if signal is None or expires is None or now_utc >= expires:
                delivery.status = "CANCELLED"
                delivery.error = "Entry opportunity expired or no longer new"
                continue
            if interactive_retry:
                assert signal is not None
                sub = await session.get(ShortTermSignalSubscription, (signal.id, str(delivery.chat_id)))
                if sub is not None and sub.decision != "AWAITING":
                    delivery.status = "CANCELLED"
                    delivery.error = "User already decided on this signal"
                    continue
                offered_raw = (signal.context or {}).get("first_offered_at")
                offered = (
                    aware(datetime.fromisoformat(offered_raw))
                    if isinstance(offered_raw, str)
                    else delivery.created_at.replace(tzinfo=UTC)
                )
                if now_utc >= decision_deadline(
                    signal, offered, settings.short_term_decision_timeout_minutes
                ):
                    delivery.status = "CANCELLED"
                    delivery.error = "15-minute decision window elapsed"
                    if sub is not None and sub.decision == "AWAITING":
                        sub.decision = "EXPIRED_TIMEOUT"
                        sub.decision_at = now_utc
                    continue
                if signal.status not in {"NEW", *ACTIVE_MONITOR_STATUSES}:
                    delivery.status = "CANCELLED"
                    delivery.error = "Signal already closed before retry"
                    continue
            elif signal.status != "NEW":
                delivery.status = "CANCELLED"
                delivery.error = "Entry opportunity expired or no longer new"
                continue
            if _is_sniper(signal):
                rejection = _sniper_delivery_rejection(signal, now_utc)
                if rejection is None:
                    from titan.modules.notifications.sniper_delivery_cost import check_costs

                    rejection, estimate = await check_costs(session, signal, now_utc)
                else:
                    estimate = None
                if rejection is not None or estimate is None:
                    delivery.status = "CANCELLED"
                    delivery.error = rejection or "sniper_cost_input_missing"
                    continue
                contract = await session.get(Contract, signal.contract_id)
                if contract is None:
                    delivery.status = "CANCELLED"
                    delivery.error = "sniper_contract_missing"
                    continue
                delivery.payload = {
                    **(delivery.payload or {}),
                    "_text": _short_term_text(
                        signal, contract.symbol, contract.tick_size, estimated_rr=estimate.rr
                    ),
                    "rr_cost_estimate": str(estimate.rr),
                    "spread_at_decision": str(estimate.spread),
                    "funding_budget_24h": str(estimate.funding_budget),
                    "funding_period_hours": estimate.funding_period_hours,
                }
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
        if delivery.message_type == "SHORT_TERM_INTERACTIVE_OUTCOME":
            payload = delivery.payload or {}
            outcome_id = payload.get("signal_id")
            origin = await session.scalar(
                select(TelegramDelivery).where(
                    TelegramDelivery.dedupe_key == f"short-term:{outcome_id}:{delivery.chat_id}",
                    TelegramDelivery.message_type == "SHORT_TERM_SIGNAL",
                    TelegramDelivery.status == "SENT",
                )
            )
            if (
                origin is None
                or not origin.telegram_message_id
                or reply_to is None
                or str(reply_to) != origin.telegram_message_id
            ):
                delivery.status = "CANCELLED"
                delivery.error = "Original interactive reply target unavailable"
                continue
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
        delivery_pk = int(delivery.id)
        signal_pk_final = str(signal.id) if signal is not None else None
        deliver_kwargs = {
            "dedupe_key": base_key,
            "message_type": str(delivery.message_type),
            "text": str(text),
            "payload": {k: v for k, v in dict(delivery.payload or {}).items() if not k.startswith("_")},
            "chat_ids": [int(delivery.chat_id)],
            "reply_to_by_chat": ({int(delivery.chat_id): int(reply_to)} if reply_to is not None else None),
        }
        # Persist all earlier loop mutations (CANCELLED / subscription expiry) and release
        # every FOR UPDATE + advisory lock before entering _deliver's Telegram HTTP call.
        await session.commit()
        result = await _deliver(session, settings, **deliver_kwargs)  # type: ignore[arg-type]
        # Commit each item immediately so a later item's rollback never loses a SENT receipt.
        await session.commit()
        attempted += 1
        delivered = sum(1 for item in result.get("deliveries", []) if item.get("status") == "SENT")
        sent += delivered
        if delivered and signal_pk_final is not None:
            sent_delivery = await session.get(TelegramDelivery, delivery_pk)
            sent_signal = await session.get(ShortTermSignal, signal_pk_final)
            if sent_signal is not None and sent_delivery is not None:
                if sent_signal.notified_at is None:
                    sent_signal.notified_at = sent_delivery.sent_at or datetime.now(tz=UTC)
                from titan.modules.short_term.interactive import ensure_subscriptions, is_interactive

                if is_interactive(sent_signal):
                    offered_raw = (sent_signal.context or {}).get("first_offered_at")
                    created = sent_delivery.created_at
                    created_utc = created.replace(tzinfo=UTC) if created.tzinfo is None else created
                    offered = (
                        aware(datetime.fromisoformat(offered_raw))
                        if isinstance(offered_raw, str)
                        else created_utc
                    )
                    await session.flush()
                    await ensure_subscriptions(
                        session,
                        settings,
                        sent_signal,
                        [int(sent_delivery.chat_id)],
                        first_offered_at=offered,
                    )
                    await session.commit()
        if attempted >= limit:
            break
    await session.commit()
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
