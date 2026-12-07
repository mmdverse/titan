from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select

from titan.db.models import (
    Contract,
    Exchange,
    MarketAnomaly,
    MarketCandle,
    MarketCondition,
    MarketOverviewSnapshot,
    MarketTicker,
    ShortTermSignal,
)
from titan.exchange.toobit.schemas import Candle
from titan.modules.market_data.collector import derive_candles
from titan.modules.monitoring.anomalies import detect_market_anomalies
from titan.modules.monitoring.overview import capture_market_overview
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
    from titan.modules.short_term.service import SetupCandidate, _persist_candidate

    async with database.session() as session:
        contract = await _contract(session)
        settings_row = await get_short_term_settings(session)
        assert settings_row is not None
        settings_row.timeframes = ["1h"]
        settings_row.min_score = 0
        result = await scan_contract_short_term(
            session, contract, settings_row, now=now, timeframes=("1h",), history_bars=400
        )
        # New Sniper engine: no family has passed validation, so a scan persists nothing.
        assert result["signals_created"] == 0
        candidate = SetupCandidate(
            timeframe="1h",
            setup="BREAKOUT_RETEST",
            direction="LONG",
            score=4.5,
            signal_time=now,
            expires_at=now + timedelta(hours=24),
            entry_low=100.0,
            entry_high=100.0,
            stop_loss=98.0,
            tp1=108.0,
            tp2=108.0,
            tp3=108.0,
            risk_reward=4.5,
            reasons=["test"],
            indicators={"engine": "sniper"},
        )
        signal = await _persist_candidate(session, contract, candidate)
        assert signal is not None
        signal.notified_at = now  # lifecycle tracks delivered signals only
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
    from titan.modules.short_term.service import SetupCandidate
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



@pytest.mark.asyncio
async def test_short_term_gap_through_entry_does_not_count_as_fill(database) -> None:
    from titan.modules.short_term.service import SetupCandidate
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

