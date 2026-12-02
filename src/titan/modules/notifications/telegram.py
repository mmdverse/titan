import asyncio
from datetime import UTC, datetime
from time import monotonic
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import (
    Contract,
    FloorAlert,
    MarketAnomaly,
    MarketCondition,
    NotificationSetting,
    ShortTermSignal,
    Signal,
    TelegramDelivery,
)

CATEGORIES = ("TRADE_SIGNALS", "FLOOR_ALERTS", "MARKET_ANOMALIES")
_send_lock = asyncio.Lock()
_last_chat_send: dict[int, float] = {}


def _safe_error(exc: Exception, token: str) -> str:
    """Avoid persisting the Telegram bot token embedded in HTTPX request URLs."""
    text = str(exc)
    if token:
        text = text.replace(token, "[REDACTED]")
    return text[:1000]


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
                enabled=bool(settings.telegram_enabled),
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


def _signal_text(signal: Signal, symbol: str) -> str:
    return (
        f"TITAN {signal.direction} {symbol} [{signal.timeframe}]\n"
        f"Strategy: {signal.strategy_id}\n"
        f"Entry: {signal.entry_low} - {signal.entry_high}\n"
        f"Stop: {signal.stop_loss}\n"
        f"TP1: {signal.tp1}  TP2: {signal.tp2 or '-'}  TP3: {signal.tp3 or '-'}\n"
        f"Score: {signal.signal_score}  Regime: {signal.market_regime}\n"
        f"Invalidation: {signal.invalidation_condition}"
    )


async def _deliver(
    session: AsyncSession,
    settings: Settings,
    *,
    dedupe_key: str,
    message_type: str,
    text: str,
    payload: dict[str, Any],
    chat_ids: list[int] | None = None,
) -> dict[str, Any]:
    if not settings.telegram_enabled:
        return {"status": "DISABLED"}
    targets = list(settings.telegram_chat_ids if chat_ids is None else chat_ids)
    if not targets:
        return {"status": "DISABLED", "reason": "No chat ids configured for category"}
    results: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=settings.toobit_timeout_seconds) as client:
        for chat_id in targets:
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
            delivery.payload = {**payload, "_text": text}
            try:
                body: dict[str, Any] | None = None
                async with _send_lock:
                    for attempt in range(6):
                        wait = 1.1 - (monotonic() - _last_chat_send.get(chat_id, 0.0))
                        if wait > 0:
                            await asyncio.sleep(wait)
                        response = await client.post(
                            f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                            json={"chat_id": chat_id, "text": text},
                        )
                        _last_chat_send[chat_id] = monotonic()
                        if response.status_code == 429 and attempt < 5:
                            try:
                                retry_after = int(response.json().get("parameters", {}).get("retry_after", 2))
                            except (ValueError, TypeError):
                                retry_after = 2
                            await asyncio.sleep(min(max(retry_after, 1), 30) + 0.2)
                            continue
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
    return await _deliver(
        session,
        settings,
        dedupe_key=f"signal:{signal.id}",
        message_type="SIGNAL",
        text=_signal_text(signal, symbol),
        payload={"signal_id": signal.id, "symbol": symbol, "direction": signal.direction},
        chat_ids=(list(category.chat_ids or settings.telegram_chat_ids) if category is not None else None),
    )


def _floor_text(alert: FloorAlert, symbol: str) -> str:
    components = (alert.details or {}).get("score_components") or {}
    ranked = sorted(components.items(), key=lambda item: float(item[1].get("points", 0)), reverse=True)
    explanation = ", ".join(
        f"{name}={float(values.get('points', 0)):.1f}/{float(values.get('max_points', 0)):.0f}"
        for name, values in ranked[:4]
    )
    return (
        f"TITAN FLOOR {alert.stage} {symbol} [{alert.timeframe}]\n"
        f"Type: {alert.floor_type}  Score: {alert.score}/100 (uncalibrated)\n"
        f"Price: {alert.price}  Zone: {alert.floor_low} - {alert.floor_high}\n"
        f"Distance: {alert.distance_percent}%  Touches: {alert.touches}\n"
        f"Timeframes: {', '.join(alert.confirming_timeframes or [])}\n"
        f"Factors: {explanation}\n"
        f"Reasons: {'; '.join((alert.reasons or [])[:4])}\n"
        "Analytical alert, not a definitive buy signal."
    )


async def notify_floor_alert(session: AsyncSession, settings: Settings, alert_id: int) -> dict[str, Any]:
    row = await session.get(FloorAlert, alert_id)
    if row is None:
        return {"status": "NOT_FOUND"}
    contract = await session.get(Contract, row.contract_id)
    if contract is None:
        return {"status": "NOT_FOUND"}
    categories = await get_notification_settings(session, settings)
    category = categories["FLOOR_ALERTS"]
    if not category.enabled:
        return {"status": "DISABLED", "category": "FLOOR_ALERTS"}
    if float(row.score) < float(category.min_score):
        return {"status": "FILTERED", "reason": "score"}
    if category.timeframes and row.timeframe not in category.timeframes:
        return {"status": "FILTERED", "reason": "timeframe"}
    if category.stages and row.stage not in category.stages:
        return {"status": "FILTERED", "reason": "stage"}
    now = datetime.now(tz=UTC)
    expires = row.expires_at
    if expires is not None:
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires < now:
            return {"status": "EXPIRED"}
    result = await _deliver(
        session,
        settings,
        dedupe_key=f"floor:{row.id}:{row.stage}:{row.last_updated_at.isoformat()}",
        message_type="FLOOR_ALERT",
        text=_floor_text(row, contract.symbol),
        payload={
            "alert_id": row.id,
            "symbol": contract.symbol,
            "stage": row.stage,
            "score": float(row.score),
        },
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
    text = (
        f"TITAN MARKET {row.severity} {contract.symbol}\n"
        f"Type: {row.anomaly_type}  Score: {row.score}\n"
        + "\n".join(f"{key}: {value}" for key, value in (row.details or {}).items() if key != "symbol")
        + "\nMarket-data observation; verify freshness before acting."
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


def _short_term_text(signal: ShortTermSignal, symbol: str) -> str:
    return (
        f"TITAN SHORT-TERM {signal.direction} {symbol} [{signal.timeframe}]\n"
        f"Setup: {signal.setup}  Score: {signal.score}/100\n"
        f"Entry zone: {signal.entry_low} - {signal.entry_high}\n"
        f"Stop: {signal.stop_loss}  TP1: {signal.tp1}  TP2: {signal.tp2 or '-'}  "
        f"TP3: {signal.tp3 or '-'}\n"
        f"R:R to TP2: {signal.risk_reward}  Valid until: {signal.expires_at.isoformat()}\n"
        f"Reasons: {'; '.join((signal.reasons or [])[:4])}\n"
        "Short-lived technical scenario, not a validated strategy or order."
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
    text = (
        f"TITAN MARKET CONDITION {row.severity} {row.condition_type}\n"
        f"Score: {row.score}\n"
        + "\n".join(f"{key}: {value}" for key, value in (row.details or {}).items())
        + "\nMarket-wide observation; verify data freshness before acting."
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


async def notify_short_term_signal(
    session: AsyncSession, settings: Settings, signal_id: str
) -> dict[str, Any]:
    row = await session.get(ShortTermSignal, signal_id)
    if row is None:
        return {"status": "NOT_FOUND"}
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
    result = await _deliver(
        session,
        settings,
        dedupe_key=f"short-term:{row.id}",
        message_type="SHORT_TERM_SIGNAL",
        text=_short_term_text(row, contract.symbol),
        payload={
            "signal_id": row.id,
            "symbol": contract.symbol,
            "direction": row.direction,
            "timeframe": row.timeframe,
            "setup": row.setup,
            "score": float(row.score),
        },
        chat_ids=list(category.chat_ids or settings.telegram_chat_ids),
    )
    if any(item.get("status") == "SENT" for item in result.get("deliveries", [])):
        row.notified_at = datetime.now(tz=UTC)
        await session.flush()
    return result


async def dispatch_short_term_signals(
    session: AsyncSession, settings: Settings, signal_ids: list[str]
) -> list[dict[str, Any]]:
    return [await notify_short_term_signal(session, settings, signal_id) for signal_id in signal_ids]


async def notify_short_term_transition(
    session: AsyncSession,
    settings: Settings,
    *,
    signal_id: str,
    previous_status: str,
    status: str,
) -> dict[str, Any]:
    if status not in {"ACTIVE", "TP1_HIT", "TP2_HIT", "TP3_HIT", "STOPPED"}:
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
    labels = {
        "ACTIVE": "ورود به محدوده ورود",
        "TP1_HIT": "هدف اول برخورد کرد",
        "TP2_HIT": "هدف دوم برخورد کرد",
        "TP3_HIT": "هدف سوم برخورد کرد؛ سناریو کامل شد",
        "STOPPED": "حد ضرر برخورد کرد",
    }
    text = (
        f"TITAN بروزرسانی سیگنال {contract.symbol} [{row.timeframe}]\n"
        f"{row.direction} · {row.setup}\n"
        f"وضعیت: {labels[status]} ({previous_status} → {status})\n"
        f"Entry: {row.entry_low} - {row.entry_high}\n"
        f"SL: {row.stop_loss} · TP1: {row.tp1} · TP2: {row.tp2 or '-'} · TP3: {row.tp3 or '-'}"
    )
    return await _deliver(
        session,
        settings,
        dedupe_key=f"short-term-event:{row.id}:{status}",
        message_type="SHORT_TERM_OUTCOME",
        text=text,
        payload={
            "signal_id": row.id,
            "symbol": contract.symbol,
            "previous_status": previous_status,
            "status": status,
        },
        chat_ids=list(category.chat_ids or settings.telegram_chat_ids) if category is not None else None,
    )


async def notify_trade_event(
    session: AsyncSession,
    settings: Settings,
    *,
    trade_id: int,
    symbol: str,
    event_type: str,
    details: dict[str, Any],
) -> dict[str, Any]:
    category = await session.scalar(
        select(NotificationSetting).where(NotificationSetting.category == "TRADE_SIGNALS")
    )
    if category is not None and not category.enabled:
        return {"status": "DISABLED", "category": "TRADE_SIGNALS"}
    text = f"TITAN نتیجه معامله آزمایشی · {event_type} · {symbol}\n" + "\n".join(
        f"{key}: {value}" for key, value in details.items()
    )
    return await _deliver(
        session,
        settings,
        dedupe_key=f"trade:{trade_id}:{event_type}",
        message_type="PAPER_TRADE",
        text=text,
        payload={"trade_id": trade_id, "symbol": symbol, "event_type": event_type, **details},
        chat_ids=list(category.chat_ids or settings.telegram_chat_ids) if category is not None else None,
    )


async def retry_failed_deliveries(
    session: AsyncSession, settings: Settings, *, limit: int = 10
) -> dict[str, int]:
    rows = (
        await session.scalars(
            select(TelegramDelivery)
            .where(TelegramDelivery.status == "FAILED", TelegramDelivery.attempts < 6)
            .order_by(TelegramDelivery.created_at)
            .limit(max(1, limit * 3))
        )
    ).all()
    attempted = 0
    sent = 0
    for delivery in rows:
        text = (delivery.payload or {}).get("_text")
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
        )
        attempted += 1
        sent += sum(1 for item in result.get("deliveries", []) if item.get("status") == "SENT")
        if attempted >= limit:
            break
    return {"attempted": attempted, "sent": sent}


async def dispatch_floor_alerts(
    session: AsyncSession, settings: Settings, alert_ids: list[int]
) -> list[dict[str, Any]]:
    return [await notify_floor_alert(session, settings, alert_id) for alert_id in alert_ids]


async def dispatch_anomalies(
    session: AsyncSession, settings: Settings, anomaly_ids: list[int]
) -> list[dict[str, Any]]:
    return [await notify_anomaly(session, settings, anomaly_id) for anomaly_id in anomaly_ids]


__all__ = [
    "CATEGORIES",
    "dispatch_anomalies",
    "dispatch_floor_alerts",
    "dispatch_market_conditions",
    "dispatch_short_term_signals",
    "get_notification_settings",
    "notification_dict",
    "notify_anomaly",
    "notify_floor_alert",
    "notify_market_condition",
    "notify_short_term_signal",
    "notify_short_term_transition",
    "notify_signal",
    "notify_trade_event",
    "retry_failed_deliveries",
]
