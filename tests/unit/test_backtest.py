from datetime import UTC, datetime
from typing import Any, ClassVar

import pandas as pd
import pytest

from titan.modules.research.backtest import BacktestConfig, run_backtest
from titan.modules.strategies.base import SignalIntent, Strategy, StrategyMetadata


class OneShotStrategy(Strategy):
    metadata: ClassVar[StrategyMetadata] = StrategyMetadata(
        name="test_one_shot",
        version="1",
        description="Explicit backtest test double",
        compatible_regimes=(),
        default_parameters={"signal_index": 5, "stop": 1.0, "target": 1.0},
    )

    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame:
        return frame.copy()

    def generate(
        self,
        frame: pd.DataFrame,
        index: int,
        direction: str,
        context: dict[str, Any] | None = None,
    ) -> SignalIntent | None:
        if index != self.parameters["signal_index"]:
            return None
        return SignalIntent(
            direction=direction,
            strength=1,
            reference_price=float(frame.iloc[index]["close"]),
            stop_distance=float(self.parameters["stop"]),
            target_r_multiples=(float(self.parameters["target"]),),
            invalidation="test",
            reasons={"signal_index": index},
        )


def frame_with_bars(
    bars: list[tuple[float, float, float, float]], start: datetime | None = None
) -> pd.DataFrame:
    start = start or datetime(2026, 1, 1, tzinfo=UTC)
    index = pd.date_range(start, periods=len(bars), freq="h", tz="UTC")
    return pd.DataFrame(
        bars,
        columns=["open", "high", "low", "close"],
        index=index,
    ).assign(volume=1_000_000.0, quote_volume=100_000_000.0)


def config(**overrides) -> BacktestConfig:
    values = {
        "starting_balance": 10_000,
        "risk_per_trade": 0.01,
        "max_leverage": 3,
        "max_position_fraction": 1,
        "max_bar_volume_participation": 1,
        "min_order_notional": 0,
        "taker_fee_rate": 0,
        "base_slippage_bps": 0,
        "max_slippage_bps": 0,
        "warmup_bars": 5,
        "funding_mode": "ASSUMPTION",
        "assumed_funding_rate_per_8h": 0,
        "tp_fractions": (1.0,),
        "move_stop_to_breakeven_after_tp1": False,
    }
    values.update(overrides)
    return BacktestConfig(**values)


def test_entry_is_next_bar_open_after_signal() -> None:
    bars = [(100, 101, 99, 100)] * 6 + [(105, 106, 104, 105)] + [(105, 106, 104, 105)] * 5
    frame = frame_with_bars(bars)
    report = run_backtest(
        frame,
        OneShotStrategy(),
        direction="LONG",
        timeframe="1h",
        config=config(),
    )
    assert report.trades[0].entry_time == frame.index[6].to_pydatetime()
    assert report.trades[0].entry_price == 105
    assert report.trades[0].details["entry_reason"]["signal_index"] == 5


def test_same_candle_stop_and_target_uses_stop_first() -> None:
    bars = [(100, 101, 99, 100)] * 6 + [(100, 103, 98, 101)] + [(100, 101, 99, 100)] * 3
    report = run_backtest(
        frame_with_bars(bars),
        OneShotStrategy(),
        direction="LONG",
        timeframe="1h",
        config=config(),
    )
    trade = report.trades[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.net_pnl < 0
    assert any("stop processed first" in warning for warning in report.warnings)


def test_short_trade_is_independently_profitable_when_price_falls() -> None:
    bars = (
        [(100, 101, 99, 100)] * 6
        + [(100, 100.5, 99.5, 100)]
        + [(100, 100.5, 96, 97)]
        + [(97, 98, 96, 97)] * 3
    )
    report = run_backtest(
        frame_with_bars(bars),
        OneShotStrategy(),
        direction="SHORT",
        timeframe="1h",
        config=config(),
    )
    assert report.trades[0].direction == "SHORT"
    assert report.trades[0].net_pnl > 0
    assert report.metrics["net_pnl"] > 0


def test_funding_assumption_is_explicit_and_charged_on_8h_boundary() -> None:
    start = datetime(2026, 1, 1, 5, tzinfo=UTC)
    bars = [(100, 101, 99, 100)] * 12
    report = run_backtest(
        frame_with_bars(bars, start),
        OneShotStrategy(parameters={"signal_index": 5, "stop": 5, "target": 20}),
        direction="LONG",
        timeframe="1h",
        config=config(assumed_funding_rate_per_8h=0.001),
    )
    assert report.funding_source == "ASSUMED_CONSTANT_8H"
    assert report.trades[0].funding_cost > 0
    assert report.metrics["total_funding"] > 0


def test_actual_funding_is_required_by_default() -> None:
    bars = [(100, 101, 99, 100)] * 20
    with pytest.raises(ValueError, match="actual funding history is required"):
        run_backtest(
            frame_with_bars(bars),
            OneShotStrategy(),
            direction="LONG",
            timeframe="1h",
            config=BacktestConfig(warmup_bars=5, funding_mode="ACTUAL_REQUIRED"),
            funding_events=[],
        )


def test_liquidation_distance_rejects_unsafe_leverage() -> None:
    bars = [(100, 101, 99, 100)] * 6 + [(100, 101, 99, 100)] * 5
    report = run_backtest(
        frame_with_bars(bars),
        OneShotStrategy(parameters={"stop": 50, "target": 1}),
        direction="LONG",
        timeframe="1h",
        config=config(max_leverage=2),
    )
    assert report.trades == []
    assert any("liquidation" in warning for warning in report.warnings)


def test_position_is_capped_by_bar_liquidity_and_minimum_notional() -> None:
    bars = [(100, 101, 99, 100)] * 6 + [(100, 102, 99.5, 101)] + [(100, 101, 99, 100)] * 3
    frame = frame_with_bars(bars).assign(quote_volume=1000.0)
    capped = run_backtest(
        frame,
        OneShotStrategy(),
        direction="LONG",
        timeframe="1h",
        config=config(max_bar_volume_participation=0.01),
    )
    assert len(capped.trades) == 1
    assert capped.trades[0].quantity == pytest.approx(0.1)
    assert capped.assumptions["liquidity"]["max_bar_quote_volume_participation"] == 0.01

    rejected = run_backtest(
        frame,
        OneShotStrategy(),
        direction="LONG",
        timeframe="1h",
        config=config(max_bar_volume_participation=0.01, min_order_notional=20),
    )
    assert rejected.trades == []
    assert any("minimum notional" in warning for warning in rejected.warnings)


def test_quantity_rounds_down_to_exchange_step_size() -> None:
    bars = [(100, 101, 99, 100)] * 6 + [(100, 102, 99.5, 101)] + [(100, 101, 99, 100)] * 3
    frame = frame_with_bars(bars).assign(quote_volume=1000.0)
    report = run_backtest(
        frame,
        OneShotStrategy(),
        direction="LONG",
        timeframe="1h",
        config=config(max_bar_volume_participation=0.01, quantity_step_size=0.03, minimum_quantity=0.05),
    )
    assert len(report.trades) == 1
    assert report.trades[0].quantity == pytest.approx(0.09)
    assert report.assumptions["liquidity"]["quantity_step_size"] == 0.03


def test_entry_and_exit_costs_do_not_use_volume_of_execution_bar() -> None:
    bars = [(100, 101, 99, 100)] * 6 + [(100, 102, 99.5, 101)] + [(100, 101, 99, 100)] * 3
    original = frame_with_bars(bars).assign(quote_volume=100_000.0)
    changed = original.copy()
    # This entire bar's volume is unknown when the position enters and exits in it.
    changed.iloc[6, changed.columns.get_loc("quote_volume")] = 1.0
    changed.iloc[6, changed.columns.get_loc("volume")] = 1.0
    kwargs = dict(direction="LONG", timeframe="1h", config=config(max_slippage_bps=75))
    first = run_backtest(original, OneShotStrategy(), **kwargs)
    second = run_backtest(changed, OneShotStrategy(), **kwargs)
    assert first.trades[0].quantity == second.trades[0].quantity
    assert first.trades[0].entry_price == second.trades[0].entry_price
    assert first.trades[0].exit_price == second.trades[0].exit_price
    assert first.trades[0].net_pnl == second.trades[0].net_pnl
    assert first.data_fingerprint != second.data_fingerprint
    assert first.assumptions["execution_model_version"] == "causal-guardrails-v2"


def test_missing_prior_liquidity_rejects_entry() -> None:
    bars = [(100, 101, 99, 100)] * 10
    frame = frame_with_bars(bars)
    frame.iloc[5, frame.columns.get_loc("quote_volume")] = 0
    frame.iloc[5, frame.columns.get_loc("volume")] = 0
    report = run_backtest(frame, OneShotStrategy(), direction="LONG", timeframe="1h", config=config())
    assert not report.trades
    assert any("prior liquidity unavailable" in warning for warning in report.warnings)


def test_final_equity_includes_forced_exit_cost() -> None:
    frame = frame_with_bars([(100, 100.5, 99.5, 100)] * 12)
    report = run_backtest(
        frame,
        OneShotStrategy(parameters={"stop": 5, "target": 20}),
        direction="LONG",
        timeframe="1h",
        config=config(taker_fee_rate=0.001),
    )
    assert report.trades[0].exit_reason == "END_OF_DATA"
    assert report.equity_curve[-1]["equity"] == pytest.approx(report.metrics["ending_balance"])
    assert not report.equity_curve[-1]["position_open"]
    assert report.metrics["max_drawdown_percent"] > 0


def test_rejects_missing_unordered_incomplete_and_bad_candles() -> None:
    frame = frame_with_bars([(100, 101, 99, 100)] * 12)
    kwargs = dict(direction="LONG", timeframe="1h", config=config())
    for bad in (frame.drop(frame.index[3]), frame.iloc[::-1]):
        with pytest.raises(ValueError):
            run_backtest(bad, OneShotStrategy(), **kwargs)
    incomplete = frame.assign(is_closed=True)
    incomplete.loc[incomplete.index[-1], "is_closed"] = False
    with pytest.raises(ValueError, match="unclosed"):
        run_backtest(incomplete, OneShotStrategy(), **kwargs)
    invalid = frame.copy()
    invalid.loc[invalid.index[3], "high"] = 98
    with pytest.raises(ValueError, match="inconsistent"):
        run_backtest(invalid, OneShotStrategy(), **kwargs)


def test_context_is_in_fingerprint_and_runs_are_deterministic() -> None:
    frame = frame_with_bars([(100, 101, 99, 100)] * 12)
    kwargs = dict(direction="LONG", timeframe="1h", config=config())
    first = run_backtest(frame, OneShotStrategy(), context_by_index={5: {"trend": 1}}, **kwargs)
    same = run_backtest(frame, OneShotStrategy(), context_by_index={5: {"trend": 1}}, **kwargs)
    other = run_backtest(frame, OneShotStrategy(), context_by_index={5: {"trend": -1}}, **kwargs)
    assert first.data_fingerprint == same.data_fingerprint
    assert first.as_dict(include_equity_curve=True) == same.as_dict(include_equity_curve=True)
    assert first.data_fingerprint != other.data_fingerprint


def test_generate_cannot_read_future_rows_directly() -> None:
    class PrefixOnlyStrategy(OneShotStrategy):
        def generate(self, frame, index, direction, context=None):
            assert len(frame) == index + 1
            return super().generate(frame, index, direction, context)

    frame = frame_with_bars([(100, 101, 99, 100)] * 12)
    report = run_backtest(frame, PrefixOnlyStrategy(), direction="LONG", timeframe="1h", config=config())
    assert len(report.trades) == 1
