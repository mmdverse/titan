from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from titan.db.models import (
    Contract,
    Exchange,
    MarketCandle,
    Signal,
    StrategyAssignment,
    StrategyDefinition,
)
from titan.modules.intelligence.regime import RegimeResult
from titan.modules.strategies.base import SignalIntent
from titan.modules.strategy_engine.engine import scan_assignment


class FakeStrategy:
    def prepare(self, frame):
        return frame.copy()

    def generate(self, frame, index, direction, context=None):
        return SignalIntent(
            direction=direction,
            strength=0.9,
            reference_price=float(frame.iloc[index]["close"]),
            stop_distance=2.0,
            target_r_multiples=(1.0, 2.0, 3.0),
            invalidation="test invalidation",
            reasons={"test": True},
        )


@pytest.mark.asyncio
async def test_signal_uses_bar_close_for_expiry_and_dedupes(database, settings, monkeypatch) -> None:
    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    last_open = now - timedelta(hours=1)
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
        )
        session.add(contract)
        definition = StrategyDefinition(
            name="fake_strategy",
            version="1",
            description="test",
            status="PAPER_TRADING",
            parameters={},
            compatible_regimes=[],
        )
        session.add(definition)
        await session.flush()
        assignment = StrategyAssignment(
            contract_id=contract.id,
            strategy_id=definition.id,
            direction="LONG",
            timeframe="1h",
            status="PAPER_TRADING",
            score=Decimal("1"),
            validation_metrics={},
            reason="test",
        )
        session.add(assignment)
        index = pd.date_range(last_open - timedelta(hours=249), last_open, freq="h")
        for timestamp in index:
            price = 100 + (timestamp - index[0]).total_seconds() / 3600
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="1h",
                    open_time=timestamp.to_pydatetime(),
                    close_time=(timestamp + timedelta(hours=1)).to_pydatetime(),
                    open=Decimal(str(price)),
                    high=Decimal(str(price + 1)),
                    low=Decimal(str(price - 1)),
                    close=Decimal(str(price + 0.5)),
                    volume=Decimal("100"),
                    quote_volume=Decimal("10000"),
                    is_closed=True,
                    quality_flags=[],
                )
            )
        await session.flush()
        monkeypatch.setattr(
            "titan.modules.strategy_engine.engine.detect_regime",
            lambda frame: RegimeResult("STRONG_BULLISH_TREND", 0.9, now, {}),
        )
        monkeypatch.setattr(
            "titan.modules.strategy_engine.engine.get_strategy",
            lambda name, parameters: FakeStrategy(),
        )
        result = await scan_assignment(
            session, settings, assignment, now=last_open + timedelta(hours=1, minutes=1)
        )
        assert result["status"] == "NEW"
        signal = await session.get(Signal, result["signal_id"])
        assert signal.data_timestamp.replace(tzinfo=UTC) == last_open + timedelta(hours=1)
        assert signal.expires_at.replace(tzinfo=UTC) == last_open + timedelta(hours=1, minutes=5)
        duplicate = await scan_assignment(
            session, settings, assignment, now=last_open + timedelta(hours=1, minutes=2)
        )
        assert duplicate["status"] == "DUPLICATE"
