import pytest

from titan.hunter.trigger.engine import TriggerInput, derive_structure, evaluate
from titan.hunter.trigger.monitor import check_signal
from titan.hunter.trigger.price_action import analyze_price_action, trend_state
from titan.hunter.trigger.risk import cost_pct, plan_trade

# --------------------------------------------------------------- bar fixtures
# Rising zigzag (two motifs) + leg high + contained pullback + bull reversal bar.
H1_BARS = [
    (100, 102, 99.5, 101.5),
    (101.5, 102.2, 99, 100.5),
    (100.5, 103, 100.2, 102.5),
    (102.5, 102.8, 100.8, 101.2),
    (101.2, 103.2, 100.7, 102.7),
    (102.7, 103.4, 100.2, 101.7),
    (101.7, 104.2, 101.4, 103.7),
    (103.7, 104, 102, 102.4),
    (102.4, 106, 102.2, 105.5),  # leg high (h=106)
    (105.5, 105.8, 103.5, 104),
    (104, 104.5, 103.6, 103.9),  # pullback
    (103.9, 105.6, 103.7, 105.3),  # bull reversal bar
]
H2_BARS = H1_BARS[:9] + [
    (105.5, 105.8, 103.8, 104.2),
    (104.2, 104.4, 103.2, 103.6),  # two-legged
    (103.6, 104.1, 103.4, 103.8),
    (103.8, 105.6, 103.3, 105.3),
]
FAILED_BREAKOUT_UP_BARS = [
    (100, 101, 99, 100.2),
    (100.2, 101.2, 99.4, 100.6),
    (100.6, 101.4, 99.8, 100.9),
    (100.9, 101.5, 99.6, 100.2),
    (100.2, 101, 99.2, 99.8),
    (99.8, 100.4, 98, 99.4),  # swing low 98
    (99.4, 100.6, 99.2, 100.1),
    (100.1, 101, 97.5, 100.5),  # failed break, closes back
]
FAILED_BREAKOUT_DOWN_BARS = [
    (100, 101, 99, 99.8),
    (99.8, 100.6, 99.2, 100.1),
    (100.1, 100.8, 99.6, 100.3),
    (100.3, 101, 99.8, 100.6),
    (100.6, 101.2, 100, 100.8),
    (100.8, 102, 100.4, 101.4),  # swing high 102
    (101.4, 101.8, 100.6, 101),
    (101.6, 102.5, 100.8, 101.2),  # failed break up
]
K = 300.0  # mirror constant for the down-side variant of H1


def _mirror(bars):
    # vertical flip: open/close flip individually (NOT swapped), highs↔lows
    return [(K - o, K - lo, K - h, K - c) for (o, h, lo, c) in bars]


# ------------------------------------------------------------- price action


def test_h1_setup_detected_with_invalidation() -> None:
    read = analyze_price_action(H1_BARS, "up")
    assert read.trend_state == "TREND_UP"
    assert read.setup == "H1"
    assert read.confirmed and read.aligned
    assert read.invalidation == pytest.approx(103.5)


def test_h2_two_leg_pullback() -> None:
    read = analyze_price_action(H2_BARS, "up")
    assert read.setup == "H2" and read.confirmed
    assert read.invalidation == pytest.approx(103.2)


def test_failed_breakout_both_directions() -> None:
    up = analyze_price_action(FAILED_BREAKOUT_UP_BARS, "up")
    assert up.setup == "FAILED_BREAKOUT" and up.confirmed
    assert up.invalidation == pytest.approx(97.5)
    down = analyze_price_action(FAILED_BREAKOUT_DOWN_BARS, "down")
    assert down.setup == "FAILED_BREAKOUT" and down.confirmed
    assert down.invalidation == pytest.approx(102.5)


def test_l1_mirror_of_h1() -> None:
    read = analyze_price_action(_mirror(H1_BARS), "down")
    assert read.trend_state == "TREND_DOWN"
    assert read.setup == "L1" and read.confirmed
    assert read.invalidation == pytest.approx(K - 103.5)


def test_deep_pullback_is_not_a_setup() -> None:
    bars = H1_BARS[:-3] + [
        (105.5, 105.8, 101.0, 101.5),
        (101.5, 102.0, 100.9, 101.2),  # below midpoint
        (101.2, 103.0, 101.0, 102.8),
    ]
    read = analyze_price_action(bars, "up")
    assert read.setup == "NONE" and not read.confirmed


def test_price_action_guards() -> None:
    with pytest.raises(ValueError):
        analyze_price_action(H1_BARS[:4], "up")
    with pytest.raises(ValueError):
        analyze_price_action(H1_BARS, "sideways")
    assert trend_state(H1_BARS[:4]) == "RANGE"


# ---------------------------------------------------------------------- risk


def test_plan_prefers_nearest_structural_target_clearing_rr() -> None:
    plan = plan_trade(
        direction="up",
        price=105.0,
        sl_candidate=103.5,
        high_window=120.0,
        low_window=80.0,
        horizon_hours=2.0,
    )
    assert plan is not None
    assert plan.target_basis == "structure_high"
    assert plan.tp == pytest.approx(120.0)
    assert plan.net_rr >= 4.0 > 0
    assert plan.gross_rr > plan.net_rr  # costs eat into RR


def test_plan_unattainable_returns_none() -> None:
    plan = plan_trade(
        direction="up",
        price=105.0,
        sl_candidate=103.5,
        high_window=106.0,
        low_window=80.0,
        horizon_hours=2.0,
    )
    assert plan is None  # structural target too close for RR 4


def test_plan_down_and_breakout_extension_basis() -> None:
    plan = plan_trade(
        direction="down",
        price=95.0,
        sl_candidate=97.0,
        high_window=110.0,
        low_window=80.0,
        horizon_hours=2.0,
    )
    assert plan is not None and plan.target_basis == "structure_low"
    assert plan.tp == pytest.approx(80.0)
    # price below the 24h low (blue sky): the only structural target is the extension
    extension = plan_trade(
        direction="down",
        price=79.0,
        sl_candidate=81.0,
        high_window=110.0,
        low_window=80.0,
        horizon_hours=2.0,
    )
    assert extension is not None and extension.target_basis == "range_extension"
    assert extension.tp == pytest.approx(80.0 - 0.5 * (110.0 - 80.0))


def test_risk_guards_and_costs() -> None:
    assert cost_pct(8.0) > cost_pct(2.0) > 0
    with pytest.raises(ValueError):
        plan_trade(direction="up", price=0, sl_candidate=1, high_window=2, low_window=0.5, horizon_hours=2)
    with pytest.raises(ValueError):
        plan_trade(direction="flat", price=1, sl_candidate=2, high_window=3, low_window=0.5, horizon_hours=2)
    assert (
        plan_trade(
            direction="up", price=105, sl_candidate=106, high_window=120, low_window=80, horizon_hours=2
        )
        is None
    )  # invalid stop side


# -------------------------------------------------------------------- engine


def _input(**overrides) -> TriggerInput:
    features = {"high_window": 120.0, "low_window": 80.0, "base_vol_per_min": 5.0}
    features.update(overrides.pop("features", {}))
    base = dict(
        episode_id=1,
        direction="up",
        timeframe="5m",
        predicted_price=104.0,
        episode_age_hours=1.0,
        horizon_hours=2.0,
        start_zone_low=103.9,
        start_zone_high=105.0,
        features=features,
        price=105.5,
        pressure_ratio=2.0,
        pa=analyze_price_action(H1_BARS, "up"),
    )
    base.update(overrides)
    return TriggerInput(**base)


def test_managed_monitor_breakeven_and_partial() -> None:
    from datetime import UTC, datetime, timedelta

    from titan.hunter.trigger.monitor import check_signal_managed

    t0 = datetime.now(tz=UTC)
    kw = dict(
        direction="up",
        entry_price=100.0,
        sl_price=98.0,
        tp_price=120.0,
        detected_at=t0,
        expire_at=t0 + timedelta(hours=2),
        management="be_partial",
    )
    status, _note, be, part, ev = check_signal_managed(price=102.0, now=t0, **kw)  # +1R
    assert status is None and be and ev == "BREAKEVEN_ARMED"
    status, _note, _be, _part, _ev = check_signal_managed(price=100.0, now=t0, be_armed=True, **kw)
    assert status == "SL_HIT"  # dip to the breakeven stop
    status, _note, be3, part3, ev3 = check_signal_managed(price=104.0, now=t0, **kw)  # +2R
    assert status is None and be3 and part3 and ev3 == "PARTIAL_2R"
    status, *_ = check_signal_managed(price=98.0, now=t0, **kw)  # stop-first tie
    assert status == "SL_HIT"


def test_managed_monitor_without_time_expiry() -> None:
    from datetime import UTC, datetime, timedelta

    from titan.hunter.trigger.monitor import check_signal_managed

    t0 = datetime.now(tz=UTC)
    # owner policy: no time expiry — a chop that resolves nothing stays open
    status, _note, *_ = check_signal_managed(
        direction="up",
        entry_price=100.0,
        sl_price=98.0,
        tp_price=120.0,
        price=100.2,
        now=t0 + timedelta(days=30),
        detected_at=t0,
        expire_at=None,
    )
    assert status is None
    # an explicit expire_at still expires (kept for research/replay parity)
    status2, note2, *_ = check_signal_managed(
        direction="up",
        entry_price=100.0,
        sl_price=98.0,
        tp_price=120.0,
        price=100.2,
        now=t0 + timedelta(hours=5),
        detected_at=t0,
        expire_at=t0 + timedelta(hours=4),
    )
    assert status2 == "EXPIRED" and "horizon_elapsed" in (note2 or "")


def test_engine_min_net_rr_quality_gate() -> None:
    """Battery-validated (2026-12-11): plans below the configured net-RR floor
    are silent — quality over quantity."""
    assert evaluate(_input(price=105.5)) is not None  # default floor passes
    assert evaluate(_input(price=105.5, min_net_rr=20.0)) is None  # unreachable RR


def test_quality_gates_module() -> None:
    from titan.hunter.trigger.gates import parse_csv_ints, passes_time_gate

    assert parse_csv_ints("4,23") == (4, 23)
    assert parse_csv_ints(" 0 , 1 ") == (0, 1)
    assert parse_csv_ints("") == () and parse_csv_ints(None) == ()  # type: ignore[arg-type]
    ms = 19674 * 86_400_000 + 4 * 3_600_000  # a Monday, 04:00 UTC
    assert passes_time_gate(ms) is True  # empty gates = off
    assert passes_time_gate(ms, skip_hours_utc=(4,)) is False
    assert passes_time_gate(ms, skip_weekdays_utc=(0,)) is False
    assert passes_time_gate(ms + 3_600_000, skip_hours_utc=(4,)) is True  # 05:00
    assert passes_time_gate(ms, skip_hours_utc=(23,), skip_weekdays_utc=(1,)) is True


def test_engine_fires_when_all_gates_pass() -> None:
    decision = evaluate(_input(price=105.5))  # above the retest level (104.65)
    assert decision is not None
    assert all(decision.gates.values())
    assert decision.plan.net_rr >= 4.0
    assert decision.evidence["sl_basis"] == "price_action"
    assert decision.evidence["style"] == "setup_retest"
    assert decision.evidence["entry_ref"] == pytest.approx(104.65, abs=0.01)


def test_engine_confirmation_style_anchors_at_extreme() -> None:
    decision = evaluate(_input(price=105.5, entry_style="confirmation"))
    assert decision is not None
    assert decision.evidence["style"] == "setup"
    assert decision.evidence["entry_ref"] == pytest.approx(105.6)


def test_engine_momentum_style_with_unconfirmed_but_aligned_chart() -> None:
    from titan.hunter.trigger.price_action import PriceActionRead

    inp = _input(
        price=105.1,
        pa=PriceActionRead("TREND_UP", "NONE", False, None, True),
        allow_momentum=True,
    )
    decision = evaluate(inp)
    assert decision is not None
    assert decision.evidence["style"] == "momentum"
    assert decision.evidence["sl_basis"] == "launch_zone"


def test_engine_momentum_disabled_by_default_battery_justified() -> None:
    from titan.hunter.trigger.price_action import PriceActionRead

    inp = _input(
        price=105.1,
        pa=PriceActionRead("TREND_UP", "NONE", False, None, True),
    )
    assert evaluate(inp) is None  # momentum loses in the P3 battery -> silent


@pytest.mark.parametrize(
    "overrides",
    [
        {"pressure_ratio": None},
        {"pressure_ratio": 1.0},
        {"price": 104.5},  # not moving as expected
        {"price": 106.0, "entry_style": "confirmation"},  # entry no longer executable (drift)
        {"features": {"high_window": 106.0, "low_window": 80.0}},  # RR unattainable
        {"price": 112.0},  # move mostly done + drift
        {"episode_age_hours": 3.0},  # stale episode
    ],
)
def test_engine_silence_on_each_failed_gate(overrides) -> None:
    assert evaluate(_input(**overrides)) is None


def test_engine_silent_when_stop_sits_inside_entry_zone() -> None:
    """MOG incident (2026-12-12): a stop inside the executable zone is never published.
    Confirmation entry at 105.6 -> zone 105.23..105.97 (+/-0.35%, includes price 105.9);
    stop 105.3 is above the zone low -> invalid. Same setup with a stop below the zone fires."""
    from dataclasses import replace

    from titan.hunter.trigger.price_action import analyze_price_action

    base = analyze_price_action(H1_BARS, "up")
    inside = replace(base, invalidation=105.3)
    outside = replace(base, invalidation=104.0)
    assert evaluate(_input(price=105.9, entry_style="confirmation", pa=inside)) is None
    decision = evaluate(_input(price=105.9, entry_style="confirmation", pa=outside))
    assert decision is not None
    assert decision.entry_zone is not None and decision.entry_zone.valid
    assert decision.plan.sl < decision.entry_zone.low
    assert decision.evidence["zone_reason"] == "ok"


def test_engine_rejects_contradicting_price_action() -> None:
    from titan.hunter.trigger.price_action import PriceActionRead

    inp = _input(pa=PriceActionRead("TREND_DOWN", "NONE", False, None, False))
    assert evaluate(inp) is None


def test_derive_structure_fallback() -> None:
    high, low = derive_structure({"dist_high_24h_pct": -20.0, "dist_low_24h_pct": 25.0}, 100.0)
    assert high == pytest.approx(125.0)
    assert low == pytest.approx(80.0)


# ------------------------------------------------------------------- monitor


def test_monitor_stop_first_on_tie() -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(tz=UTC)
    status, note = check_signal(
        direction="up",
        sl_price=100.0,
        tp_price=110.0,
        price=100.0,  # touches SL exactly
        now=now,
        detected_at=now,
        expire_at=now + timedelta(hours=1),
    )
    assert status == "SL_HIT" and "last_price" in (note or "")


def test_monitor_tp_expiry_and_guards() -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(tz=UTC)
    status, _ = check_signal(
        direction="down",
        sl_price=110.0,
        tp_price=100.0,
        price=100.0,
        now=now,
        detected_at=now,
        expire_at=now + timedelta(hours=1),
    )
    assert status == "TP_HIT"
    status, _ = check_signal(
        direction="up",
        sl_price=90.0,
        tp_price=120.0,
        price=105.0,
        now=now + timedelta(hours=2),
        detected_at=now,
        expire_at=now + timedelta(hours=1),
    )
    assert status == "EXPIRED"
    status, _ = check_signal(
        direction="up",
        sl_price=90.0,
        tp_price=120.0,
        price=105.0,
        now=now,
        detected_at=now,
        expire_at=now + timedelta(hours=1),
    )
    assert status is None
    with pytest.raises(ValueError):
        check_signal(direction="up", sl_price=0, tp_price=1, price=1, now=now, detected_at=now, expire_at=now)
    with pytest.raises(ValueError):
        check_signal(
            direction="flat", sl_price=1, tp_price=2, price=1.5, now=now, detected_at=now, expire_at=now
        )
