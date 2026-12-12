"""Executable entry zone (owner 2026-12-12): narrow, technically valid, stop outside."""

from __future__ import annotations

import pytest

from titan.hunter.trigger.risk import (
    MAX_ENTRY_DRIFT_PCT,
    MAX_ENTRY_ZONE_WIDTH_PCT,
    executable_zone,
)


def test_long_zone_is_reference_band_when_price_inside() -> None:
    z = executable_zone(direction="up", entry_ref=100.0, price=100.1, plan_sl=99.0, plan_tp=110.0)
    half = 100.0 * MAX_ENTRY_DRIFT_PCT / 100.0
    assert z.valid and z.reason == "ok"
    assert z.low == pytest.approx(100.0 - half)
    assert z.high == pytest.approx(100.0 + half)
    assert z.width_pct == pytest.approx(2 * MAX_ENTRY_DRIFT_PCT, abs=1e-3)
    assert z.width_pct < MAX_ENTRY_ZONE_WIDTH_PCT


def test_zone_widens_only_to_include_price() -> None:
    # price 100.5 is outside the +/-0.35% band around 100.0 -> zone reaches the price
    z = executable_zone(direction="up", entry_ref=100.0, price=100.5, plan_sl=99.0, plan_tp=110.0)
    assert z.high == pytest.approx(100.5)
    assert z.low == pytest.approx(100.0 - 100.0 * MAX_ENTRY_DRIFT_PCT / 100.0)


def test_zone_too_wide_is_invalid() -> None:
    # price 102 is 2% above the reference -> width exceeds 1.5%
    z = executable_zone(direction="up", entry_ref=100.0, price=102.0, plan_sl=99.0, plan_tp=110.0)
    assert not z.valid and z.reason == "zone_too_wide"


def test_long_stop_inside_zone_is_invalid() -> None:
    # MOG-type failure: stop above the zone's low edge
    z = executable_zone(direction="up", entry_ref=100.0, price=100.1, plan_sl=99.8, plan_tp=110.0)
    assert not z.valid and z.reason == "sl_not_beyond_zone"


def test_long_stop_equal_to_edge_is_invalid() -> None:
    low = 100.0 * (1 - MAX_ENTRY_DRIFT_PCT / 100.0)
    z = executable_zone(direction="up", entry_ref=100.0, price=100.1, plan_sl=low, plan_tp=110.0)
    assert not z.valid and z.reason == "sl_not_beyond_zone"


def test_short_zone_valid_and_stop_above() -> None:
    z = executable_zone(direction="down", entry_ref=100.0, price=99.9, plan_sl=101.0, plan_tp=90.0)
    assert z.valid and z.reason == "ok"


def test_short_stop_inside_zone_is_invalid() -> None:
    z = executable_zone(direction="down", entry_ref=100.0, price=99.9, plan_sl=100.2, plan_tp=90.0)
    assert not z.valid and z.reason == "sl_not_beyond_zone"


def test_target_inside_zone_is_invalid() -> None:
    z = executable_zone(direction="up", entry_ref=100.0, price=100.1, plan_sl=99.0, plan_tp=100.2)
    assert not z.valid and z.reason == "tp_inside_zone"
    z2 = executable_zone(direction="down", entry_ref=100.0, price=99.9, plan_sl=101.0, plan_tp=99.8)
    assert not z2.valid and z2.reason == "tp_inside_zone"


def test_non_positive_and_bad_direction() -> None:
    assert (
        executable_zone(direction="up", entry_ref=0, price=1, plan_sl=0.5, plan_tp=2).reason
        == "non_positive_price"
    )
    with pytest.raises(ValueError):
        executable_zone(direction="sideways", entry_ref=1, price=1, plan_sl=0.5, plan_tp=2)
