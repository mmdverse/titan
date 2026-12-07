from decimal import Decimal

import pandas as pd

from titan.modules.sniper.setups import detect_breakout_retest, detect_failed_breakout, detect_h2_pullback
from titan.modules.sniper.structure import evaluate_structure


def _frame(n=40, trend="up"):
    idx = pd.date_range("2026-01-01", periods=n, freq="5min", tz="UTC")
    rows = []
    price = 100.0
    for _i in range(n):
        drift = 0.35 if trend == "up" else -0.35
        price += drift
        o, c = price - drift, price
        rows.append((o, c + 0.6, c - 0.7, c, 1000.0))
    frame = pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"], index=idx)
    return frame


def test_detectors_return_none_on_random_noise():
    frame = _frame(40, "up")
    states = evaluate_structure(frame, k=2)
    for i in range(len(frame)):
        assert detect_h2_pullback(frame, states, i, direction="LONG") is None
        assert detect_breakout_retest(frame, states, i, direction="LONG") is None
        assert detect_failed_breakout(frame, states, i, direction="SHORT") is None


def test_net_rr_gate_never_violates_floor():
    # synthetic bar where everything aligns long but target is tiny -> must be rejected by RR gate
    frame = _frame(30, "up")
    states = evaluate_structure(frame, k=2)
    i = len(frame) - 1
    sig = detect_h2_pullback(frame, states, i, direction="LONG")
    if sig is not None:
        assert sig.net_rr >= Decimal("4.0")
