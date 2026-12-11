"""Validation battery aggregation tests: timed slicing, splits, walk-forward,
regimes, sensitivity, holdout groups."""

from __future__ import annotations

from titan.hunter.validation.battery import (
    TimedEpisode,
    TimedSignal,
    battery_report,
    filter_net_rr_min,
    regime_for,
    regime_labels,
    split_bounds,
    symbol_group,
    walk_forward_slices,
)
from titan.hunter.validation.replay import EpisodeRecord, ReplayConfig, SignalRecord

CFG = ReplayConfig(timeframe="1h", horizon_hours=8.0)
DAY = 24 * 3600 * 1000


def _sig(symbol: str, day: int, net_rr: float = 4.5, status: str = "TP_HIT",
         direction: str = "up") -> TimedSignal:
    rec = SignalRecord(
        direction=direction, decision_index=0, entry_index=1, entry=100.0, sl=98.0,
        tp=120.0, target_basis="structure_high", planned_net_rr=net_rr,
        status=status, exit_price=110.0 if status == "TP_HIT" else 98.0, exit_index=2,
        mfe_pct=10.0, mae_pct=1.0, move_consumed_at_entry=0.05,
    )
    return TimedSignal(symbol, day * DAY, rec)


def _ep(symbol: str, day: int, outcome: str = "MOVED") -> TimedEpisode:
    return TimedEpisode(symbol, day * DAY, EpisodeRecord(direction="up", start_index=0,
                                                         predicted_price=100.0,
                                                         readiness=0.6, signs={},
                                                         outcome=outcome))


def test_symbol_group_is_deterministic_and_balanced() -> None:
    assert symbol_group("BTCUSDT") == symbol_group("BTCUSDT")
    groups = [symbol_group(f"SYM{i}USDT") for i in range(200)]
    assert set(groups) == {"A", "B"}
    assert 70 < groups.count("A") < 130  # roughly balanced


def test_split_and_walk_forward_bounds_are_chronological() -> None:
    splits = split_bounds(0, 1000)
    assert splits["train"].end_ms == splits["val"].start_ms
    assert splits["val"].end_ms == splits["oos"].start_ms
    folds = walk_forward_slices(0, 1000, folds=4)
    assert len(folds) == 4
    for train, test in folds:
        assert train.end_ms == test.start_ms
        assert test.start_ms < test.end_ms


def test_regime_labels_use_trailing_window() -> None:
    # flat 100, then a rally to 110 (+10% over the day window) -> bull at the end
    closes = [(i * 3600 * 1000, 100.0 + i * 0.5) for i in range(48)]
    times, labels = regime_labels(closes, window_ms=DAY, threshold_pct=1.0)
    assert labels[0] == "range"  # no trailing history yet
    assert labels[-1] == "bull"
    assert regime_for(times, labels, closes[-1][0]) == "bull"


def test_battery_report_shapes_and_filters() -> None:
    signals = [_sig("AAA", 1), _sig("BBB", 5, net_rr=3.5, status="SL_HIT"),
               _sig("CCC", 9, direction="down")]
    episodes = [_ep("AAA", 1), _ep("BBB", 5, outcome="NOT_MOVED")]
    report = battery_report(signals, episodes, CFG, ref_closes=[(i * DAY, 100.0 + i) for i in range(12)])
    assert report["overall"]["signals"] == 3
    assert set(report["splits"]) == {"train", "val", "oos"}
    assert len(report["walk_forward"]) == 4
    assert "double_cost" in report
    assert set(report["sensitivity_net_rr"]) == {"3.0", "4.0", "5.0"}
    assert report["sensitivity_net_rr"]["5.0"]["signals"] == 0  # nothing clears 5.0
    assert report["sensitivity_net_rr"]["4.0"]["signals"] == 2  # the two 4.5s
    assert report["sensitivity_net_rr"]["3.0"]["signals"] == 3
    assert set(report["symbol_groups"]) == {"A", "B"}
    assert set(report["regimes"]) == {"bull", "bear", "range"}
    assert report["overall"]["funnel"]["episodes"] == 2


def test_filter_net_rr_min() -> None:
    sigs = [_sig("AAA", 1, net_rr=4.5), _sig("BBB", 2, net_rr=3.0)]
    kept = filter_net_rr_min(sigs, 4.0)
    assert [t.symbol for t in kept] == ["AAA"]


def test_empty_report() -> None:
    assert battery_report([], [], CFG) == {"empty": True}


def test_signal_dump_roundtrip(tmp_path) -> None:
    import csv as _csv

    from titan.hunter.validation.battery import (
        SIGNAL_DUMP_FIELDS,
        signal_row,
        write_signal_dump,
    )

    sigs = [_sig("AAA", 1), _sig("BBB", 2, status="SL_HIT")]
    path = str(tmp_path / "signals.csv")
    write_signal_dump(path, sigs)
    with open(path, newline="") as fh:
        rows = list(_csv.DictReader(fh))
    assert len(rows) == 2
    assert tuple(rows[0].keys()) == SIGNAL_DUMP_FIELDS
    assert rows[0]["symbol"] == "AAA"
    r = signal_row(sigs[1])
    assert r["status"] == "SL_HIT"
    assert r["realized_r"] == -1.0          # (98-100)/2 risk
    assert r["risk_pct"] == 2.0
    assert r["hold_bars"] == 1              # exit 2 - entry 1
