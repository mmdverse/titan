from __future__ import annotations

import numpy as np
import pandas as pd

from titan.exchange.toobit.client import INTERVAL_MS
from titan.modules.intelligence import features
from titan.modules.intelligence.indicators import true_range
from titan.modules.short_term import engine


def _frame(seed: int = 7, n: int = 260) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.01, size=n))
    open_ = np.empty(n)
    open_[0] = 100.0
    open_[1:] = close[:-1]
    spread = np.abs(rng.normal(0, 0.008, size=n)) * close
    spread[::11] = 0.0  # flat zero-range bars
    high = np.maximum(open_, close) + spread
    low = np.minimum(open_, close) - spread
    idx = pd.date_range("2026-01-01", periods=n, freq="5min", tz="UTC", name="open_time")
    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": rng.lognormal(10, 1.0, size=n),
        },
        index=idx,
    )


def test_true_range_matches_pandas_concat_skipna_bit_exactly() -> None:
    frame = _frame()
    frame.iloc[3, frame.columns.get_loc("high")] = np.nan
    previous_close = frame["close"].shift(1)
    expected = (
        pd.concat(
            [
                frame["high"] - frame["low"],
                (frame["high"] - previous_close).abs(),
                (frame["low"] - previous_close).abs(),
            ],
            axis=1,
        )
        .max(axis=1)
        .rename("true_range")
    )
    pd.testing.assert_series_equal(true_range(frame), expected, check_exact=True)


def test_detect_short_term_setups_prepares_indicators_once_per_frame(monkeypatch) -> None:
    frame = _frame(seed=11)
    calls = 0
    original = engine._prepare_setup_frame

    def spy(f: pd.DataFrame):
        nonlocal calls
        calls += 1
        return original(f)

    monkeypatch.setattr(engine, "_prepare_setup_frame", spy)
    batched = engine.detect_short_term_setups(frame, "5m", higher_timeframe_bias=0.3)
    assert calls == 1
    # Direct per-call path (DataFrame input) must produce identical candidates.
    direct: list = []
    for direction in ("LONG", "SHORT"):
        opts = [
            engine._score_setup(frame, setup=s, direction=direction, timeframe="5m", higher_bias=0.3)
            for s in ("TREND_PULLBACK", "BREAKOUT", "MOMENTUM")
        ]
        valid = [c for c in opts if c is not None]
        if valid:
            direct.append(max(valid, key=lambda c: c.score))
    assert batched == direct


def test_multi_timeframe_context_cache_computes_each_frame_once(monkeypatch) -> None:
    tfs = ("1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d")
    frames = {tf: _frame(seed=i + 1) for i, tf in enumerate(tfs)}
    calls: list[int] = []
    original = features.timeframe_bias

    def spy(f: pd.DataFrame):
        calls.append(id(f))
        return original(f)

    subsets = [{k: v for k, v in frames.items() if INTERVAL_MS[k] > INTERVAL_MS[tf]} for tf in tfs[:-1]]
    expected_all = features.multi_timeframe_context(frames)
    expected_subsets = [features.multi_timeframe_context(sub) for sub in subsets]

    monkeypatch.setattr(features, "timeframe_bias", spy)
    cache: dict[int, dict] = {}
    cached_all = features.multi_timeframe_context(frames, bias_cache=cache)
    cached_subsets = [features.multi_timeframe_context(sub, bias_cache=cache) for sub in subsets]
    assert len(calls) == len(tfs)  # 8 instead of 36 evaluations per contract
    assert cached_all == expected_all
    assert cached_subsets == expected_subsets
