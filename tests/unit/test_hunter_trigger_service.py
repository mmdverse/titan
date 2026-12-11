from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from titan.db.models import Contract, HunterPremoveWatch, HunterSignal, MarketCandle
from titan.hunter.data.events import TradeTick
from titan.hunter.data.service import HunterDataService
from titan.hunter.trigger.service import HunterTriggerService

NOW = datetime.now(tz=UTC).replace(microsecond=0)

H1_BARS = [
    (100, 102, 99.5, 101.5), (101.5, 102.2, 99, 100.5),
    (100.5, 103, 100.2, 102.5), (102.5, 102.8, 100.8, 101.2),
    (101.2, 103.2, 100.7, 102.7), (102.7, 103.4, 100.2, 101.7),
    (101.7, 104.2, 101.4, 103.7), (103.7, 104, 102, 102.4),
    (102.4, 106, 102.2, 105.5),
    (105.5, 105.8, 103.5, 104), (104, 104.5, 103.6, 103.9),
    (103.9, 105.6, 103.7, 105.3),
]


def _tick(price: str, qty: str, ts: datetime, trade_id: str = "1") -> TradeTick:
    p = Decimal(price)
    return TradeTick(
        symbol="AAA-SWAP-USDT", trade_id=trade_id, ts=ts,
        price=p, qty=Decimal(qty), taker_buy=True, is_replay=False, received_at=ts,
    )


async def _seed(database) -> None:
    async with database.session() as session:
        session.add(
            Contract(
                exchange_id=1, symbol="AAA-SWAP-USDT", internal_symbol="AAA-SWAP-USDT:USDT",
                contract_type="PERPETUAL", trading_status="TRADING",
                base_asset="AAA", quote_asset="USDT", settle_asset="USDT",
                is_active=True, is_crypto=True,
            )
        )
        await session.flush()
        for i, (o, h, lo, c) in enumerate(H1_BARS):
            t = NOW - timedelta(minutes=5 * (len(H1_BARS) - i))
            session.add(MarketCandle(
                contract_id=1, timeframe="5m", open_time=t, close_time=t + timedelta(minutes=5),
                open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(lo)),
                close=Decimal(str(c)), volume=Decimal("100"), is_closed=True,
            ))
        session.add(HunterPremoveWatch(
            contract_id=1, timeframe="5m", direction="up", status="PREDICTED",
            first_seen_at=NOW - timedelta(hours=2), last_seen_at=NOW - timedelta(hours=1),
            predicted_at=NOW - timedelta(hours=1), predicted_price=Decimal("104"),
            start_zone_low=Decimal("103.9"), start_zone_high=Decimal("105"),
            readiness=Decimal("1"), signs={"vol_expansion": True},
            features={
                "high_window": 120.0, "low_window": 80.0,
                "base_vol_per_min": 5.0, "vol_ratio": 2.0,
            },
            horizon_hours=Decimal("2"),
        ))
        await session.commit()


@pytest.mark.asyncio
async def test_trigger_creates_monitors_and_finalizes_quality(database, settings, monkeypatch) -> None:
    await _seed(database)
    data_service = HunterDataService(settings)  # owns the shared quality recorder
    monkeypatch.setattr(
        "titan.hunter.trigger.service.get_trigger_data_service", lambda: data_service
    )
    service = HunterTriggerService(settings)
    service._database = database
    await service._load_episodes()

    # call-time clock: the pressure window is relative to the real current time
    t0 = datetime.now(tz=UTC)
    # pressure: 10 units in the rolling minute vs baseline 5/min → ratio 2.0
    for i in range(10):
        await service._on_tick(_tick("104.9", "1", t0 - timedelta(seconds=50 - i), str(i)))
    assert service._pressure_ratio("AAA-SWAP-USDT", 5.0) == pytest.approx(2.0)

    # trigger tick beyond the zone edge (105.0), near the confirmation extreme (105.6)
    await service._on_tick(_tick("105.5", "1", t0 - timedelta(seconds=30), "t1"))
    async with database.session() as session:
        rows = (await session.scalars(select(HunterSignal))).all()
        assert len(rows) == 1
        signal = rows[0]
        assert signal.status == "SIGNALLED"
        assert signal.direction == "up" and signal.timeframe == "5m"
        assert float(signal.net_rr) >= 4.0
        assert signal.target_basis == "structure_high"
        assert signal.evidence["gates"]["pressure_forming"] is True
        assert signal.evidence["trigger"]["sl_basis"] == "price_action"
        assert float(signal.sl_price) == pytest.approx(103.5)  # PA invalidation
        sid = str(signal.id)
        # the owner pressed «وارد می‌شم» — only entered signals are tracked
        signal.user_decision = "ENTERED"
        signal.decided_at = NOW
        await session.commit()

    # the quality tracker is registered on the shared recorder
    assert sid in data_service.quality.due(NOW + timedelta(hours=1))

    # maintenance at +1h persists the entry-quality record (signal still active)
    await service._maintenance(now=NOW + timedelta(hours=1))
    async with database.session() as session:
        signal = (await session.scalars(select(HunterSignal))).one()
        assert signal.status == "SIGNALLED"
        assert signal.quality and "milestones" in signal.quality

    # SL tick: stop-first lifecycle → closed row, cooldown blocks a re-trigger
    await service._on_tick(_tick("103.4", "1", NOW - timedelta(seconds=20), "t2"))
    async with database.session() as session:
        signal = (await session.scalars(select(HunterSignal))).one()
        assert signal.status == "SL_HIT"
        assert signal.closed_at is not None
        assert float(signal.close_price) == pytest.approx(103.4)
    assert service.counters["sl_hits"] == 1

    await service._on_tick(_tick("105.1", "1", NOW - timedelta(seconds=10), "t3"))
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(HunterSignal)) == 1


@pytest.mark.asyncio
async def test_no_episode_means_no_signal(database, settings, monkeypatch) -> None:
    data_service = HunterDataService(settings)
    monkeypatch.setattr(
        "titan.hunter.trigger.service.get_trigger_data_service", lambda: data_service
    )
    service = HunterTriggerService(settings)
    service._database = database
    await service._load_episodes()
    await service._on_tick(_tick("105.1", "10", NOW, "x1"))
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(HunterSignal)) == 0


@pytest.mark.asyncio
async def test_open_signals_survive_restart(database, settings) -> None:
    """No time expiry => an ENTERED signal may live for days; a worker restart
    must restore it into monitoring (owner policy 2026-12-11)."""
    from titan.hunter.trigger.service import HunterTriggerService

    await _seed(database)
    now = datetime.now(tz=UTC)
    async with database.session() as session:
        session.add(HunterSignal(
            contract_id=1, symbol="AAA-SWAP-USDT", direction="up", timeframe="5m",
            status="SIGNALLED", detected_at=now - timedelta(days=2),
            user_decision="ENTERED", decided_at=now - timedelta(days=2),
            detected_price=Decimal("105.5"), entry_zone_low=Decimal("105.3"),
            entry_zone_high=Decimal("105.8"), sl_price=Decimal("103.5"),
            tp_price=Decimal("120.0"), target_basis="structure_high",
            gross_rr=Decimal("7.5"), net_rr=Decimal("7.2"), risk_pct=Decimal("1"),
        ))
        await session.commit()
    service = HunterTriggerService(settings)
    service._database = database
    await service._load_active_signals()
    active = service._active.get(1)
    assert active is not None
    assert active.expire_at is None  # never times out
    assert active.entry == pytest.approx(105.5)
    # a TP tick closes it after the restart
    await service._monitor_active(active, 121.0, now)
    async with database.session() as session:
        row = (await session.scalars(select(HunterSignal))).one()
        assert row.status == "TP_HIT"
    assert 1 not in service._active


@pytest.mark.asyncio
async def test_quality_time_gate_blocks_noise_hours(database, settings, monkeypatch) -> None:
    """Battery-validated (2026-12-11): decisions in skipped UTC hours/weekdays
    create NO signal row and NO message — silence, not an event."""
    await _seed(database)
    monkeypatch.setattr(
        "titan.hunter.trigger.service.get_trigger_data_service", lambda: None
    )
    settings.hunter_skip_hours_utc = ",".join(str(h) for h in range(24))  # always
    settings.hunter_skip_weekdays_utc = "0"
    service = HunterTriggerService(settings)
    service._database = database
    await service._load_episodes()
    t0 = datetime.now(tz=UTC)
    for i in range(10):
        await service._on_tick(_tick("104.9", "1", t0 - timedelta(seconds=50 - i), str(i)))
    await service._on_tick(_tick("105.5", "1", t0 - timedelta(seconds=30), "t1"))
    async with database.session() as session:
        rows = (await session.scalars(select(HunterSignal))).all()
    assert rows == []
    assert service.counters.get("signals_time_gated") == 1
    # evidence of the policy would never exist since no row is created — and
    # with the gate off the very same ticks DO create the signal (parity proof)
    settings.hunter_skip_hours_utc = ""
    settings.hunter_skip_weekdays_utc = ""
    service2 = HunterTriggerService(settings)
    service2._database = database
    await service2._load_episodes()
    for i in range(10):
        await service2._on_tick(_tick("104.9", "1", t0 - timedelta(seconds=50 - i), str(i)))
    await service2._on_tick(_tick("105.5", "1", t0 - timedelta(seconds=30), "t1"))
    async with database.session() as session:
        rows = (await session.scalars(select(HunterSignal))).all()
    assert len(rows) == 1
    assert rows[0].evidence["quality_gates"]["min_net_rr"] == 4.0


@pytest.mark.asyncio
async def test_trigger_job_skips_when_disabled(database, settings) -> None:
    from titan.workers.jobs import run_hunter_trigger_status

    assert settings.hunter_trigger_enabled is False
    result = await run_hunter_trigger_status(database, settings)
    assert result["status"] == "SKIPPED"


@pytest.mark.asyncio
async def test_decision_sweep_timeout_untrack_and_entered(database, settings) -> None:
    from titan.hunter.trigger.service import _ActiveSignal

    await _seed(database)
    service = HunterTriggerService(settings)
    service._database = database
    await service._load_episodes()
    now = datetime.now(tz=UTC)

    def _signal(detected_at, user_decision=None, status="SIGNALLED") -> HunterSignal:
        return HunterSignal(
            contract_id=1, symbol="AAA-SWAP-USDT", direction="up", timeframe="5m",
            status=status, detected_at=detected_at, user_decision=user_decision,
            decided_at=None, detected_price=Decimal("105.5"),
            entry_zone_low=Decimal("105.3"), entry_zone_high=Decimal("105.8"),
            sl_price=Decimal("103.5"), tp_price=Decimal("120.0"),
            target_basis="structure_high", gross_rr=Decimal("7.5"),
            net_rr=Decimal("7.2"), risk_pct=Decimal("1"),
        )

    def _active(sid: int, contract_id: int = 1) -> _ActiveSignal:
        return _ActiveSignal(
            signal_id=sid, contract_id=contract_id, symbol="AAA-SWAP-USDT",
            direction="up", sl=103.5, tp=120.0,
            detected_at=now - timedelta(minutes=20),
            expire_at=now + timedelta(hours=3), entry=105.5,
        )

    # 1) undecided past the window -> auto-deleted and never tracked
    async with database.session() as session:
        stale = _signal(now - timedelta(minutes=20))
        session.add(stale)
        await session.commit()
        stale_id = stale.id
    service._active[1] = _active(stale_id)
    await service._decision_sweep(now)
    async with database.session() as session:
        row = await session.get(HunterSignal, stale_id)
        assert row.status == "SKIPPED" and row.user_decision == "TIMEOUT"
        assert row.message_deleted_at is not None
    assert 1 not in service._active
    assert service.counters["timeout_dismissed"] == 1

    # 2) entered signals are never swept, even when old
    async with database.session() as session:
        entered = _signal(now - timedelta(hours=2), user_decision="ENTERED")
        session.add(entered)
        await session.commit()
        entered_id = entered.id
    service._active[1] = _active(entered_id)
    await service._decision_sweep(now)
    async with database.session() as session:
        row = await session.get(HunterSignal, entered_id)
        assert row.status == "SIGNALLED"
    assert 1 in service._active

    # 3) a bot-skipped signal is untracked within one sweep
    async with database.session() as session:
        row = await session.get(HunterSignal, entered_id)
        row.status = "SKIPPED"
        row.user_decision = "SKIPPED"
        row.closed_at = now
        await session.commit()
    await service._decision_sweep(now)
    assert 1 not in service._active

    # 4) undecided within the window is left alone (message stays)
    async with database.session() as session:
        fresh = _signal(now - timedelta(minutes=5))
        session.add(fresh)
        await session.commit()
        fresh_id = fresh.id
    service._active[1] = _active(fresh_id)
    await service._decision_sweep(now)
    async with database.session() as session:
        row = await session.get(HunterSignal, fresh_id)
        assert row.status == "SIGNALLED" and row.user_decision is None
    assert 1 in service._active
