"""Dispatch durable short-term outcome events with PostgreSQL row-level locking."""

from typing import Any

from sqlalchemy import case, select

from titan.core.config import Settings
from titan.db.models import ShortTermLifecycleEvent, TelegramDelivery
from titan.db.session import Database
from titan.modules.notifications.telegram import notify_short_term_transition


async def dispatch_pending_lifecycle_events(
    database: Database, settings: Settings, *, limit: int = 20
) -> dict[str, Any]:
    if limit < 1:
        raise ValueError("limit must be positive")
    async with database.session() as session:
        delivered_origins = select(TelegramDelivery.payload["signal_id"].as_string()).where(
            TelegramDelivery.message_type == "SHORT_TERM_SIGNAL", TelegramDelivery.status == "SENT"
        )
        ids = list(
            (
                await session.scalars(
                    select(ShortTermLifecycleEvent.id)
                    .where(ShortTermLifecycleEvent.dispatch_status == "PENDING")
                    .order_by(
                        case((ShortTermLifecycleEvent.signal_id.in_(delivered_origins), 0), else_=1),
                        ShortTermLifecycleEvent.id,
                    )
                    .limit(limit)
                )
            ).all()
        )
    results: list[str] = []
    for event_id in ids:
        async with database.session() as session:
            event = await session.scalar(
                select(ShortTermLifecycleEvent)
                .where(
                    ShortTermLifecycleEvent.id == event_id,
                    ShortTermLifecycleEvent.dispatch_status == "PENDING",
                )
                .with_for_update(skip_locked=True)
            )
            if event is None:
                continue
            result = await notify_short_term_transition(
                session,
                settings,
                signal_id=event.signal_id,
                previous_status=event.previous_status,
                status=event.status,
            )
            status = str(result.get("status", "UNKNOWN"))
            if status == "PROCESSED":
                # Individual failed deliveries are retained in TelegramDelivery for retry.
                event.dispatch_status = "DISPATCHED"
            elif status in {"DISABLED", "ORIGINAL_MESSAGE_NOT_FOUND", "NOT_FOUND", "IGNORED"}:
                # Never send an unthreaded outcome or a notification disabled by the user.
                event.dispatch_status = "SUPPRESSED"
            else:
                # Unexpected status: keep the event for retry and surface it in the summary.
                results.append(status)
                continue
            results.append(status)
    return {"examined": len(ids), "results": results}
