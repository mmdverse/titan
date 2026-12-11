"""Forensics machinery: scoring, split-wise cut evaluation, BTC drift join."""

from __future__ import annotations

import pytest

from titan.hunter.validation.forensics import (
    annotate_btc,
    btc_ret24,
    evaluate_cut,
    score_rows,
    score_with_splits,
    split_bounds_ms,
)

DAY = 86_400_000


def _row(ts: int, realized: float = 1.0, status: str = "TP_HIT",
         risk: float = 2.0, **kw) -> dict:
    base = {
        "symbol": "AAA-SWAP-USDT", "decision_ms": ts, "direction": "up",
        "style": "setup", "pa_setup": "H1", "target_basis": "structure_high",
        "planned_net_rr": 4.0, "risk_pct": risk, "move_consumed_at_entry": 0.1,
        "status": status, "hold_bars": 3, "realized_r": realized,
        "hour_utc": (ts // 3_600_000) % 24, "weekday_utc": ((ts // DAY) + 3) % 7,
    }
    base.update(kw)
    return base


def test_score_rows_counts_and_pf() -> None:
    rows = [_row(0, 2.0), _row(DAY, -1.0, status="SL_HIT"), _row(2 * DAY, 0.5, status="CENSORED")]
    s = score_rows(rows, costs_pct=0.0)
    assert s["n"] == 3 and s["scored"] == 2          # censored excluded
    assert s["wins"] == 1 and s["losses"] == 1
    assert s["wr"] == 0.5
    assert s["pf"] == 2.0
    assert s["avgR"] == 0.5                           # (2 - 1) / 2 scored
    s2 = score_rows(rows, costs_pct=0.2)              # risk 2 -> 0.1 cost per trade
    assert s2["avgR"] == pytest.approx(0.4, abs=1e-6)  # (1.9 - 1.1) / 2
    assert s2["pf"] == pytest.approx(1.9 / 1.1, abs=0.01)


def test_score_rows_all_censored_is_safe() -> None:
    s = score_rows([_row(0, status="CENSORED")], costs_pct=0.0)
    assert s["scored"] == 0 and s["wr"] is None and s["pf"] is None and s["avgR"] is None


def test_split_bounds_and_split_scoring() -> None:
    rows = [_row(i * DAY, realized=1.0) for i in range(10)]
    bounds = split_bounds_ms(rows)
    span = 9 * DAY + 1                                # [min, max+1) like the battery
    assert bounds["train"] == (0, int(span * 0.6))
    assert bounds["val"] == (int(span * 0.6), int(span * 0.8))
    assert bounds["oos"] == (int(span * 0.8), span)
    s = score_with_splits(rows, bounds, costs_pct=0.0)
    assert s["train"]["n"] == 6 and s["val"]["n"] == 2 and s["oos"]["n"] == 2
    assert s["val+oos"]["n"] == 4
    assert s["overall"]["n"] == 10
    assert s["oos"]["avgR"] == 1.0


def test_evaluate_cut_reports_all_splits() -> None:
    rows = [_row(i * DAY, realized=1.0 if i % 2 == 0 else -1.0,
                 status="TP_HIT" if i % 2 == 0 else "SL_HIT") for i in range(10)]
    bounds = split_bounds_ms(rows)
    cut = evaluate_cut(rows, lambda r: r["realized_r"] > 0, bounds,
                       costs_pct=0.0, label="only-wins")
    assert cut["label"] == "only-wins"
    assert cut["dropped"] == 5
    assert cut["overall"]["avgR"] == 1.0
    assert cut["overall"]["pf"] is None                # no losses kept
    for name in ("train", "val", "oos", "val+oos"):
        assert name in cut


def test_btc_ret24_and_alignment() -> None:
    times = [0, DAY, 2 * DAY, 3 * DAY]
    closes = [100.0, 110.0, 121.0, 121.0]
    assert btc_ret24(times, closes, 3 * DAY) == pytest.approx(0.0)      # 121/121
    assert btc_ret24(times, closes, 2 * DAY) == pytest.approx(10.0)     # 121/110
    assert btc_ret24(times, closes, DAY // 2) is None                   # no 24h back
    rows = [
        _row(3 * DAY, direction="up"),      # ret24 = 0 -> aligned for up
        _row(3 * DAY, direction="down"),    # ret24 = 0 -> aligned for down too
    ]
    annotate_btc(rows, times, closes)
    assert rows[0]["btc_ret24"] == pytest.approx(0.0)
    assert rows[0]["btc_aligned"] is True and rows[1]["btc_aligned"] is True
    up_rising = [_row(2 * DAY, direction="down")]
    annotate_btc(up_rising, times, closes)  # ret24 = +10% -> down NOT aligned
    assert up_rising[0]["btc_aligned"] is False
