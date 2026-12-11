"""P4: hunter Telegram (Persian texts, buttons, reply-threading) + legacy gates."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

from titan.core.config import Settings
from titan.db.models import Contract, HunterSignal
from titan.modules.notifications.telegram import (
    _hunter_buttons,
    _hunter_outcome_text,
    _hunter_text,
    notify_hunter_signal,
    notify_hunter_transition,
)
from titan.workers.jobs import run_day_hunt_signals, run_paper_trading, run_strategy_signals


def _row(**over) -> HunterSignal:
    data = dict(
        contract_id=1,
        symbol="BTC-SWAP-USDT",
        direction="up",
        timeframe="1h",
        status="SIGNALLED",
        detected_at=datetime.now(tz=UTC),
        detected_price=Decimal("105.5"),
        entry_zone_low=Decimal("105.3"),
        entry_zone_high=Decimal("105.8"),
        sl_price=Decimal("103.5"),
        tp_price=Decimal("120.0"),
        target_basis="structure_high",
        gross_rr=Decimal("7.5"),
        net_rr=Decimal("7.2"),
        risk_pct=Decimal("1"),
    )
    data.update(over)
    return HunterSignal(**data)


def _contract() -> Contract:
    return Contract(symbol="BTC-SWAP-USDT", tick_size=Decimal("0.1"))


def test_hunter_signal_text_has_mission_fields() -> None:
    text = _hunter_text(_row(), _contract())
    assert "لانگ" in text
    assert "BTC/USDT" in text  # symbol_fa normalizes the raw Toobit symbol
    assert "105.3" in text and "105.8" in text  # entry zone
    assert "103.5" in text  # stop
    assert "120" in text  # target
    assert "خالص (R:R)" in text and "7.2" in text  # net RR
    assert "سقف ساختار ۲۴ ساعته" in text  # target basis
    short_text = _hunter_text(_row(direction="down"), _contract())
    assert "شورت" in short_text


def test_hunter_outcome_text_and_buttons() -> None:
    row = _row(status="TP_HIT", close_price=Decimal("120.0"))
    text = _hunter_outcome_text(row, _contract(), "TP_HIT")
    assert "تارگت" in text and "120" in text
    buttons = _hunter_buttons(42)
    rows = buttons["inline_keyboard"]
    assert rows[0][0]["callback_data"] == "hunter-ack:42"
    assert rows[1][0]["callback_data"] == "hunter-status:42"


def test_hunter_notify_disabled_by_default_no_db_touch() -> None:
    settings = Settings()
    assert settings.hunter_telegram_enabled is False
    out = asyncio.run(notify_hunter_signal(None, settings, 1))  # type: ignore[arg-type]
    assert out["status"] == "DISABLED"
    out2 = asyncio.run(notify_hunter_transition(None, settings, signal_id=1, status="TP_HIT"))  # type: ignore[arg-type]
    assert out2["status"] == "DISABLED"


def test_legacy_generation_gated() -> None:
    settings = Settings()
    assert settings.legacy_signals_enabled is True
    settings.legacy_signals_enabled = False
    for job in (run_strategy_signals, run_day_hunt_signals, run_paper_trading):
        out = asyncio.run(job(None, settings))  # type: ignore[arg-type]
        assert out["status"] == "SKIPPED"
        assert "retired" in out["reason"]
