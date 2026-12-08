from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from titan.db.models import MarketAnomaly, NotificationSetting
from titan.modules.notifications import telegram
from titan.modules.notifications.anomaly_digest import (
    build_market_anomaly_digest,
    dispatch_market_anomaly_digest,
)


def _row(contract_id: int, anomaly_type: str, score: str, observed_at: datetime) -> MarketAnomaly:
    return MarketAnomaly(
        dedupe_key=f"{anomaly_type}:{contract_id}:{int(observed_at.timestamp() // 900)}",
        contract_id=contract_id,
        anomaly_type=anomaly_type,
        severity="CRITICAL" if float(score) >= 85 else "WARNING",
        score=Decimal(score),
        observed_at=observed_at,
        details={"symbol": f"SYM-{contract_id}"},
    )


@pytest.mark.asyncio
async def test_digest_is_silent_when_nothing_notable(database) -> None:
    now = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
    async with database.session() as session:
        # many low-score spread blips only — below every floor
        for idx in range(8):
            session.add(_row(idx + 1, "ABNORMAL_SPREAD", "61", now - timedelta(hours=1)))
        text = await build_market_anomaly_digest(session, now=now)
        assert text is None


@pytest.mark.asyncio
async def test_digest_lists_top_notable_with_fa_labels(database) -> None:
    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
    async with database.session() as session:
        contract = await _contract(session, symbol="NOTABLE-SWAP-USDT")
        session.add(_row(contract.id, "VOLUME_SPIKE", "93.6", now - timedelta(hours=2)))
        session.add(_row(contract.id, "VOLUME_SPIKE", "70", now - timedelta(hours=1)))  # deduped, lower score
        for idx in range(10):
            session.add(_row(idx + 100, "RAPID_5M_MOVE", "71", now - timedelta(hours=3)))
        text = await build_market_anomaly_digest(session, now=now)
        assert text is not None
        assert "خلاصهٔ ناهنجاری‌های بازار" in text
        assert "NOTABLE-SWAP-USDT" in text
        assert "حجم غیرعادی معاملات" in text  # FA label, not «رویداد بازار» fallback
        assert "توصیهٔ معاملاتی نیست" in text
        assert "۹۳/۶" not in text  # scores rendered as plain numbers, not Persian digits hacks


@pytest.mark.asyncio
async def test_digest_requires_category_enabled(database, settings, monkeypatch) -> None:
    now = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
    called: list[dict] = []

    async def fake_deliver(*args, **kwargs):
        called.append(kwargs)
        return {"status": "PROCESSED", "deliveries": [{"status": "SENT"}]}

    monkeypatch.setattr(telegram, "_deliver", fake_deliver)
    async with database.session() as session:
        session.add(
            NotificationSetting(
                category="MARKET_ANOMALIES",
                enabled=False,
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=[707],
            )
        )
        await session.flush()
        result = await dispatch_market_anomaly_digest(session, settings, now=now)
        assert result["status"] == "DISABLED"
        assert not called


@pytest.mark.asyncio
async def test_digest_dispatches_once_per_day_when_enabled(database, settings, monkeypatch) -> None:
    from tests.unit.test_expanded_engines import _contract

    now = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
    called: list[dict] = []

    async def fake_deliver(*args, **kwargs):
        called.append(kwargs)
        return {"status": "PROCESSED", "deliveries": [{"status": "SENT"}]}

    monkeypatch.setattr(telegram, "_deliver", fake_deliver)
    async with database.session() as session:
        contract = await _contract(session, symbol="DIGEST-SWAP-USDT")
        session.add(
            NotificationSetting(
                category="MARKET_ANOMALIES",
                enabled=True,
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=[707],
            )
        )
        session.add(_row(contract.id, "RAPID_5M_MOVE", "88", now - timedelta(hours=1)))
        for idx in range(12):
            session.add(_row(idx + 900, "RAPID_5M_MOVE", "71", now - timedelta(hours=1)))
        await session.flush()
        result = await dispatch_market_anomaly_digest(session, settings, now=now)
        assert result["status"] == "PROCESSED"
        assert len(called) == 1
        assert called[0]["message_type"] == "MARKET_ANOMALY"
        assert called[0]["payload"]["digest"] is True
        assert "market-anomaly-digest:2026-12-07" == called[0]["dedupe_key"]
    assert "DIGEST-SWAP-USDT" in (called[0]["text"])


def test_technical_name_fa_covers_spike_and_rapid_moves() -> None:
    from titan.modules.notifications.templates import technical_name_fa

    assert technical_name_fa("VOLUME_SPIKE") == "حجم غیرعادی معاملات"
    assert technical_name_fa("RAPID_5M_MOVE") == "جهش سریع ۵ دقیقه‌ای"
    assert technical_name_fa("RAPID_15M_MOVE") == "جهش سریع ۱۵ دقیقه‌ای"
