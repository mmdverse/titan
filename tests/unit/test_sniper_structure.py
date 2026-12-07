import pandas as pd

from titan.modules.sniper.structure import always_in, evaluate_structure, find_swings


def _frame(values):
    idx = pd.date_range("2026-01-01", periods=len(values), freq="5min", tz="UTC")
    data = []
    for (o, h, lo, c) in values:
        data.append((o, h, lo, c, 100.0))
    return pd.DataFrame(data, columns=["open", "high", "low", "close", "volume"], index=idx)


def test_swings_found_and_causal():
    # simple zigzag
    prices = [1, 3, 1, 5, 1, 7, 1, 9, 1]
    values = [(p, p + 0.5, p - 0.5, p) for p in prices]
    frame = _frame(values)
    swings = find_swings(frame, k=1)
    assert swings
    for s in swings:
        assert s.confirmed_index == s.index + 1


def test_structure_flips_on_break():
    # down legs then up break: expect at least one BOS_UP or CHOCH_UP
    values = [
        (10, 10.5, 9.5, 10), (9, 9.5, 8.5, 9), (10, 10.5, 9.5, 10), (9, 9.5, 8.5, 9),
        (8, 8.5, 7.5, 8), (9, 9.5, 8.5, 9), (10, 10.5, 9.5, 10), (11, 11.5, 10.5, 11),
        (12, 12.5, 11.5, 12), (13, 13.5, 12.5, 13),
    ]
    frame = _frame(values)
    states = evaluate_structure(frame, k=1)
    events = [s.bos or s.choch for s in states if s.bos or s.choch]
    assert any(e in {"BOS_UP", "CHOCH_UP"} for e in events)


def test_always_in_labels():
    values = [(float(v), float(v) + 1, float(v) - 1, float(v)) for v in range(20)]
    frame = _frame(values)
    states = evaluate_structure(frame, k=1)
    ai = always_in(states)
    assert ai[-1] in {"AI_LONG", "NONE"}
