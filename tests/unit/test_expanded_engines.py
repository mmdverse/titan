from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select

from titan.db.models import (
    Contract,
    Exchange,
    FloorAlert,
    FloorAlertEvent,
    FloorLevel,
    MarketAnomaly,
    MarketCandle,
    MarketCondition,
    MarketOverviewSnapshot,
    MarketTicker,
    ShortTermSignal,
)
from titan.exchange.toobit.schemas import Candle
from titan.modules.floors.config import PRESETS, get_floor_settings
from titan.modules.floors.service import _alert_for_level, apply_floor_preset, expire_floor_alerts
from titan.modules.market_data.collector import derive_candles
from titan.modules.monitoring.anomalies import detect_market_anomalies
from titan.modules.monitoring.overview import capture_market_overview
from titan.modules.short_term.engine import detect_short_term_setups
from titan.modules.short_term.service import (
    get_short_term_settings,
    scan_contract_short_term,
    update_short_term_lifecycle,
)


def _trend_frame(rows: int = 300, *, direction: str = "UP") -> pd.DataFrame:
    position = np.arange(rows)
    if direction == "UP":
        close = 100 + position * 0.08 + np.sin(position / 5) * 1.2
    else:
        close = 200 - position * 0.08 + np.sin(position / 5) * 1.2
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) + 0.7
    low = np.minimum(open_, close) - 0.7
    if direction == "UP":
        open_[-1] = close[-2] - 0.2
        close[-1] = close[-2] + 0.5
        high[-1] = close[-1] + 0.2
        low[-1] = close[-2] - 0.8
    else:
        open_[-1] = close[-2] + 0.2
        close[-1] = close[-2] - 0.5
        high[-1] = close[-2] + 0.8
        low[-1] = close[-1] - 0.2
    volume = np.full(rows, 1000.0)
    volume[-1] = 2000.0
    index = pd.date_range("2026-01-01", periods=rows, freq="h", tz="UTC")
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=index,
    )


def test_short_term_engine_generates_explainable_long_and_short_setups() -> None:
    long_candidates = detect_short_term_setups(_trend_frame(direction="UP"), "1h", higher_timeframe_bias=0.3)
    short_candidates = detect_short_term_setups(
        _trend_frame(direction="DOWN"), "1h", higher_timeframe_bias=-0.3
    )
    assert long_candidates and long_candidates[0].direction == "LONG"
    assert short_candidates and short_candidates[0].direction == "SHORT"
    for candidate in (long_candidates[0], short_candidates[0]):
        assert 0 <= candidate.score <= 100
        assert candidate.risk_reward == 2
        assert candidate.entry_low < candidate.entry_high
        assert candidate.reasons and candidate.indicators
        assert candidate.stop_loss > 0
        if candidate.direction == "LONG":
            assert candidate.stop_loss < candidate.entry_low < candidate.tp1 < candidate.tp2 < candidate.tp3
        else:
            assert candidate.stop_loss > candidate.entry_high > candidate.tp1 > candidate.tp2 > candidate.tp3


def test_short_term_detection_is_causal_for_same_closed_prefix() -> None:
    frame = _trend_frame(direction="UP")
    baseline = detect_short_term_setups(frame, "1h", higher_timeframe_bias=0.2)
    assert baseline
    future_index = pd.date_range(frame.index[-1] + timedelta(hours=1), periods=20, freq="h", tz="UTC")
    future = pd.DataFrame(
        {
            "open": 50.0,
            "high": 51.0,
            "low": 40.0,
            "close": 45.0,
            "volume": 10_000.0,
        },
        index=future_index,
    )
    combined = pd.concat([frame, future])
    same_prefix = detect_short_term_setups(combined.iloc[: len(frame)], "1h", higher_timeframe_bias=0.2)
    assert [(item.setup, item.direction, item.score) for item in same_prefix] == [
        (item.setup, item.direction, item.score) for item in baseline
    ]


def test_derivation_requires_every_component_bar() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    candles = []
    for minute in range(6):
        if minute == 3:
            continue
        opened = start + timedelta(minutes=minute)
        candles.append(
            Candle(
                symbol="TEST-SWAP-USDT",
                timeframe="1m",
                open_time=opened,
                close_time=opened + timedelta(minutes=1),
                open=Decimal("100") + minute,
                high=Decimal("102") + minute,
                low=Decimal("99") + minute,
                close=Decimal("101") + minute,
                volume=Decimal("10"),
                quote_volume=Decimal("1000"),
                trade_count=5,
                taker_buy_base_volume=Decimal("4"),
                taker_buy_quote_volume=Decimal("400"),
                is_closed=True,
            )
        )
    assert (
        derive_candles(
            candles,
            source_timeframe="1m",
            target_timeframe="5m",
            now=start + timedelta(minutes=10),
        )
        == []
    )
    complete = list(candles)
    complete.append(
        Candle(
            symbol="TEST-SWAP-USDT",
            timeframe="1m",
            open_time=start + timedelta(minutes=3),
            close_time=start + timedelta(minutes=4),
            open=Decimal("103"),
            high=Decimal("105"),
            low=Decimal("102"),
            close=Decimal("104"),
            volume=Decimal("10"),
            quote_volume=Decimal("1000"),
            trade_count=5,
            taker_buy_base_volume=Decimal("4"),
            taker_buy_quote_volume=Decimal("400"),
            is_closed=True,
        )
    )
    derived = derive_candles(
        complete,
        source_timeframe="1m",
        target_timeframe="5m",
        now=start + timedelta(minutes=10),
    )
    assert len(derived) == 1
    assert derived[0].open_time == start
    assert derived[0].open == Decimal("100")
    assert derived[0].close == Decimal("105")
    assert derived[0].high == Decimal("106")
    assert derived[0].low == Decimal("99")
    assert derived[0].volume == Decimal("50")
    assert derived[0].trade_count == 25


async def _contract(session, *, symbol: str = "TEST-SWAP-USDT", is_crypto: bool = True) -> Contract:
    exchange = await session.scalar(select(Exchange).where(Exchange.code == "toobit"))
    if exchange is None:
        exchange = Exchange(
            code="toobit",
            name="Toobit",
            rest_url="https://api.toobit.com",
            websocket_url="wss://stream.toobit.com/quote/ws/v1",
            is_active=True,
        )
        session.add(exchange)
        await session.flush()
    row = Contract(
        exchange_id=exchange.id,
        symbol=symbol,
        internal_symbol=symbol.replace("-", "/"),
        base_asset=symbol.split("-")[0],
        quote_asset="USDT",
        settle_asset="USDT",
        contract_type="PERPETUAL",
        trading_status="TRADING",
        is_active=True,
        tier="UNIVERSE",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.01"),
        min_quantity=Decimal("0.01"),
        contract_size=Decimal("1"),
        asset_class="CRYPTO" if is_crypto else "METAL",
        is_crypto=is_crypto,
        metadata_json={"isRwa": not is_crypto},
    )
    session.add(row)
    await session.flush()
    return row


def _store_frame(session, contract: Contract, frame: pd.DataFrame, timeframe: str, now: datetime) -> None:
    interval = {"1h": timedelta(hours=1), "1m": timedelta(minutes=1)}[timeframe]
    for position, (_, row) in enumerate(frame.iterrows()):
        open_time = now - (len(frame) - position) * interval
        session.add(
            MarketCandle(
                contract_id=contract.id,
                timeframe=timeframe,
                open_time=open_time,
                close_time=open_time + interval,
                open=Decimal(str(row["open"])),
                high=Decimal(str(row["high"])),
                low=Decimal(str(row["low"])),
                close=Decimal(str(row["close"])),
                volume=Decimal(str(row["volume"])),
                quote_volume=Decimal("100000"),
                is_closed=True,
                quality_flags=[],
                source="test",
            )
        )


@pytest.mark.asyncio
async def test_short_term_service_persists_and_manages_lifecycle(database) -> None:
    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    frame = _trend_frame(direction="UP")
    async with database.session() as session:
        contract = await _contract(session)
        _store_frame(session, contract, frame, "1h", now)
        settings_row = await get_short_term_settings(session)
        assert settings_row is not None
        settings_row.timeframes = ["1h"]
        settings_row.min_score = 0
        result = await scan_contract_short_term(
            session, contract, settings_row, now=now, timeframes=("1h",), history_bars=400
        )
        assert result["signals_created"] >= 1
        signal = await session.scalar(select(ShortTermSignal))
        assert signal is not None
        assert signal.direction == "LONG"
        assert signal.status == "NEW"
        stop = float(signal.stop_loss)
        entry = float(signal.entry_high)
        session.add(
            MarketCandle(
                contract_id=contract.id,
                timeframe="1h",
                open_time=now,
                close_time=now + timedelta(hours=1),
                open=Decimal(str(entry)),
                high=Decimal(str(entry + 0.1)),
                low=Decimal(str(stop - 1)),
                close=Decimal(str(stop - 0.5)),
                volume=Decimal("1000"),
                is_closed=True,
                quality_flags=[],
                source="test",
            )
        )
        await session.commit()
        lifecycle = await update_short_term_lifecycle(database, now=now + timedelta(hours=1))
        assert lifecycle["checked"] >= 1
        assert lifecycle["stopped"] >= 1
        assert any(
            event["signal_id"] == signal.id and event["status"] == "STOPPED"
            for event in lifecycle["transitions"]
        )
        await session.refresh(signal)
        assert signal.status == "STOPPED"


@pytest.mark.asyncio
async def test_floor_break_updates_existing_alert_even_below_current_filter(database) -> None:
    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    async with database.session() as session:
        contract = await _contract(session)
        settings_row = await get_floor_settings(session)
        assert settings_row is not None
        settings_row = await apply_floor_preset(session, PRESETS["SENSITIVE"])
        settings_row.min_score = 99
        level = FloorLevel(
            identity_key=f"{contract.id}:1h:SWING_LOW:test",
            contract_id=contract.id,
            timeframe="1h",
            floor_type="SWING_LOW",
            status="ACTIVE",
            price_low=Decimal("100"),
            price_high=Decimal("101"),
            reference_price=Decimal("100.5"),
            strength_score=Decimal("50"),
            components={},
            touches=2,
            reaction_percent=Decimal("1"),
            origin_time=now - timedelta(hours=10),
            confirmed_at=now - timedelta(hours=5),
            first_seen_at=now - timedelta(hours=5),
            last_seen_at=now,
            expires_at=now + timedelta(hours=1),
            is_active=True,
            details={"reasons": ["test"]},
        )
        session.add(level)
        await session.flush()
        alert = FloorAlert(
            dedupe_key=f"floor-level:{level.id}",
            contract_id=contract.id,
            floor_level_id=level.id,
            timeframe="1h",
            floor_type="SWING_LOW",
            stage="TOUCHED",
            status="NEW",
            score=Decimal("50"),
            price=Decimal("100.5"),
            floor_low=Decimal("100"),
            floor_high=Decimal("101"),
            distance_percent=Decimal("0.5"),
            touches=2,
            confirming_timeframes=["1h"],
            reasons=[],
            details={},
            first_seen_at=now - timedelta(hours=1),
            last_updated_at=now - timedelta(hours=1),
            expires_at=now + timedelta(hours=1),
        )
        session.add(alert)
        await session.flush()
        index = pd.date_range(end=now - timedelta(hours=1), periods=30, freq="h", tz="UTC")
        close = np.full(30, 101.0)
        frame = pd.DataFrame(
            {
                "open": close,
                "high": close + 1,
                "low": close - 1,
                "close": close,
                "volume": np.full(30, 1000.0),
            },
            index=index,
        )
        frame.iloc[-1, frame.columns.get_loc("open")] = 96
        frame.iloc[-1, frame.columns.get_loc("high")] = 97
        frame.iloc[-1, frame.columns.get_loc("low")] = 94
        frame.iloc[-1, frame.columns.get_loc("close")] = 95
        updated, should_notify = await _alert_for_level(
            session, contract, level, frame, settings_row, now=now
        )
        assert updated is not None and updated.status == "BROKEN"
        assert updated.stage == "BROKEN"
        assert should_notify
        assert level.is_active is False
        alert.expires_at = now - timedelta(minutes=1)
        alert.status = "UPDATED"
        await session.flush()
        assert await expire_floor_alerts(session, now=now) == 1
        assert alert.status == "EXPIRED"
        event_types = set((await session.scalars(select(FloorAlertEvent.event_type))).all())
        assert {"STAGE_CHANGED", "EXPIRED"} <= event_types


@pytest.mark.asyncio
async def test_anomaly_detection_does_not_require_a_ticker(database) -> None:
    now = datetime.now(tz=UTC).replace(second=0, microsecond=0)
    async with database.session() as session:
        contract = await _contract(session, symbol="NO-TICKER-SWAP-USDT")
        for position in range(25):
            opened = now - timedelta(minutes=25 - position)
            price = Decimal("10") + Decimal(position) / Decimal("100")
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="1m",
                    open_time=opened,
                    close_time=opened + timedelta(minutes=1),
                    open=price,
                    high=price + Decimal("0.1"),
                    low=price - Decimal("0.1"),
                    close=price,
                    volume=Decimal("1000") if position == 24 else Decimal("100"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )
        await session.commit()
        result = await detect_market_anomalies(database, now=now)
        assert result["anomalies"] >= 1
        assert result["by_type"].get("VOLUME_SPIKE", 0) >= 1
        anomaly = await session.scalar(select(MarketAnomaly))
        assert anomaly is not None


@pytest.mark.asyncio
async def test_market_overview_is_market_wide_and_excludes_non_crypto(database) -> None:
    now = datetime.now(tz=UTC)
    async with database.session() as session:
        for index in range(10):
            contract = await _contract(session, symbol=f"COIN{index}-SWAP-USDT")
            session.add(
                MarketTicker(
                    contract_id=contract.id,
                    observed_at=now,
                    last_price=Decimal("10"),
                    price_change_percent=Decimal("-5"),
                    quote_volume_24h=Decimal("1000000"),
                    is_stale=False,
                    quality_flags=[],
                )
            )
        metal = await _contract(session, symbol="XAU-SWAP-USDT", is_crypto=False)
        session.add(
            MarketTicker(
                contract_id=metal.id,
                observed_at=now,
                last_price=Decimal("2000"),
                price_change_percent=Decimal("-99"),
                quote_volume_24h=Decimal("999999999"),
                is_stale=False,
                quality_flags=[],
            )
        )
        await session.commit()
        result = await capture_market_overview(database, now=now)
        assert result["contracts_observed"] == 10
        assert result["decliners"] == 10
        assert result["condition_ids"]
        overview = await session.scalar(select(MarketOverviewSnapshot))
        assert overview is not None
        assert overview.contracts_observed == 10
        condition_types = set((await session.scalars(select(MarketCondition.condition_type))).all())
        assert "MARKET_BROAD_DECLINE" in condition_types
        assert "MARKET_HIGH_VOLATILITY" in condition_types


@pytest.mark.asyncio
async def test_short_term_same_bar_dedupe_and_zero_cooldown(database) -> None:
    from titan.modules.short_term.engine import SetupCandidate
    from titan.modules.short_term.service import _cooldown_active, _persist_candidate

    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    async with database.session() as session:
        contract = await _contract(session, symbol="DEDUPE-SWAP-USDT")
        assert (
            await _cooldown_active(session, contract.id, "1h", "LONG", now=now, cooldown_minutes=0) is False
        )
        candidate = SetupCandidate(
            timeframe="1h",
            setup="TREND_PULLBACK",
            direction="LONG",
            score=80,
            signal_time=now,
            expires_at=now + timedelta(hours=6),
            entry_low=100,
            entry_high=101,
            stop_loss=99,
            tp1=104,
            tp2=107,
            tp3=110,
            risk_reward=2,
            reasons=["test"],
            indicators={"rsi_14": 55},
        )
        first = await _persist_candidate(session, contract, candidate)
        second = await _persist_candidate(session, contract, candidate)
        assert first is not None
        assert second is None


def test_short_term_conflict_uses_only_highest_scoring_direction() -> None:
    from titan.modules.short_term.engine import SetupCandidate
    from titan.modules.short_term.service import merge_setup_candidates

    now = datetime.now(tz=UTC)
    common = {
        "timeframe": "1h",
        "signal_time": now,
        "expires_at": now + timedelta(hours=6),
        "entry_low": 100,
        "entry_high": 101,
        "stop_loss": 99,
        "tp1": 104,
        "tp2": 107,
        "tp3": 110,
        "risk_reward": 2,
        "reasons": ["test"],
        "indicators": {},
    }
    long_setup = SetupCandidate(setup="TREND_PULLBACK", direction="LONG", score=82, **common)
    short_setup = SetupCandidate(setup="TREND_PULLBACK", direction="SHORT", score=40, **common)
    merged, rejected = merge_setup_candidates([long_setup, short_setup])
    assert [item.direction for item in merged] == ["LONG"]
    assert not rejected


@pytest.mark.asyncio
async def test_short_term_gap_through_entry_does_not_count_as_fill(database) -> None:
    from titan.modules.short_term.engine import SetupCandidate
    from titan.modules.short_term.service import _persist_candidate

    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    async with database.session() as session:
        contract = await _contract(session, symbol="GAP-SWAP-USDT")
        row = await _persist_candidate(
            session,
            contract,
            SetupCandidate(
                timeframe="1h",
                setup="TREND_PULLBACK",
                direction="LONG",
                score=80,
                signal_time=now,
                expires_at=now + timedelta(hours=6),
                entry_low=100,
                entry_high=101,
                stop_loss=99,
                tp1=104,
                tp2=107,
                tp3=110,
                risk_reward=2,
                reasons=["test"],
                indicators={},
            ),
        )
        assert row is not None
        await session.commit()
        session.add(
            MarketCandle(
                contract_id=contract.id,
                timeframe="1h",
                open_time=now,
                close_time=now + timedelta(hours=1),
                open=Decimal("97"),
                high=Decimal("98"),
                low=Decimal("95"),
                close=Decimal("96"),
                volume=Decimal("1000"),
                is_closed=True,
                quality_flags=[],
                source="test",
            )
        )
        await session.commit()
        result = await update_short_term_lifecycle(database, now=now + timedelta(hours=1))
        assert result["activated"] == 0
        await session.refresh(row)
        assert row.status == "NEW"


@pytest.mark.asyncio
async def test_quiet_floor_alert_keeps_its_validity_without_re_notifying(database) -> None:
    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    async with database.session() as session:
        contract = await _contract(session, symbol="QUIET-FLOOR-SWAP-USDT")
        settings_row = await get_floor_settings(session)
        assert settings_row is not None
        settings_row.floor_types = ["SWING_LOW"]
        settings_row.stages = ["APPROACHING", "TOUCHED", "PROBABLE_FLOOR", "CONFIRMED_REVERSAL"]
        settings_row.min_score = 0
        settings_row.min_confirmations = 1
        level = FloorLevel(
            identity_key=f"{contract.id}:1h:SWING_LOW:quiet",
            contract_id=contract.id,
            timeframe="1h",
            floor_type="SWING_LOW",
            status="ACTIVE",
            price_low=Decimal("100"),
            price_high=Decimal("101"),
            reference_price=Decimal("100.5"),
            strength_score=Decimal("50"),
            components={},
            touches=2,
            reaction_percent=Decimal("1"),
            origin_time=now - timedelta(hours=10),
            confirmed_at=now - timedelta(hours=5),
            first_seen_at=now - timedelta(hours=5),
            last_seen_at=now,
            expires_at=now + timedelta(hours=1),
            is_active=True,
            details={"reasons": ["test"]},
        )
        session.add(level)
        await session.flush()
        original_expiry = now + timedelta(minutes=10)
        alert = FloorAlert(
            dedupe_key=f"floor-level:{level.id}",
            contract_id=contract.id,
            floor_level_id=level.id,
            timeframe="1h",
            floor_type="SWING_LOW",
            stage="APPROACHING",
            status="NEW",
            score=Decimal("50"),
            price=Decimal("101"),
            floor_low=Decimal("100"),
            floor_high=Decimal("101"),
            distance_percent=Decimal("0.5"),
            touches=2,
            confirming_timeframes=["1h"],
            reasons=[],
            details={},
            first_seen_at=now - timedelta(hours=1),
            last_updated_at=now - timedelta(hours=1),
            expires_at=original_expiry,
        )
        session.add(alert)
        await session.flush()
        index = pd.date_range(end=now - timedelta(hours=1), periods=30, freq="h", tz="UTC")
        close = np.full(30, 102.0)
        frame = pd.DataFrame(
            {
                "open": close,
                "high": close + 1,
                "low": close - 0.5,
                "close": close,
                "volume": np.full(30, 1000.0),
            },
            index=index,
        )
        updated, should_notify = await _alert_for_level(
            session, contract, level, frame, settings_row, now=now
        )
        assert updated is alert
        assert should_notify is False
        assert alert.expires_at > original_expiry


@pytest.mark.asyncio
async def test_anomaly_detection_ignores_old_candles_inside_query_window(database) -> None:
    now = datetime.now(tz=UTC).replace(second=0, microsecond=0)
    async with database.session() as session:
        contract = await _contract(session, symbol="OLD-CANDLES-SWAP-USDT")
        for position in range(25):
            opened = now - timedelta(minutes=34 - position)
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="1m",
                    open_time=opened,
                    close_time=opened + timedelta(minutes=1),
                    open=Decimal("10"),
                    high=Decimal("10.1"),
                    low=Decimal("9.9"),
                    close=Decimal("10"),
                    volume=Decimal("1000") if position == 24 else Decimal("100"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )
        await session.commit()
        result = await detect_market_anomalies(database, now=now)
        assert result["anomalies"] == 0


@pytest.mark.asyncio
async def test_market_overview_excludes_stale_and_old_tickers(database) -> None:
    now = datetime.now(tz=UTC)
    async with database.session() as session:
        for index in range(3):
            contract = await _contract(session, symbol=f"FRESH{index}-SWAP-USDT")
            session.add(
                MarketTicker(
                    contract_id=contract.id,
                    observed_at=now,
                    last_price=Decimal("10"),
                    price_change_percent=Decimal("1"),
                    quote_volume_24h=Decimal("1000"),
                    is_stale=False,
                    quality_flags=[],
                )
            )
        stale = await _contract(session, symbol="STALE-SWAP-USDT")
        session.add(
            MarketTicker(
                contract_id=stale.id,
                observed_at=now - timedelta(minutes=10),
                last_price=Decimal("10"),
                price_change_percent=Decimal("-50"),
                quote_volume_24h=Decimal("1000"),
                is_stale=False,
                quality_flags=[],
            )
        )
        await session.commit()
        result = await capture_market_overview(database, now=now)
        assert result["contracts_observed"] == 3
        assert result["stale_tickers"] == 1
        assert result["advancers"] == 3


@pytest.mark.asyncio
async def test_short_term_market_scan_tolerates_stale_ticker_skip(database) -> None:
    from titan.core.config import Settings
    from titan.modules.short_term.service import scan_short_term_market

    now = datetime.now(tz=UTC)
    async with database.session() as session:
        contract = await _contract(session, symbol="STALE-SIGNAL-SWAP-USDT")
        session.add(
            MarketTicker(
                contract_id=contract.id,
                observed_at=now - timedelta(minutes=10),
                last_price=Decimal("10"),
                price_change_percent=Decimal("1"),
                quote_volume_24h=Decimal("1000000"),
                is_stale=True,
                quality_flags=["STALE"],
            )
        )
        await session.commit()
        result = await scan_short_term_market(database, Settings(environment="test"), now=now)
        assert result["status"] == "COMPLETED"
        assert result["contracts_scanned"] == 1
        assert result["signals_created"] == 0
        assert result["reports"][0]["reason"] == "STALE_TICKER"


@pytest.mark.asyncio
async def test_floor_clusters_do_not_chain_through_pairwise_touches(database) -> None:
    from titan.modules.floors.service import cluster_contract_levels

    now = datetime.now(tz=UTC)
    async with database.session() as session:
        contract = await _contract(session, symbol="CLUSTER-SWAP-USDT")
        for timeframe, low, high in (
            ("1h", 100, 102),
            ("4h", 101, 103),
            ("1d", 102.5, 104),
        ):
            session.add(
                FloorLevel(
                    identity_key=f"{contract.id}:{timeframe}:SWING_LOW:{low}",
                    contract_id=contract.id,
                    timeframe=timeframe,
                    floor_type="SWING_LOW",
                    status="ACTIVE",
                    price_low=Decimal(str(low)),
                    price_high=Decimal(str(high)),
                    reference_price=Decimal(str((low + high) / 2)),
                    strength_score=Decimal("50"),
                    components={},
                    touches=2,
                    reaction_percent=Decimal("1"),
                    origin_time=now - timedelta(days=2),
                    confirmed_at=now - timedelta(days=1),
                    first_seen_at=now,
                    last_seen_at=now,
                    expires_at=now + timedelta(days=7),
                    is_active=True,
                    details={"atr": 0},
                )
            )
        await session.flush()
        result = await cluster_contract_levels(session, contract)
        assert result["clusters"] == 2
        rows = (
            await session.scalars(
                select(FloorLevel)
                .where(FloorLevel.contract_id == contract.id)
                .order_by(FloorLevel.reference_price)
            )
        ).all()
        assert rows[0].details["cluster_timeframes"] == ["1h", "4h"]
        assert rows[1].details["cluster_timeframes"] == ["1h", "4h"]
        assert rows[2].details["cluster_timeframes"] == ["1d"]


@pytest.mark.asyncio
async def test_redetected_broken_floor_reuses_identity_without_unique_crash(database) -> None:
    from titan.modules.floors.engine import FloorCandidate
    from titan.modules.floors.service import _upsert_levels

    now = datetime.now(tz=UTC)
    async with database.session() as session:
        contract = await _contract(session, symbol="REBORN-FLOOR-SWAP-USDT")
        candidate = FloorCandidate(
            floor_type="SWING_LOW",
            price_low=100,
            price_high=101,
            reference_price=100.5,
            origin_time=now - timedelta(hours=5),
            confirmed_at=now - timedelta(hours=2),
            touches=2,
            reaction_percent=1,
            components={},
            reasons=["test"],
            details={"atr": 1},
        )
        first = await _upsert_levels(session, contract, "1h", [candidate], now=now)
        assert first["created"] == 1
        row = await session.scalar(select(FloorLevel).where(FloorLevel.contract_id == contract.id))
        assert row is not None
        row.status = "BROKEN"
        row.is_active = False
        await session.flush()
        second = await _upsert_levels(session, contract, "1h", [candidate], now=now + timedelta(minutes=1))
        assert second["created"] == 0
        await session.refresh(row)
        assert row.is_active is True
        assert row.status == "ACTIVE"


@pytest.mark.parametrize("direction,bias", [("UP", 0.3), ("DOWN", -0.3)])
def test_short_term_timestamp_uses_nominal_interval_even_when_prior_bar_missing(direction, bias):
    frame = _trend_frame(direction=direction)
    frame = frame.drop(frame.index[-2])
    candidates = detect_short_term_setups(frame, "1h", higher_timeframe_bias=bias)
    assert candidates
    for candidate in candidates:
        assert candidate.signal_time == frame.index[-1] + timedelta(hours=1)
        assert candidate.expires_at == candidate.signal_time + timedelta(hours=24)


def test_short_term_one_minute_gap_keeps_one_minute_lifetime():
    frame = _trend_frame(direction="UP")
    frame.index = pd.date_range(frame.index[0], periods=len(frame), freq="min")
    frame = frame.drop(frame.index[-2])
    candidates = detect_short_term_setups(frame, "1m", higher_timeframe_bias=0.3)
    assert candidates
    for candidate in candidates:
        assert candidate.signal_time == frame.index[-1] + timedelta(minutes=1)
        assert candidate.expires_at == candidate.signal_time + timedelta(hours=24)
