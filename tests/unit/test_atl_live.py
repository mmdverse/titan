"""Instant ATL new-low alerts: watermark rule + live-touch watcher + notify gate."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from titan.db.models import ATLAlert, ATLContractState, Contract
from titan.modules.atl.live import ATLiveWatcher, is_meaningful_new_low
from titan.modules.notifications.telegram import notify_atl_alert


def test_meaningful_new_low_rule() -> None:
    # first notification always passes (the instant touch)
    assert is_meaningful_new_low(None, Decimal("99.9")) is True
    # equal level never repeats
    assert is_meaningful_new_low("100", Decimal("100")) is False
    # less than 2% deeper is not worth a message (owner: 2% step, no timing)
    assert is_meaningful_new_low("100", Decimal("99.8")) is False
    assert is_meaningful_new_low("100", Decimal("99.7")) is False
    # exactly 2% deeper or more announces
    assert is_meaningful_new_low("100", Decimal("98.0")) is True
    assert is_meaningful_new_low("100", Decimal("97.5")) is True
    # a custom step is honoured
    assert is_meaningful_new_low("100", Decimal("99.7"), step_pct="0.25") is True
    # garbage watermark falls back to alerting
    assert is_meaningful_new_low("not-a-number", Decimal("99.7")) is True


async def _seed_atl(database) -> int:
    async with database.session() as session:
        session.add(
            Contract(
                exchange_id=1, symbol="AAA-SWAP-USDT", internal_symbol="AAA-SWAP-USDT:USDT",
                contract_type="PERPETUAL", trading_status="TRADING",
                base_asset="AAA", quote_asset="USDT", settle_asset="USDT",
                is_active=True, is_crypto=True, tick_size=Decimal("0.01"),
            )
        )
        await session.flush()
        session.add(
            ATLContractState(
                contract_id=1, contract_fingerprint="fp1", status="READY",
                atl_price=Decimal("100"), history_first_at=datetime.now(tz=UTC),
                history_has_gaps=False, details={},
            )
        )
        await session.commit()
    return 1


@pytest.mark.asyncio
async def test_notify_atl_sends_only_new_low_with_watermark(database) -> None:
    from titan.core.config import Settings

    settings = Settings(
        environment="test",
        database_url="sqlite+aiosqlite:///:memory:",
        admin_api_key="k",
        log_level="WARNING",
    )
    contract_id = await _seed_atl(database)
    now = datetime.now(tz=UTC)
    async with database.session() as session:
        near = ATLAlert(
            contract_id=contract_id, event_key="atl:1:fp1:ATL_NEAR:100",
            event_type="ATL_NEAR", observed_at=now,
            current_price=Decimal("100.4"), previous_atl=Decimal("100"),
            history_is_complete=True, timeframe="1m", details={},
        )
        pot = ATLAlert(
            contract_id=contract_id, event_key="atl:1:fp1:ATL_POTENTIAL_BREAK:100",
            event_type="ATL_POTENTIAL_BREAK", observed_at=now,
            current_price=Decimal("99.9"), previous_atl=Decimal("100"),
            history_is_complete=True, timeframe="1m", details={},
        )
        shallow = ATLAlert(
            contract_id=contract_id, event_key="atl:1:fp1:ATL_CONFIRMED:100:99.9",
            event_type="ATL_CONFIRMED", observed_at=now,
            current_price=Decimal("99.9"), previous_atl=Decimal("100"),
            new_atl=Decimal("99.9"), history_is_complete=True,
            timeframe="1m", details={},
        )
        session.add_all([near, pot, shallow])
        await session.commit()
        near_id, pot_id, shallow_id = near.id, pot.id, shallow.id

    async with database.session() as session:
        # only the new-low message survives the type gate
        assert (await notify_atl_alert(session, settings, near_id))["status"] == "SUPPRESSED"
        assert (await notify_atl_alert(session, settings, pot_id))["status"] == "SUPPRESSED"
        # watermark-less new low passes the gate (delivery is DISABLED without
        # a Telegram config — the point is it was NOT suppressed)
        out = await notify_atl_alert(session, settings, shallow_id)
        assert out["status"] != "SUPPRESSED"

    # set the watermark as if 99.9 was announced, then a non-deeper level is
    # suppressed and only a >=0.25% deeper low goes through
    async with database.session() as session:
        state = await session.scalar(
            select(ATLContractState).where(ATLContractState.contract_id == contract_id)
        )
        state.details = {"last_notified_atl": "99.9"}
        repeat = ATLAlert(
            contract_id=contract_id, event_key="atl:1:fp1:ATL_CONFIRMED:100:99.85",
            event_type="ATL_CONFIRMED", observed_at=now,
            current_price=Decimal("99.85"), previous_atl=Decimal("100"),
            new_atl=Decimal("99.85"), history_is_complete=True,
            timeframe="1m", details={},
        )
        deep = ATLAlert(
            contract_id=contract_id, event_key="atl:1:fp1:ATL_CONFIRMED:100:97.5",
            event_type="ATL_CONFIRMED", observed_at=now,
            current_price=Decimal("97.5"), previous_atl=Decimal("100"),
            new_atl=Decimal("97.5"), history_is_complete=True,
            timeframe="1m", details={},
        )
        session.add_all([repeat, deep])
        await session.commit()
        repeat_id, deep_id = repeat.id, deep.id

    async with database.session() as session:
        assert (await notify_atl_alert(session, settings, repeat_id))["status"] == "SUPPRESSED"
        out = await notify_atl_alert(session, settings, deep_id)
        assert out["status"] != "SUPPRESSED"


@pytest.mark.asyncio
async def test_live_watcher_fires_on_touch_only(database) -> None:
    from titan.core.config import Settings

    settings = Settings(
        environment="test",
        database_url="sqlite+aiosqlite:///:memory:",
        admin_api_key="k",
        log_level="WARNING",
    )
    await _seed_atl(database)
    watcher = ATLiveWatcher(settings)
    watcher._database = database
    await watcher._refresh()
    assert "AAA-SWAP-USDT" in watcher._floors

    recorded: list[Decimal] = []

    async def fake_record(floor, previous, price, ts):
        recorded.append(price)
        floor.wm_level = format(price, "f")  # mirror the real notify-side effect

    watcher._record_touch = fake_record  # type: ignore[method-assign]

    from titan.hunter.data.events import TradeTick

    def tick(price: str, is_replay: bool = False) -> TradeTick:
        ts = datetime.now(tz=UTC)
        return TradeTick(
            symbol="AAA-SWAP-USDT", trade_id="t", ts=ts, price=Decimal(price),
            qty=Decimal("1"), taker_buy=True, is_replay=is_replay, received_at=ts,
        )

    await watcher._on_tick(tick("101.0"))  # above the floor: silence
    assert recorded == []
    await watcher._on_tick(tick("99.99", is_replay=True))  # replay backlog: silence
    assert recorded == []
    await watcher._on_tick(tick("99.99"))  # instant first touch -> alert at once
    assert recorded == [Decimal("99.99")]
    await watcher._on_tick(tick("99.95"))  # <2% deeper: suppressed
    assert recorded == [Decimal("99.99")]
    await watcher._on_tick(tick("97.50"))  # >=2% deeper: the next announced low
    assert recorded == [Decimal("99.99"), Decimal("97.50")]
    assert watcher.counters["touches"] == 3
