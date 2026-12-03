from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select

from titan.db.models import BacktestRun, Contract, Exchange, StrategyDefinition
from titan.modules.research.backtest import BacktestConfig
from titan.modules.research.lab import (
    DISCOVERY_SET,
    FOCUS_TIMEFRAMES,
    RESEARCH_SOURCES,
    attach_higher_timeframe_bias,
    run_trial_once,
    validate_lab_contract,
)
from titan.modules.strategies import get_strategy, list_strategies


def _contract(**changes) -> Contract:
    values = {
        "exchange_id": 1,
        "symbol": "BTC-SWAP-USDT",
        "internal_symbol": "BTCUSDT",
        "base_asset": "BTC",
        "quote_asset": "USDT",
        "settle_asset": "USDT",
        "contract_type": "PERPETUAL",
        "step_size": 0.001,
        "min_quantity": 0.001,
        "min_notional": 5,
        "trading_status": "TRADING",
        "is_active": True,
        "is_crypto": True,
        "asset_class": "CRYPTO",
    }
    values.update(changes)
    return Contract(**values)


def test_lab_is_crypto_futures_only() -> None:
    validate_lab_contract(_contract())
    with pytest.raises(ValueError, match="crypto contracts only"):
        validate_lab_contract(_contract(is_crypto=False, asset_class="EQUITY"))
    with pytest.raises(ValueError, match="perpetual futures only"):
        validate_lab_contract(_contract(contract_type="SPOT"))
    with pytest.raises(ValueError, match="inactive"):
        validate_lab_contract(_contract(is_active=False))


def test_pre_registered_research_plan_has_clear_non_indicator_families() -> None:
    names = {item["strategy"] for item in DISCOVERY_SET}
    assert {"market_structure_shift", "vwap_reclaim", "breakout_pullback"} <= names
    assert FOCUS_TIMEFRAMES == ("1m", "3m", "5m", "15m")
    assert len(RESEARCH_SOURCES) >= 8
    assert all(item["url"].startswith("https://") for item in RESEARCH_SOURCES)
    assert "proxy" in next(
        item["hypothesis"] for item in DISCOVERY_SET if item["strategy"] == "order_flow_imbalance_proxy"
    )
    assert {"taker_flow_momentum", "sweep_reclaim_taker_flow"} <= names
    assert len(list_strategies()) >= 20


def test_higher_timeframe_regime_never_uses_an_unclosed_hour() -> None:
    hourly_index = pd.date_range(datetime(2026, 1, 1, tzinfo=UTC), periods=51, freq="1h")
    hourly = pd.DataFrame({"close": [100.0] * 49 + [200.0, 200.0]}, index=hourly_index)
    base_index = pd.DatetimeIndex([hourly_index[49], hourly_index[50]])
    lower = pd.DataFrame({"close": [150.0, 150.0]}, index=base_index)
    result = attach_higher_timeframe_bias(lower, hourly, "1m")
    assert result["htf_bias"].iloc[0] == 0
    assert result["htf_bias"].iloc[1] == 1


def test_taker_flow_and_sweep_combinations_use_causal_exchange_volume() -> None:
    count = 260
    index = pd.date_range(datetime(2026, 1, 1, tzinfo=UTC), periods=count, freq="5min")
    close = 100 + np.arange(count) * 0.1
    frame = pd.DataFrame(
        {
            "open": close - 0.02,
            "high": close + 0.08,
            "low": close - 0.08,
            "close": close,
            "volume": np.full(count, 1000.0),
            "taker_buy_base_volume": np.full(count, 900.0),
            "htf_bias": np.ones(count),
        },
        index=index,
    )
    strategy = get_strategy("taker_flow_momentum")
    prepared = strategy.prepare(frame)
    intent = strategy.generate(prepared, count - 1, "LONG")
    assert intent is not None
    assert intent.reasons["data_source"] == "Toobit OHLCV taker_buy_base_volume"
    assert intent.reasons["taker_imbalance_5"] == pytest.approx(0.8)

    prior_low = float(prepared["prior_low_20"].iloc[-1])
    frame.loc[index[-1], "open"] = prior_low + 0.1
    frame.loc[index[-1], "low"] = prior_low - 0.5
    frame.loc[index[-1], "close"] = prior_low + 0.2
    frame.loc[index[-1], "high"] = prior_low + 0.4
    frame.loc[index[-1], "volume"] = 5000.0
    frame.loc[index[-1], "taker_buy_base_volume"] = 4500.0
    sweep_strategy = get_strategy("sweep_reclaim_taker_flow")
    sweep_prepared = sweep_strategy.prepare(frame)
    sweep_intent = sweep_strategy.generate(sweep_prepared, count - 1, "LONG")
    assert sweep_intent is not None
    assert sweep_intent.reasons["rule"].startswith("20-bar prior-extreme")


@pytest.mark.asyncio
async def test_trial_persists_once_and_refuses_non_focus_timeframe(database) -> None:
    async with database.session() as session:
        exchange = Exchange(code="TOOBIT", name="Toobit", rest_url="https://api.toobit.com")
        session.add(exchange)
        await session.flush()
        contract = _contract(exchange_id=exchange.id)
        definition = StrategyDefinition(
            name="trend_following",
            version="1.0.0",
            description="test strategy",
            status="RESEARCH",
            parameters={"stop_atr": 1.8, "targets_r": [1.0, 2.0, 3.0]},
            compatible_regimes=[],
        )
        session.add_all([contract, definition])
        await session.flush()

        count = 320
        index = pd.date_range(datetime(2026, 1, 1, tzinfo=UTC), periods=count, freq="5min")
        close = 100 + np.linspace(0, 2, count) + np.sin(np.arange(count) / 5) * 0.1
        frame = pd.DataFrame(
            {
                "open": close,
                "high": close + 0.1,
                "low": close - 0.1,
                "close": close,
                "volume": np.full(count, 1000.0),
                "quote_volume": close * 1000,
            },
            index=index,
        )
        funding = [(index[250].to_pydatetime(), 0.0001)]
        config = BacktestConfig(warmup_bars=210, funding_mode="ACTUAL_REQUIRED")
        first, created = await run_trial_once(
            session,
            strategy_definition=definition,
            contract=contract,
            frame=frame,
            direction="LONG",
            timeframe="5m",
            funding_events=funding,
            config=config,
        )
        second, created_again = await run_trial_once(
            session,
            strategy_definition=definition,
            contract=contract,
            frame=frame,
            direction="LONG",
            timeframe="5m",
            funding_events=funding,
            config=config,
        )
        assert created is True
        assert created_again is False
        assert first.id == second.id
        assert first.data_fingerprint == second.data_fingerprint
        assert first.parameters["lab"]["execution"] == "PAPER_BACKTEST_ONLY"
        assert first.parameters["strategy"]["quantity_step_size"] == 0.001
        assert first.parameters["strategy"]["minimum_quantity"] == 0.001
        assert len((await session.scalars(select(BacktestRun))).all()) == 1

        with pytest.raises(ValueError, match="unsupported lab execution timeframe"):
            await run_trial_once(
                session,
                strategy_definition=definition,
                contract=contract,
                frame=frame,
                direction="LONG",
                timeframe="1h",
                funding_events=funding,
                config=config,
            )
