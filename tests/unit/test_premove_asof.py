from datetime import UTC, datetime, timedelta

import pytest

from titan.modules.premove.asof import Observation, latest_asof

T = datetime(2026, 12, 9, 12, tzinfo=UTC)


def obs(event_offset=-1, received_offset=0, *, venue="Toobit", instrument="BTC-SWAP-USDT", value=100):
    return Observation(
        venue, instrument, T + timedelta(seconds=event_offset), T + timedelta(seconds=received_offset), value
    )


def choose(rows, **kwargs):
    options = dict(venue="Toobit", instrument="BTC-SWAP-USDT", decision_time=T, max_age=timedelta(seconds=10))
    options.update(kwargs)
    return latest_asof(rows, **options)


def test_not_received_at_decision():
    assert choose([obs(-2, 1)]) is None


def test_stale_event_recent_receipt_rejected():
    assert choose([obs(-11, 0)]) is None


def test_wrong_venue_or_instrument_never_substituted():
    assert choose([obs(venue="Bybit"), obs(instrument="ETH-SWAP-USDT")]) is None


def test_latest_event_preferred_even_with_out_of_order_receipt():
    newer, older = obs(-2, -1), obs(-5, 0)
    assert choose([older, newer]) == newer


def test_clock_skew_and_bad_value_rejected():
    assert choose([obs(-1, -2), obs(value=float("nan")), obs(value=0)]) is None


def test_exact_freshness_boundary():
    row = obs(-10, 0)
    assert choose([row]) == row


def test_naive_times_and_invalid_args():
    row = Observation("Toobit", "BTC-SWAP-USDT", T.replace(tzinfo=None), T, 100)
    assert choose([row]) is None
    with pytest.raises(ValueError):
        choose([], decision_time=T.replace(tzinfo=None))
    with pytest.raises(ValueError):
        choose([], max_age=timedelta(seconds=-1))
