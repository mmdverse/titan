from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select

from titan.db.models import (
    Contract,
    Exchange,
    MarketCandle,
    MarketTicker,
)
from titan.exchange.toobit.schemas import Candle
from titan.modules.market_data.collector import derive_candles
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
async def test_short_term_same_bar_dedupe_and_zero_cooldown(database) -> None:
    from titan.modules.short_term.service import SetupCandidate, _cooldown_active, _persist_candidate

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
    from titan.modules.short_term.service import SetupCandidate, _persist_candidate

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

