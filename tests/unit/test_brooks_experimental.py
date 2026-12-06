"""Causality and isolation tests for unvalidated research-only hypotheses."""

import pandas as pd
import pytest

from titan.modules.research.experimental.brooks import classify_context, detect_breakout, detect_second_entry
from titan.modules.strategies import list_strategies


def frame(values):
    return pd.DataFrame(
        values,
        columns=["open", "high", "low", "close"],
        index=pd.date_range("2026-01-01", periods=len(values), freq="min", tz="UTC"),
    )


def test_context_and_breakout_are_causal_and_independent():
    bars = frame([(10, 11, 9, 10), (10, 12, 10, 11), (11, 13, 11, 12), (12, 14, 12, 13)])
    assert classify_context(bars, lookback=4).state == "BULL"
    event = detect_breakout(bars, lookback=3)
    assert event is None  # close equals prior high, strict breakout required
    bars["close"] = bars["close"].astype(float)
    bars.iloc[-1, bars.columns.get_loc("close")] = 13.5
    event = detect_breakout(bars, lookback=3)
    assert event and event.direction == "LONG" and event.level == 13
    assert detect_breakout(bars.iloc[:-1], lookback=3) is None
    assert classify_context(bars.iloc[:2], lookback=4).state == "UNKNOWN"


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_second_entry_only_after_second_trigger_and_no_future_knowledge(direction):
    bars = frame([(10, 11, 9, 10), (9.5, 10.5, 8, 9), (9, 11, 8.5, 10), (9, 10, 7.5, 8), (8, 11, 8, 10)])
    if direction == "SHORT":
        bars = bars.rename(columns={"high": "low", "low": "high"})
        bars = 20 - bars
    assert detect_second_entry(bars.iloc[:-1], direction, lookback=4) is None
    event = detect_second_entry(bars, direction, lookback=5)
    assert event and event.family == ("H2" if direction == "LONG" else "L2")
    assert event.setup_at == bars.index[-2] and event.confirmed_at == bars.index[-1]


def test_experimental_setups_not_registered():
    names = {item.name for item in list_strategies()}
    assert not {"H2", "L2", "brooks_breakout"} & names
