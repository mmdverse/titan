from datetime import UTC, datetime

import pandas as pd

from titan.modules.research.validation import (
    chronological_split,
    promotion_decision,
    selection_score,
    walk_forward_windows,
)


def test_chronological_split_preserves_order_without_overlap() -> None:
    index = pd.date_range(datetime(2026, 1, 1, tzinfo=UTC), periods=1000, freq="h")
    frame = pd.DataFrame({"close": range(1000)}, index=index)
    split = chronological_split(frame)
    assert split.train.index[-1] < split.validation.index[0]
    assert split.validation.index[-1] < split.out_of_sample.index[0]
    assert len(split.train) + len(split.validation) + len(split.out_of_sample) == len(frame)
    assert split.train["close"].is_monotonic_increasing


def test_walk_forward_windows_are_forward_only() -> None:
    index = pd.date_range(datetime(2026, 1, 1, tzinfo=UTC), periods=2000, freq="h")
    frame = pd.DataFrame({"close": range(2000)}, index=index)
    windows = walk_forward_windows(frame, train_bars=600, validation_bars=200, test_bars=200)
    assert len(windows) >= 2
    for window in windows:
        assert window.train.index[-1] < window.validation.index[0]
        assert window.validation.index[-1] < window.test.index[0]
    assert windows[0].test.index[-1] < windows[1].test.index[-1]


def test_selection_score_penalizes_drawdown() -> None:
    low_risk = {"trades": 20, "return_percent": 10, "max_drawdown_percent": 5, "profit_factor": 1.5}
    high_risk = {"trades": 20, "return_percent": 10, "max_drawdown_percent": 25, "profit_factor": 1.5}
    assert selection_score(low_risk) > selection_score(high_risk)


def test_promotion_requires_oos_robustness_paper_and_manual_approval() -> None:
    validation = {"trades": 20, "net_pnl": 100, "profit_factor": 1.5, "max_drawdown_percent": 5}
    oos = {"trades": 20, "net_pnl": 80, "profit_factor": 1.4, "max_drawdown_percent": 6}
    robustness = {"pass": True}
    stage, _ = promotion_decision(validation=validation, out_of_sample=None, robustness=None)
    assert stage == "CANDIDATE"
    stage, _ = promotion_decision(validation=validation, out_of_sample=oos, robustness=robustness)
    assert stage == "PAPER_TRADING"
    stage, _ = promotion_decision(
        validation=validation,
        out_of_sample=oos,
        robustness=robustness,
        paper={"trades": 25, "net_pnl": 50, "profit_factor": 1.2},
        manual_production_approval=False,
    )
    assert stage == "PAPER_TRADING"
    stage, _ = promotion_decision(
        validation=validation,
        out_of_sample=oos,
        robustness=robustness,
        paper={"trades": 25, "net_pnl": 50, "profit_factor": 1.2},
        manual_production_approval=True,
    )
    assert stage == "PRODUCTION"


def test_promotion_accepts_zero_drawdown_but_rejects_missing_and_nonfinite() -> None:
    valid = {"trades": 20, "net_pnl": 100, "profit_factor": 1.5, "max_drawdown_percent": 0.0}
    assert promotion_decision(validation=valid, out_of_sample=None, robustness=None)[0] == "CANDIDATE"
    assert (
        promotion_decision(validation=valid, out_of_sample=valid, robustness={"pass": True})[0]
        == "PAPER_TRADING"
    )
    for bad in (None, float("nan"), float("inf"), -1):
        metrics = {**valid, "max_drawdown_percent": bad}
        assert promotion_decision(validation=metrics, out_of_sample=None, robustness=None)[0] == "TESTING"
        assert (
            promotion_decision(validation=valid, out_of_sample=metrics, robustness={"pass": True})[0]
            == "CANDIDATE"
        )
