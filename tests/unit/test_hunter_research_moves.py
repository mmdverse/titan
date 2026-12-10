import random

import pytest

from titan.hunter.research.moves import (
    Candle,
    detect_big_moves,
    pre_move_features,
    sample_control_indices,
    summarize_features,
)


def _flat_series(n: int, price: float = 100.0, vol: float = 10.0, start_ms: int = 1_700_000_000_000,
                 step_ms: int = 300_000) -> list[Candle]:
    return [
        Candle(start_ms + i * step_ms, price, price * 1.001, price * 0.999, price, vol)
        for i in range(n)
    ]


def _set_bar(candles: list[Candle], i: int, o: float, h: float, lo: float, c: float,
             v: float | None = None) -> None:
    bar = candles[i]
    candles[i] = Candle(bar.open_ms, o, h, lo, c, bar.volume if v is None else v)


def test_detects_clean_up_move_and_features() -> None:
    candles = _flat_series(350)
    # 12% expansion starting at bar 310 (context = 288 + 12 = 300)
    _set_bar(candles, 310, 100.0, 112.0, 100.0, 112.0)
    events = detect_big_moves(candles, threshold_pct=10.0, lookahead=12)
    assert len(events) == 1
    ev = events[0]
    assert ev.direction == "up"
    assert ev.start_index == 310
    assert ev.magnitude_pct == pytest.approx(12.0, rel=1e-6)
    assert ev.first_bar_share_pct == pytest.approx(100.0, rel=1e-6)
    assert ev.features["vol_ratio"] == pytest.approx(1.0, rel=1e-6)


def test_detects_down_move() -> None:
    candles = _flat_series(350)
    _set_bar(candles, 310, 100.0, 100.0, 88.0, 88.0)
    events = detect_big_moves(candles, threshold_pct=10.0, lookahead=12)
    assert len(events) == 1
    assert events[0].direction == "down"
    assert events[0].magnitude_pct == pytest.approx(12.0, rel=1e-6)


def test_precursor_volume_spike_is_visible() -> None:
    candles = _flat_series(350)
    for i in range(298, 310):  # pre window of event at 310
        _set_bar(candles, i, 100.0, 100.2, 99.8, 100.0, v=50.0)
    _set_bar(candles, 310, 100.0, 112.0, 100.0, 112.0)
    events = detect_big_moves(candles, threshold_pct=10.0, lookahead=12)
    feats = events[0].features
    assert feats["vol_ratio"] == pytest.approx(5.0, rel=1e-6)
    assert feats["vol_spike_bars"] == 12.0


def test_no_lookahead_features_ignores_the_move_bar() -> None:
    candles = _flat_series(350)
    _set_bar(candles, 310, 100.0, 112.0, 100.0, 112.0, v=999.0)  # move bar volume must not leak
    events = detect_big_moves(candles, threshold_pct=10.0, lookahead=12)
    assert events[0].features["vol_ratio"] == pytest.approx(1.0, rel=1e-6)


def test_overlapping_candidates_yield_one_event_with_pure_precursor() -> None:
    candles = _flat_series(350)
    _set_bar(candles, 310, 100.0, 112.0, 100.0, 112.0)
    _set_bar(candles, 316, 112.0, 125.0, 112.0, 125.0)  # inside first event's horizon
    events = detect_big_moves(candles, threshold_pct=10.0, lookahead=12)
    assert len(events) == 1
    assert events[0].start_index == 310


def test_control_indices_respect_bans_and_context() -> None:
    candles = _flat_series(500)
    _set_bar(candles, 310, 100.0, 112.0, 100.0, 112.0)
    events = detect_big_moves(candles, threshold_pct=10.0, lookahead=12)
    rng = random.Random(7)
    picks = sample_control_indices(
        candles, events, count_per_event=3, lookahead=12, rng=rng
    )
    assert len(picks) == 3
    for idx in picks:
        assert 300 <= idx <= 500 - 12 - 1
        assert not (310 - 12 <= idx <= 310 + 12)


def test_summarize_lift_and_insufficient_history() -> None:
    summary = summarize_features(
        [{"vol_ratio": 3.0}, {"vol_ratio": 5.0}],
        [{"vol_ratio": 1.0}, {"vol_ratio": 1.0}],
    )
    assert summary["vol_ratio"]["lift"] == pytest.approx(4.0, rel=1e-6)
    with pytest.raises(ValueError):
        pre_move_features(_flat_series(10), 5)
    with pytest.raises(ValueError):
        detect_big_moves(_flat_series(20), threshold_pct=0)
