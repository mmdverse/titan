from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from titan.db.models import (
    Contract,
    Exchange,
    MarketCandle,
    MarketTicker,
    PaperTrade,
    Signal,
    StrategyDefinition,
)
from titan.modules.paper.engine import execute_signal, get_or_create_account, update_open_positions


async def _seed(database, settings):
    async with database.session() as session:
        exchange = Exchange(code="TOOBIT", name="Toobit", rest_url="https://api.toobit.com")
        session.add(exchange)
        await session.flush()
        contract = Contract(
            exchange_id=exchange.id,
            symbol="BTC-SWAP-USDT",
            internal_symbol="BTCUSDT",
            base_asset="BTC",
            quote_asset="USDT",
            settle_asset="USDT",
            contract_type="PERPETUAL",
            trading_status="TRADING",
            is_active=True,
            tier="CORE",
            asset_score=Decimal("90"),
            data_quality_score=Decimal("100"),
            max_leverage=Decimal("10"),
            step_size=Decimal("0.001"),
        )
        session.add(contract)
        strategy = StrategyDefinition(
            name="test_strategy",
            version="1",
            description="test",
            status="PAPER_TRADING",
            parameters={},
            compatible_regimes=[],
        )
        session.add(strategy)
        await session.flush()
        now = datetime.now(tz=UTC)
        signal = Signal(
            contract_id=contract.id,
            strategy_id=strategy.id,
            direction="LONG",
            timeframe="1h",
            status="PENDING",
            entry_low=Decimal("100"),
            entry_high=Decimal("100"),
            stop_loss=Decimal("95"),
            tp1=Decimal("105"),
            tp2=Decimal("110"),
            tp3=None,
            risk_reward=Decimal("2"),
            signal_score=Decimal("0.9"),
            asset_score=Decimal("90"),
            market_regime="STRONG_BULLISH_TREND",
            confirmations={},
            risk_details={},
            invalidation_condition="close below stop",
            data_timestamp=now,
            expires_at=now + timedelta(minutes=5),
            dedupe_key="test-signal",
        )
        session.add(signal)
        session.add(
            MarketTicker(
                contract_id=contract.id,
                observed_at=now,
                last_price=Decimal("100"),
                mark_price=Decimal("100"),
            )
        )
        await session.flush()
        return contract.id, signal.id


@pytest.mark.asyncio
async def test_paper_opens_and_closes_on_stop(database, settings) -> None:
    contract_id, signal_id = await _seed(database, settings)
    async with database.session() as session:
        account = await get_or_create_account(session, settings)
        signal = await session.get(Signal, signal_id)
        contract = await session.get(Contract, contract_id)
        result = await execute_signal(session, settings, account, signal, contract)
        assert result["status"] == "OPENED"
        trade = await session.scalar(select(PaperTrade).where(PaperTrade.signal_id == signal_id))
        assert trade is not None
        assert trade.status == "OPEN"
        entry_time = trade.entry_time
        session.add(
            MarketCandle(
                contract_id=contract_id,
                timeframe="1h",
                open_time=entry_time + timedelta(minutes=1),
                close_time=entry_time + timedelta(hours=1),
                open=Decimal("100"),
                high=Decimal("106"),
                low=Decimal("94"),
                close=Decimal("95"),
                volume=Decimal("10"),
                is_closed=True,
                quality_flags=[],
            )
        )
        await session.flush()
        events = await update_open_positions(session, settings, account)
        await session.flush()
        await session.refresh(trade)
        assert trade.status == "CLOSED"
        assert trade.details["exit_reason"] == "STOP_LOSS"
        assert float(trade.net_pnl) < 0
        assert not any(target.get("hit") for target in trade.take_profits)
        assert any(event["reason"] == "STOP_LOSS" for event in events)
        stop_event = next(event for event in events if event.get("event_type") == "STOP_LOSS")
        assert stop_event["final"] is True
        assert stop_event["net_pnl"] == float(trade.net_pnl)
        assert any(event["status"] == "CLOSED" for event in events)


@pytest.mark.asyncio
async def test_paper_takes_profits_without_double_counting_entry_fee(database, settings) -> None:
    contract_id, signal_id = await _seed(database, settings)
    async with database.session() as session:
        account = await get_or_create_account(session, settings)
        starting_balance = float(account.balance)
        signal = await session.get(Signal, signal_id)
        contract = await session.get(Contract, contract_id)
        await execute_signal(session, settings, account, signal, contract)
        trade = await session.scalar(select(PaperTrade).where(PaperTrade.signal_id == signal_id))
        entry_time = trade.entry_time
        session.add(
            MarketCandle(
                contract_id=contract_id,
                timeframe="1h",
                open_time=entry_time + timedelta(minutes=1),
                close_time=entry_time + timedelta(hours=1),
                open=Decimal("100"),
                high=Decimal("111"),
                low=Decimal("99"),
                close=Decimal("110"),
                volume=Decimal("10"),
                is_closed=True,
                quality_flags=[],
            )
        )
        await session.flush()
        events = await update_open_positions(session, settings, account)
        await session.flush()
        await session.refresh(trade)
        await session.refresh(account)
        assert trade.status == "CLOSED"
        assert trade.details["exit_reason"] == "TAKE_PROFIT"
        assert float(trade.net_pnl) > 0
        assert float(account.balance) == pytest.approx(starting_balance + float(trade.net_pnl))
        assert float(account.equity) == pytest.approx(float(account.balance))
        final_tp = next(event for event in events if event.get("event_type") == "TP2")
        assert final_tp["final"] is True
        assert final_tp["net_pnl_final"] == pytest.approx(float(trade.net_pnl))
