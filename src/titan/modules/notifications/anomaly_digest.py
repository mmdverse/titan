"""Daily operator digest for market anomalies.

Replaces realtime anomaly pushes (retired 2026-12-07 — the threshold evaluator
fired ~1,000 low-signal alerts/day). Detection still runs every minute purely
as telemetry; Telegram receives at most one curated Persian digest per day and
only when something is actually notable. Silence on a quiet day is intended.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from html import escape
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import Contract, MarketAnomaly
from titan.modules.notifications import telegram
from titan.modules.notifications.templates import technical_name_fa

DIGEST_WINDOW_HOURS = 24
NOTABLE_SCORE = Decimal("80")
NOTABLE_TOTAL = 6
RAPID_FLOOR = 10
FUNDING_FLOOR = 5
OI_FLOOR = 5
MOVE_BREADTH_FLOOR = 30
STALE_NOTE_FLOOR = 25


def _thousands(value: int) -> str:
    return f"{value:,}"


async def build_market_anomaly_digest(
    session: AsyncSession, *, now: datetime, hours: int = DIGEST_WINDOW_HOURS
) -> str | None:
    """Compose the digest, or return None when the day was unremarkable (no message)."""
    since = now - timedelta(hours=hours)
    rows = (
        await session.scalars(select(MarketAnomaly).where(MarketAnomaly.observed_at >= since))
    ).all()
    if not rows:
        return None

    counts: Counter[str] = Counter(row.anomaly_type for row in rows)
    # Best (max-score) row per (contract, type) so one contract can't occupy every slot.
    best: dict[tuple[int, str], MarketAnomaly] = {}
    for row in rows:
        key = (row.contract_id, row.anomaly_type)
        current = best.get(key)
        if current is None or (row.score or 0) > (current.score or 0):
            best[key] = row
    notable = sorted(
        (row for row in best.values() if (row.score or 0) >= NOTABLE_SCORE),
        key=lambda row: row.score or 0,
        reverse=True,
    )[:NOTABLE_TOTAL]

    rapid = counts["RAPID_5M_MOVE"] + counts["RAPID_15M_MOVE"]
    funding = counts["ABNORMAL_FUNDING"]
    oi = counts["ABNORMAL_OPEN_INTEREST"]
    moves = counts["ABNORMAL_24H_MOVE"]
    quiet = (
        not notable
        and rapid < RAPID_FLOOR
        and funding < FUNDING_FLOOR
        and oi < OI_FLOOR
        and moves < MOVE_BREADTH_FLOOR
    )
    if quiet:
        return None

    contract_ids = {row.contract_id for row in notable}
    symbols: dict[int, str] = {}
    if contract_ids:
        for contract_id, symbol in (
            await session.execute(
                select(Contract.id, Contract.symbol).where(Contract.id.in_(contract_ids))
            )
        ).all():
            symbols[contract_id] = symbol

    parts = [
        "<b>📋 خلاصهٔ ناهنجاری‌های بازار (۲۴ ساعت اخیر)</b>",
        "",
        f"پنجره: {since:%Y-%m-%d %H:%M} تا {now:%Y-%m-%d %H:%M} UTC",
        "",
        "<b>🔎 پرتکرارترین نوع‌ها</b>",
        f" · حرکت‌های ۲۴ ساعته ≥۱۰٪: {_thousands(moves)}",
        " · حجم غیرعادی: "
        f"{_thousands(counts['VOLUME_SPIKE'])} · اسپرد: {_thousands(counts['ABNORMAL_SPREAD'])}",
        f" · فاندینگ: {_thousands(funding)} · جهش ۵/۱۵ دقیقه‌ای: {_thousands(rapid)} · OI: {_thousands(oi)}",
    ]
    if notable:
        parts += ["", "<b>⭐ قابل‌توجه‌ترین‌ها</b>"]
        for row in notable:
            symbol = escape(symbols.get(row.contract_id, f"#{row.contract_id}"))
            fa = escape(technical_name_fa(row.anomaly_type))
            parts.append(f" · {symbol} — {fa} — امتیاز {float(row.score):.0f}")
    if counts["STALE_MARKET_DATA"] >= STALE_NOTE_FLOOR:
        parts += [
            "",
            f"🛰 توجه عملیاتی: دادهٔ بازار برای {counts['STALE_MARKET_DATA']} مورد قدیمی بود "
            "(مشکل دریافت/کندل است، نه بازار).",
        ]
    parts += ["", "ℹ️ این خلاصه صرفاً اطلاعاتی است؛ توصیهٔ معاملاتی نیست."]
    return "\n".join(parts)


async def dispatch_market_anomaly_digest(
    session: AsyncSession, settings: Settings, *, now: datetime
) -> dict[str, Any]:
    """Deliver the digest once per day; gated by the same MARKET_ANOMALIES toggle."""
    categories = await telegram.get_notification_settings(session, settings)
    category = categories["MARKET_ANOMALIES"]
    if not category.enabled:
        return {"status": "DISABLED", "category": "MARKET_ANOMALIES"}
    text = await build_market_anomaly_digest(session, now=now)
    if text is None:
        return {"status": "QUIET"}
    result = await telegram._deliver(
        session,
        settings,
        dedupe_key=f"market-anomaly-digest:{now.date().isoformat()}",
        message_type="MARKET_ANOMALY",
        text=text,
        payload={"digest": True, "date": now.date().isoformat()},
        chat_ids=list(category.chat_ids or settings.telegram_chat_ids),
    )
    if any(item.get("status") == "SENT" for item in result.get("deliveries", [])):
        return {**result, "status": "PROCESSED"}
    return result


__all__ = ["build_market_anomaly_digest", "dispatch_market_anomaly_digest"]
