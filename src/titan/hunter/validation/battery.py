"""Validation battery aggregation: time splits, walk-forward, market regimes,
cost robustness, net-RR sensitivity, symbol holdouts (pure).

Works on *timed* light records produced from replay results so that a large
multi-symbol run can pool cheaply: ``TimedSignal`` wraps a ``SignalRecord``
with its decision wall-time and symbol; ``TimedEpisode`` does the same for
prediction episodes. All slicing is by wall-time — zero lookahead: a slice only
contains decisions whose decision time lies inside its bounds.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass

from titan.hunter.validation.metrics import summarize_episodes, summarize_signals
from titan.hunter.validation.replay import (
    EpisodeRecord,
    ReplayConfig,
    ReplayResult,
    SignalRecord,
)


@dataclass(frozen=True)
class TimedSignal:
    symbol: str
    decision_ms: int
    record: SignalRecord


@dataclass(frozen=True)
class TimedEpisode:
    symbol: str
    start_ms: int
    record: EpisodeRecord


@dataclass(frozen=True)
class Slice:
    name: str
    start_ms: int
    end_ms: int

    def contains(self, ts: int) -> bool:
        return self.start_ms <= ts < self.end_ms


def timed_signals(symbol: str, result: ReplayResult, open_ms: list[int]) -> list[TimedSignal]:
    return [
        TimedSignal(symbol, open_ms[s.decision_index], s) for s in result.signals
    ]


def timed_episodes(symbol: str, result: ReplayResult, open_ms: list[int]) -> list[TimedEpisode]:
    return [
        TimedEpisode(symbol, open_ms[e.start_index], e) for e in result.episodes
    ]


def summarize_timed(
    signals: list[TimedSignal],
    episodes: list[TimedEpisode],
    config: ReplayConfig,
) -> dict[str, object]:
    pooled = ReplayResult(
        signals=[t.record for t in signals],
        episodes=[t.record for t in episodes],
    )
    out = summarize_signals(pooled, config)
    out["episodes_summary"] = summarize_episodes(pooled.episodes)
    return out


def split_bounds(start_ms: int, end_ms: int) -> dict[str, Slice]:
    """Train / validation / out-of-sample time split (60/20/20, chronological)."""
    span = end_ms - start_ms
    t1 = start_ms + int(span * 0.6)
    t2 = start_ms + int(span * 0.8)
    return {
        "train": Slice("train", start_ms, t1),
        "val": Slice("val", t1, t2),
        "oos": Slice("oos", t2, end_ms),
    }


def walk_forward_slices(start_ms: int, end_ms: int, folds: int = 4) -> list[tuple[Slice, Slice]]:
    """Rolling walk-forward: fold i trains on everything before its test window
    (expanding) and tests on the next chronological block."""
    span = end_ms - start_ms
    step = span // folds
    out: list[tuple[Slice, Slice]] = []
    for i in range(folds):
        test_start = start_ms + i * step
        test_end = start_ms + (i + 1) * step if i < folds - 1 else end_ms
        out.append(
            (
                Slice(f"fold{i + 1}_train", start_ms, test_start),
                Slice(f"fold{i + 1}_test", test_start, test_end),
            )
        )
    return out


def regime_labels(
    ref_closes: list[tuple[int, float]],
    window_ms: int = 24 * 3600 * 1000,
    threshold_pct: float = 1.0,
) -> tuple[list[int], list[str]]:
    """Label every reference bar by its trailing-window return: bull/bear/range."""
    times = [t for t, _ in ref_closes]
    closes = [c for _, c in ref_closes]
    labels: list[str] = []
    for i, ts in enumerate(times):
        k = bisect_right(times, ts - window_ms) - 1
        if k < 0 or closes[k] <= 0:
            labels.append("range")
            continue
        ret = (closes[i] / closes[k] - 1.0) * 100.0
        if ret >= threshold_pct:
            labels.append("bull")
        elif ret <= -threshold_pct:
            labels.append("bear")
        else:
            labels.append("range")
    return times, labels


def regime_for(times: list[int], labels: list[str], ts: int) -> str:
    i = bisect_right(times, ts) - 1
    return labels[i] if i >= 0 else "range"


def symbol_group(name: str, salt: str = "hunter-battery") -> str:
    """Deterministic A/B holdout split by symbol name."""
    h = 0
    for ch in salt + name:
        h = (h * 131 + ord(ch)) & 0xFFFFFFFF
    return "A" if h % 2 == 0 else "B"


def filter_net_rr_min(signals: list[TimedSignal], min_net_rr: float) -> list[TimedSignal]:
    return [t for t in signals if t.record.planned_net_rr >= min_net_rr]


# ---- per-signal dump (winner/loser forensics) -----------------------------
# Only PRE-ENTRY fields are filter candidates; outcome fields (status, realized_r,
# mfe/mae, hold_bars) are diagnostics for the analysis, never live gates.

SIGNAL_DUMP_FIELDS = (
    "symbol", "decision_ms", "direction", "style", "pa_setup", "target_basis",
    "planned_net_rr", "entry", "sl", "tp", "risk_pct", "move_consumed_at_entry",
    "status", "exit_price", "entry_index", "exit_index", "hold_bars",
    "realized_r", "mfe_pct", "mae_pct",
)


def signal_row(t: TimedSignal) -> dict[str, object]:
    s = t.record
    risk_pct = abs(s.entry - s.sl) / s.entry * 100.0 if s.entry > 0 else 0.0
    return {
        "symbol": t.symbol,
        "decision_ms": t.decision_ms,
        "direction": s.direction,
        "style": s.style,
        "pa_setup": s.pa_setup,
        "target_basis": s.target_basis,
        "planned_net_rr": round(s.planned_net_rr, 3),
        "entry": s.entry,
        "sl": s.sl,
        "tp": s.tp,
        "risk_pct": round(risk_pct, 4),
        "move_consumed_at_entry": round(s.move_consumed_at_entry, 4),
        "status": s.status,
        "exit_price": s.exit_price,
        "entry_index": s.entry_index,
        "exit_index": s.exit_index,
        "hold_bars": s.exit_index - s.entry_index,
        "realized_r": round(s.realized_r, 4),
        "mfe_pct": round(s.mfe_pct, 4),
        "mae_pct": round(s.mae_pct, 4),
    }


def write_signal_dump(path: str, signals: list[TimedSignal]) -> None:
    """CSV dump of every timed signal for offline winner/loser analysis."""
    import csv

    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(SIGNAL_DUMP_FIELDS))
        writer.writeheader()
        for t in signals:
            writer.writerow(signal_row(t))


def battery_report(
    signals: list[TimedSignal],
    episodes: list[TimedEpisode],
    config: ReplayConfig,
    ref_closes: list[tuple[int, float]] | None = None,
    folds: int = 4,
) -> dict[str, object]:
    """Full battery report over pooled timed records (one timeframe)."""
    if not signals and not episodes:
        return {"empty": True}
    start_ms = min(
        [t.decision_ms for t in signals] + [t.start_ms for t in episodes]
    )
    end_ms = max(
        [t.decision_ms for t in signals] + [t.start_ms for t in episodes]
    ) + 1

    def _slice(sec: Slice) -> dict[str, object]:
        return summarize_timed(
            [t for t in signals if sec.contains(t.decision_ms)],
            [e for e in episodes if sec.contains(e.start_ms)],
            config,
        )

    report: dict[str, object] = {
        "overall": summarize_timed(signals, episodes, config),
        "splits": {name: _slice(sec) for name, sec in split_bounds(start_ms, end_ms).items()},
        "walk_forward": [
            {"train": _slice(tr), "test": _slice(te)}
            for tr, te in walk_forward_slices(start_ms, end_ms, folds)
        ],
        "double_cost": summarize_timed(
            signals,
            episodes,
            ReplayConfig(
                timeframe=config.timeframe,
                horizon_hours=config.horizon_hours,
                costs_scale=2.0 * config.costs_scale,
                pressure_min=config.pressure_min,
                min_net_rr=config.min_net_rr,
                drift_max_pct=config.drift_max_pct,
                vol_ratio_min=config.vol_ratio_min,
                min_readiness=config.min_readiness,
            ),
        ),
        "sensitivity_net_rr": {
            str(k): summarize_timed(filter_net_rr_min(signals, k), episodes, config)
            for k in (3.0, 4.0, 5.0)
        },
    }

    groups = {"A": ([], []), "B": ([], [])}
    for t in signals:
        groups[symbol_group(t.symbol)][0].append(t)
    for e in episodes:
        groups[symbol_group(e.symbol)][1].append(e)
    report["symbol_groups"] = {
        g: summarize_timed(sigs, eps, config) for g, (sigs, eps) in groups.items()
    }

    if ref_closes:
        times, labels = regime_labels(ref_closes)
        buckets: dict[str, tuple[list[TimedSignal], list[TimedEpisode]]] = {
            "bull": ([], []), "bear": ([], []), "range": ([], []),
        }
        for t in signals:
            buckets[regime_for(times, labels, t.decision_ms)][0].append(t)
        for e in episodes:
            buckets[regime_for(times, labels, e.start_ms)][1].append(e)
        report["regimes"] = {
            k: summarize_timed(sigs, eps, config) for k, (sigs, eps) in buckets.items()
        }

    report["window_ms"] = [start_ms, end_ms]
    return report
