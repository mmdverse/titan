"""Replay/backtest harness tests (P3): zero-lookahead, next-bar fills, stop-first,
gap guards, limit-touch fills, cost settlement, metrics aggregation."""

from __future__ import annotations

import pytest

from titan.hunter.research.moves import Candle
from titan.hunter.trigger.price_action import analyze_price_action
from titan.hunter.validation.metrics import summarize_episodes, summarize_signals
from titan.hunter.validation.replay import (
    EpisodeRecord,
    ReplayConfig,
    ReplayResult,
    SignalRecord,
    replay_symbol,
)

MS = 300_000  # 5-minute bars
T0 = 1_700_000_000_000

FLAT = (99.5, 101.6, 98.4, 100.0, 100.0)  # o, h, l, c, v
SPIKE_HIGH = 150.0  # a higher structural level inside the 300-bar feature window

# Production H1 pullback pattern (same zigzag as the trigger tests; row 5 close
# nudged 101.7 -> 102.0 so no intermediate close lands on the momentum band).
H1_ROWS = [
    (100, 102, 99.5, 101.5, 2100.0),
    (101.5, 102.2, 99, 100.5, 2100.0),
    (100.5, 103, 100.2, 102.5, 2100.0),
    (102.5, 102.8, 100.8, 101.2, 2100.0),
    (101.2, 103.2, 100.7, 102.7, 2100.0),
    (102.7, 103.4, 100.2, 102.0, 2100.0),
    (101.7, 104.2, 101.4, 103.7, 2100.0),
    (103.7, 104, 102, 102.4, 2100.0),
    (102.4, 106, 102.2, 105.5, 2100.0),  # leg high (h=106)
    (105.5, 105.8, 103.5, 104, 2100.0),
    (104, 104.5, 103.6, 103.9, 2100.0),
    (103.9, 105.6, 103.7, 105.3, 2100.0),  # bull reversal bar
]

# All-bull continuation -> no PA setup, non-contradicting chart (momentum style)
MOM_ROWS = [
    (100.0, 100.5, 100.0, 104.5, 2100.0),  # anchor / burst bar
    (104.5, 105.4, 104.4, 105.3, 2100.0),
    (105.3, 105.6, 105.2, 105.5, 2100.0),
    (105.5, 105.7, 105.4, 105.6, 2100.0),
    (104.6, 104.9, 104.5, 104.7, 2100.0),  # decision bar close 104.7 (edge = 104.605)
]


def _c(i: int, row: tuple[float, float, float, float, float]) -> Candle:
    o, h, lo, c, v = row
    return Candle(T0 + i * MS, o, h, lo, c, v)


def _series(rows_after_flat: list[tuple], flat_count: int = 300, tail: list | None = None) -> list[Candle]:
    candles = []
    for i in range(flat_count):
        row = (FLAT[0], SPIKE_HIGH, FLAT[2], FLAT[3], FLAT[4]) if i == 30 else FLAT
        candles.append(_c(i, row))
    for j, row in enumerate(rows_after_flat):
        candles.append(_c(flat_count + j, row))
    for k, row in enumerate(tail or []):
        candles.append(_c(flat_count + len(rows_after_flat) + k, row))
    return candles


CFG = ReplayConfig(timeframe="5m", horizon_hours=2.0)
CFG_V1 = ReplayConfig(timeframe="5m", horizon_hours=2.0, entry_style="confirmation")
CFG_MOM = ReplayConfig(timeframe="5m", horizon_hours=2.0, allow_momentum=True)


def test_h1_fixture_still_confirms_with_nudge() -> None:
    pa = analyze_price_action([(o, h, lo, c) for (o, h, lo, c, _v) in H1_ROWS], "up")
    assert pa.setup == "H1" and pa.confirmed
    assert pa.invalidation == pytest.approx(103.5)
    assert pa.confirmation_extreme == pytest.approx(105.6)


def test_replay_catches_pullback_entry_near_confirmation_extreme() -> None:
    """Regression for the gate-3 flaw (v1 confirmation style): a confirmed H1
    whose entry sits at the confirmation extreme must be filled and win."""
    fill = (105.8, 106.5, 105.7, 106.2, 2100.0)  # entry bar, open within drift of 105.6
    runner = (106.2, 150.5, 106.0, 150.2, 2100.0)  # reaches tp (150) and more
    candles = _series(H1_ROWS + [fill, runner], tail=[FLAT] * 3)
    result = replay_symbol(candles, CFG_V1)

    assert len(result.episodes) >= 1 and result.episodes[0].direction == "up"
    assert result.unfilled == 0
    assert len(result.signals) == 1
    sig = result.signals[0]
    assert sig.status == "TP_HIT"
    assert sig.entry == pytest.approx(105.8)  # market fill at the next open
    assert sig.exit_price == pytest.approx(150.0)
    assert sig.realized_r > 5.0
    assert sig.move_consumed_at_entry < 0.1  # entry at the START of the move

    summary = summarize_signals(result, CFG_V1)
    assert summary["win_rate"] == 1.0
    assert summary["late_signals"] == 0
    assert summary["pct_immediately_favorable"] == 1.0
    eps = summarize_episodes(result.episodes)
    assert eps["episodes"] >= 1 and eps["triggered_rate"] > 0


def test_replay_retest_limit_fills_on_dip_and_wins() -> None:
    """v2 retest style: a limit rests at the signal-bar 50% level (104.65) and
    fills on the dip — better entry price than the confirmation extreme."""
    dip = (105.0, 105.2, 104.4, 104.8, 2100.0)  # low 104.4 touches 104.65
    runner = (104.8, 150.5, 104.6, 150.2, 2100.0)  # reaches tp (150)
    candles = _series(H1_ROWS + [dip, runner], tail=[FLAT] * 3)
    result = replay_symbol(candles, CFG)
    assert len(result.signals) == 1
    sig = result.signals[0]
    assert sig.status == "TP_HIT"
    assert sig.entry == pytest.approx(104.65, abs=0.01)  # limit fill at the 50% level
    assert sig.realized_r > 10.0  # tighter risk (entry closer to the stop)


def test_replay_retest_unfilled_when_price_runs_without_dip() -> None:
    """Limit entries miss runaway moves — counted unfilled, never signalled."""
    runner = (105.4, 150.5, 105.3, 150.2, 2100.0)  # never dips to 104.65
    candles = _series(H1_ROWS + [runner], tail=[FLAT] * 3)
    result = replay_symbol(candles, CFG)
    assert result.signals == []
    assert result.unfilled >= 1


def test_replay_momentum_stop_inside_zone_is_rejected() -> None:
    """Momentum style: the model stop (predicted * (1 - ZONE_BAND)) sits inside the
    executable drift zone (edge +/- 0.35%). A stop inside the zone is the MOG bug
    class (owner 2026-12-12): the signal must be gated out, never published."""
    fill = (105.0, 105.2, 104.4, 104.8, 2100.0)  # open beyond drift, low touches 104.605
    runner = (104.8, 150.5, 104.6, 150.2, 2100.0)
    candles = _series(MOM_ROWS + [fill, runner], tail=[FLAT] * 3)
    result = replay_symbol(candles, CFG_MOM)

    assert result.signals == []
    assert result.gate_zone >= 1


def test_replay_rejects_gap_beyond_invalidation() -> None:
    """A fill at/beyond the stop is a dead setup: counted unfilled, no signal."""
    fill = (104.3, 104.5, 104.2, 104.35, 2100.0)  # open 104.3 <= sl (zone low 104.396)
    candles = _series(MOM_ROWS + [fill], tail=[FLAT] * 5)
    result = replay_symbol(candles, CFG_MOM)
    # the momentum stop sits inside the executable zone, so the zone gate rejects it
    # before any fill is modelled; no signal either way
    assert result.signals == []
    assert result.gate_zone >= 1


def test_replay_stop_first_on_tie_bar() -> None:
    """A bar that touches both SL and TP resolves as SL first (mission rule)."""
    fill = (105.8, 106.5, 105.7, 106.2, 2100.0)
    tie = (105.8, 150.5, 103.0, 104.0, 2100.0)  # low <= sl (103.5) AND high >= tp (150)
    candles = _series(H1_ROWS + [fill, tie], tail=[FLAT] * 3)
    result = replay_symbol(candles, CFG)
    assert len(result.signals) == 1
    sig = result.signals[0]
    assert sig.status == "SL_HIT"
    assert sig.exit_price == pytest.approx(103.5)  # stop-first, exit at the stop


def test_replay_expires_after_twice_horizon() -> None:
    fill = (105.8, 106.5, 105.7, 106.2, 2100.0)
    drift = [(106.0, 106.2, 105.9, 106.0, 100.0)] * 60  # never reaches sl/tp
    candles = _series(H1_ROWS + [fill] + drift, tail=[FLAT] * 3)
    result = replay_symbol(candles, CFG_V1)
    assert len(result.signals) == 1
    assert result.signals[0].status == "EXPIRED"


def test_replay_quality_time_gate() -> None:
    """Live-parity quality gate: decision times in skipped UTC hours create no
    signal at all (counted in the funnel as gate_time)."""
    fill = (105.8, 106.5, 105.7, 106.2, 2100.0)
    runner = (106.2, 150.5, 106.0, 150.2, 2100.0)
    candles = _series(H1_ROWS + [fill, runner], tail=[FLAT] * 3)
    base = replay_symbol(candles, CFG_V1)
    assert len(base.signals) == 1
    hour = (candles[base.signals[0].decision_index].open_ms // 3_600_000) % 24
    gated = replay_symbol(
        candles,
        ReplayConfig(timeframe="5m", horizon_hours=2.0, entry_style="confirmation", skip_hours_utc=(hour,)),
    )
    assert gated.signals == []
    assert gated.gate_time == 1
    # the episode is NOT consumed by a gated decision — it may retry later
    assert base.episodes[0].triggered is True
    assert gated.episodes[0].triggered is False


CFG_NOEXP = ReplayConfig(timeframe="5m", horizon_hours=2.0, entry_style="confirmation", time_expiry=False)


def test_no_time_expiry_keeps_trade_open_until_tp() -> None:
    """Live policy (2026-12-11): no EXPIRED clock — a trade resolves only at TP
    or SL, even far beyond the old 2x-horizon window."""
    fill = (105.8, 106.5, 105.7, 106.2, 2100.0)
    drift = [(106.0, 106.2, 105.9, 106.0, 100.0)] * 60
    tp_bar = (106.0, 151.0, 105.9, 150.5, 2100.0)  # reaches tp (150) after ~60 bars
    candles = _series(H1_ROWS + [fill] + drift + [tp_bar])
    legacy = replay_symbol(candles, CFG_V1)
    assert legacy.signals[0].status == "EXPIRED"  # the old rule kills it first
    result = replay_symbol(candles, CFG_NOEXP)
    sig = result.signals[0]
    assert sig.status == "TP_HIT"
    assert sig.exit_price == pytest.approx(150.0)
    assert sig.realized_r > 5.0


def test_no_time_expiry_censors_open_trade_at_data_end() -> None:
    fill = (105.8, 106.5, 105.7, 106.2, 2100.0)
    drift = [(106.0, 106.2, 105.9, 106.0, 100.0)] * 80  # never reaches sl/tp
    candles = _series(H1_ROWS + [fill] + drift)
    result = replay_symbol(candles, CFG_NOEXP)
    sig = result.signals[0]
    assert sig.status == "CENSORED"  # unresolved at data end — not a loss/expiry
    summary = summarize_signals(result, CFG_NOEXP)
    assert summary["signals"] == 1
    assert summary["censored"] == 1
    assert summary["win_rate"] is None  # censored excluded from every score
    assert summary["expectancy_r_net"] is None


def test_no_time_expiry_resting_limit_fills_late() -> None:
    """No expiry also lifts the fill window: the retest limit fills on a touch
    that comes long after the old horizon-sized window."""
    drift_up = [(105.4, 105.6, 105.2, 105.4, 100.0)] * 30  # no dip to 104.65
    dip = (105.0, 105.2, 104.4, 104.8, 2100.0)  # touches 104.65 late
    runner = (104.8, 150.5, 104.6, 150.2, 2100.0)  # reaches tp (150)
    candles = _series(H1_ROWS + drift_up + [dip, runner])
    legacy = replay_symbol(candles, CFG)  # fill window = horizon
    assert legacy.signals == [] and legacy.unfilled >= 1
    result = replay_symbol(candles, ReplayConfig(timeframe="5m", horizon_hours=2.0, time_expiry=False))
    assert len(result.signals) == 1
    sig = result.signals[0]
    assert sig.entry == pytest.approx(104.65, abs=0.01)  # limit fill at the 50% level
    assert sig.status == "TP_HIT"


def test_censored_signals_are_excluded_from_scores() -> None:
    win = SignalRecord(
        direction="up",
        decision_index=1,
        entry_index=2,
        entry=100.0,
        sl=98.0,
        tp=120.0,
        target_basis="structure_high",
        planned_net_rr=4.0,
        status="TP_HIT",
        exit_price=120.0,
    )
    open_trade = SignalRecord(
        direction="up",
        decision_index=3,
        entry_index=4,
        entry=100.0,
        sl=98.0,
        tp=120.0,
        target_basis="structure_high",
        planned_net_rr=4.0,
        status="CENSORED",
        exit_price=101.0,
    )
    summary = summarize_signals(ReplayResult(signals=[win, open_trade], episodes=[]), CFG_NOEXP)
    only_win = summarize_signals(ReplayResult(signals=[win], episodes=[]), CFG_NOEXP)
    assert summary["signals"] == 2
    assert summary["wins"] == 1 and summary["censored"] == 1
    assert summary["win_rate"] == 1.0  # the open trade is simply not scored
    assert summary["expectancy_r_net"] == only_win["expectancy_r_net"]
    assert summary["avg_censored_mtm_r"] == pytest.approx(0.5)  # marked +1R/2R risk


def test_replay_management_breakeven_rescues_touched_loser() -> None:
    """Stop management: a loser that first reached +1R exits at breakeven (0R)."""
    cfg = ReplayConfig(timeframe="5m", horizon_hours=2.0, entry_style="confirmation", management="breakeven")
    fill = (105.8, 106.5, 105.7, 106.2, 2100.0)  # entry 105.8, risk 2.3
    up_then_down = (106.0, 108.5, 105.9, 106.2, 2100.0)  # +1R (108.1) touched -> armed
    collapse = (106.2, 106.3, 103.0, 103.2, 2100.0)  # falls through the breakeven stop
    candles = _series(H1_ROWS + [fill, up_then_down, collapse], tail=[FLAT] * 3)
    result = replay_symbol(candles, cfg)
    assert len(result.signals) == 1
    sig = result.signals[0]
    assert sig.status == "SL_HIT"
    assert sig.exit_price == pytest.approx(105.8)  # stopped at breakeven, not 103.5
    assert sig.realized_r == pytest.approx(0.0, abs=0.05)


def test_replay_management_partial_locks_gain() -> None:
    """Stop management: 50% exits at +2R, the runner rides to the structure TP."""
    cfg = ReplayConfig(timeframe="5m", horizon_hours=2.0, entry_style="confirmation", management="be_partial")
    fill = (105.8, 106.5, 105.7, 106.2, 2100.0)  # entry 105.8, risk 2.3
    take_partial = (106.0, 111.0, 105.9, 110.8, 2100.0)  # +2R (110.4) touched
    runner = (110.8, 150.5, 110.6, 150.2, 2100.0)  # tp (150) hit
    candles = _series(H1_ROWS + [fill, take_partial, runner], tail=[FLAT] * 3)
    result = replay_symbol(candles, cfg)
    assert len(result.signals) == 1
    sig = result.signals[0]
    assert sig.status == "TP_HIT"
    assert sig.partial_price == pytest.approx(110.4, abs=0.01)
    # 0.5 * (110.4-105.8)/2.3 + 0.5 * (150-105.8)/2.3
    assert sig.realized_r == pytest.approx(10.6, abs=0.1)


def test_replay_btc_filter_gate() -> None:
    """Market-Intelligence gate: no longs against the BTC 24h drift."""
    fill = (105.8, 106.5, 105.7, 106.2, 2100.0)
    runner = (106.2, 150.5, 106.0, 150.2, 2100.0)
    candles = _series(H1_ROWS + [fill, runner], tail=[FLAT] * 3)
    t0 = candles[0].open_ms
    hour_ms = 3600 * 1000
    down_ref = [(c.open_ms, 200.0 - (c.open_ms - t0) / hour_ms * 0.5) for c in candles]
    up_ref = [(c.open_ms, 100.0 + (c.open_ms - t0) / hour_ms * 0.5) for c in candles]
    cfg = ReplayConfig(timeframe="5m", horizon_hours=2.0, entry_style="confirmation", btc_filter=True)
    blocked = replay_symbol(candles, cfg, ref_series=down_ref)
    assert blocked.signals == []
    allowed = replay_symbol(candles, cfg, ref_series=up_ref)
    assert len(allowed.signals) == 1


def test_metrics_math_with_costs() -> None:
    cfg = ReplayConfig(timeframe="5m", horizon_hours=2.0)
    win = SignalRecord(
        direction="up",
        decision_index=1,
        entry_index=2,
        entry=100.0,
        sl=99.0,
        tp=102.0,
        target_basis="structure_high",
        planned_net_rr=4.0,
        status="TP_HIT",
        exit_price=102.0,
        exit_index=3,
        mfe_pct=2.0,
        mae_pct=0.2,
        first_favorable_bar=2,
    )
    loss = SignalRecord(
        direction="down",
        decision_index=1,
        entry_index=2,
        entry=100.0,
        sl=101.0,
        tp=94.0,
        target_basis="structure_low",
        planned_net_rr=4.0,
        status="SL_HIT",
        exit_price=101.0,
        exit_index=3,
        mfe_pct=0.1,
        mae_pct=1.0,
    )
    result = ReplayResult(
        episodes=[EpisodeRecord("up", 1, 100.0, 0.6, {})], signals=[win, loss], unfilled=1, bars=10
    )
    summary = summarize_signals(result, cfg)
    assert summary["signals"] == 2
    assert summary["win_rate"] == pytest.approx(0.5)
    # net R: win 2R - costs, loss -1R - costs (costs ≈ 0.1825% / 1% risk ≈ 0.18R)
    assert summary["expectancy_r_net"] == pytest.approx(0.3175, abs=0.02)
    assert summary["profit_factor"] == pytest.approx(1.537, abs=0.05)
    assert summary["max_drawdown_r"] == pytest.approx(1.18, abs=0.05)
    assert set(summary["by_direction"]) == {"up", "down"}
    assert summary["late_signals"] == 0


def test_battery_style_summaries_have_mission_fields() -> None:
    fill = (105.8, 106.5, 105.7, 106.2, 2100.0)
    runner = (106.2, 150.5, 106.0, 150.2, 2100.0)
    candles = _series(H1_ROWS + [fill, runner], tail=[FLAT] * 3)
    cfg = ReplayConfig(timeframe="5m", horizon_hours=2.0, costs_scale=2.0, entry_style="confirmation")
    result = replay_symbol(candles, cfg)
    summary = summarize_signals(result, cfg)
    for key in (
        "win_rate",
        "expectancy_r_net",
        "profit_factor",
        "max_drawdown_r",
        "avg_mfe_pct",
        "avg_mae_pct",
        "pct_immediately_favorable",
        "avg_captured_fraction",
        "late_signals",
        "costs_pct",
    ):
        assert key in summary
    assert summary["costs_pct"] == pytest.approx(0.365, abs=0.01)  # double-cost run
