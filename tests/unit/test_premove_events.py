from datetime import UTC, datetime, timedelta

import pytest

from titan.modules.premove.events import Candle, label_future

T = datetime(2026, 1, 1, tzinfo=UTC)
D = timedelta(minutes=5)


def run(bars, **kw):
    opts = dict(decision_time=T, bar_duration=D, horizon=2 * D, reference_price=100.0, threshold=0.05)
    opts.update(kw)
    return label_future(bars, **opts)


def test_up_then_down_and_excursions():
    x = run([Candle(T, 100, 106, 99, 104), Candle(T + D, 104, 104, 90, 92)])
    assert x.up_hit and x.down_hit and x.first_touch == "UP"
    assert x.first_touch_bar_end == T + D
    assert x.close_return == pytest.approx(-0.08)
    assert x.long_mfe == pytest.approx(0.06) and x.long_mae == pytest.approx(0.1)
    assert x.short_mfe == pytest.approx(0.1) and x.short_mae == pytest.approx(0.06)


def test_same_bar_crossing_is_ambiguous():
    x = run([Candle(T, 100, 106, 94, 100), Candle(T + D, 100, 101, 99, 100)])
    assert x.first_touch == "AMBIGUOUS"


def test_both_absent():
    x = run([Candle(T, 100, 101, 99, 100), Candle(T + D, 100, 101, 99, 100)])
    assert x.first_touch == "NONE" and x.first_touch_bar_end is None


def test_reject_gap_and_incomplete():
    with pytest.raises(ValueError):
        run([Candle(T, 100, 101, 99, 100)])
    with pytest.raises(ValueError):
        run([Candle(T, 100, 101, 99, 100), Candle(T + 2 * D, 100, 101, 99, 100)])


def test_reject_unclosed_and_invalid():
    with pytest.raises(ValueError):
        run([Candle(T, 100, 101, 99, 100, False), Candle(T + D, 100, 101, 99, 100)])
    with pytest.raises(ValueError):
        run([Candle(T, 100, 99, 98, 100), Candle(T + D, 100, 101, 99, 100)])


def test_reject_lookahead_and_naive():
    with pytest.raises(ValueError):
        run([Candle(T - D, 100, 101, 99, 100), Candle(T, 100, 101, 99, 100)])
    with pytest.raises(ValueError):
        run([], decision_time=T.replace(tzinfo=None))


def test_50_percent_and_bad_threshold():
    x = run([Candle(T, 100, 151, 50, 100), Candle(T + D, 100, 101, 99, 100)], threshold=0.5)
    assert x.first_touch == "AMBIGUOUS"
    with pytest.raises(ValueError):
        run([], threshold=1)
