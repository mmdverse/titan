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
    assert "خبر تازه" not in text
    sl_text = _hunter_outcome_text(_row(status="SL_HIT", close_price=Decimal("103.5")), _contract(), "SL_HIT")
    assert "حد بگایی" in sl_text and "خبر تازه" not in sl_text
    exp_text = _hunter_outcome_text(_row(status="EXPIRED"), _contract(), "EXPIRED")
    assert "مهلت" in exp_text and "خبر تازه" not in exp_text
    buttons = _hunter_buttons(42)
    rows = buttons["inline_keyboard"]
    assert len(rows) == 2  # exactly two choices: enter / skip
    assert rows[0][0]["callback_data"] == "hunter-enter:42"
    assert rows[0][0]["text"] == "وارد می‌شم ✅"
    assert rows[1][0]["callback_data"] == "hunter-skip:42"
    assert rows[1][0]["text"] == "وارد نمی‌شم ❌"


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


def _live_settings() -> Settings:
    return Settings(
        environment="test",
        database_url="sqlite+aiosqlite:///:memory:",
        admin_api_key="test-admin-key",
        log_level="WARNING",
        hunter_telegram_enabled=True,
    )


def _seed_signal(session, *, user_decision=None, status="SIGNALLED"):
    from sqlalchemy import select as _select

    from titan.db.models import Contract

    async def _run():
        existing = await session.scalar(
            _select(Contract.id).where(Contract.symbol == "BTC-SWAP-USDT")
        )
        if existing is None:
            session.add(
                Contract(
                    exchange_id=1, symbol="BTC-SWAP-USDT", internal_symbol="BTC-SWAP-USDT:USDT",
                    contract_type="PERPETUAL", trading_status="TRADING",
                    base_asset="BTC", quote_asset="USDT", settle_asset="USDT",
                    is_active=True, is_crypto=True,
                )
            )
            await session.flush()
        row = _row(contract_id=1, status=status, user_decision=user_decision)
        session.add(row)
        await session.flush()
        return row

    return _run()


async def test_hunter_transition_requires_entered_decision(database) -> None:
    settings = _live_settings()
    async with database.session() as session:
        await _seed_signal(session, user_decision=None)
        await session.commit()
    # pending (no choice yet): never tracked
    async with database.session() as session:
        out = await notify_hunter_transition(session, settings, signal_id=1, status="TP_HIT")
        assert out["status"] == "NOT_TRACKED"
        # extra notifications (management nudges) are hard-blocked
        out2 = await notify_hunter_transition(
            session, settings, signal_id=1, status="BREAKEVEN_ARMED"
        )
        assert out2["status"] == "SUPPRESSED"
        out3 = await notify_hunter_transition(session, settings, signal_id=1, status="PARTIAL_2R")
        assert out3["status"] == "SUPPRESSED"


async def test_confirm_and_dismiss_flow(database, monkeypatch) -> None:
    settings = _live_settings()
    calls = {"deleted": [], "edited": []}

    async def fake_delete(_settings, chat_id, message_id):
        calls["deleted"].append((chat_id, message_id))
        return "DELETED"

    async def fake_edit(_settings, chat_id, message_id, markup):
        calls["edited"].append((chat_id, message_id, markup))
        return "EDITED"

    monkeypatch.setattr(
        "titan.modules.notifications.telegram.delete_telegram_message", fake_delete
    )
    monkeypatch.setattr(
        "titan.modules.notifications.telegram.edit_telegram_reply_markup", fake_edit
    )
    from titan.db.models import TelegramDelivery
    from titan.modules.notifications.telegram import (
        confirm_hunter_entry,
        dismiss_hunter_signal,
    )

    async with database.session() as session:
        await _seed_signal(session)
        session.add(
            TelegramDelivery(
                dedupe_key="hunter:1:111", chat_id="111", message_type="HUNTER_SIGNAL",
                payload={}, status="SENT", telegram_message_id="77",
            )
        )
        await session.commit()

    # enter -> message stays, buttons resolved, tracking allowed
    async with database.session() as session:
        out = await confirm_hunter_entry(session, settings, 1)
        assert out["status"] == "ENTERED"
        await session.commit()
        row = await session.get(HunterSignal, 1)
        assert row.user_decision == "ENTERED" and row.status == "SIGNALLED"
    assert calls["edited"] and calls["edited"][0][2]["inline_keyboard"][0][0]["text"] == "وارد شدی ✅"
    assert calls["deleted"] == []
    # second decision is rejected
    async with database.session() as session:
        out2 = await confirm_hunter_entry(session, settings, 1)
        assert out2["status"] == "ALREADY_DECIDED"
        out3 = await dismiss_hunter_signal(session, settings, 1, decision="SKIPPED")
        assert out3["status"] == "ALREADY_DECIDED"

    # a fresh signal: skip -> message deleted at once, never tracked
    async with database.session() as session:
        row = await _seed_signal(session)
        await session.flush()
        session.add(
            TelegramDelivery(
                dedupe_key=f"hunter:{row.id}:111", chat_id="111",
                message_type="HUNTER_SIGNAL", payload={}, status="SENT",
                telegram_message_id="88",
            )
        )
        await session.commit()
        second_id = row.id
    async with database.session() as session:
        out4 = await dismiss_hunter_signal(
            session, settings, second_id, decision="SKIPPED"
        )
        assert out4["status"] == "DISMISSED"
        await session.commit()
        row = await session.get(HunterSignal, second_id)
        assert row.status == "SKIPPED" and row.user_decision == "SKIPPED"
        assert row.message_deleted_at is not None
    assert ("111", "88") in calls["deleted"]

    # a closed signal cannot be chosen anymore
    async with database.session() as session:
        row = await _seed_signal(session, status="TP_HIT", user_decision="ENTERED")
        await session.flush()
        closed_id = row.id
        await session.commit()
    async with database.session() as session:
        out5 = await confirm_hunter_entry(session, settings, closed_id)
        assert out5["status"] == "ALREADY_CLOSED"
