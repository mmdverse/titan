import itertools
import math
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

import pandas as pd

from titan.modules.research.backtest import BacktestConfig, BacktestReport, run_backtest
from titan.modules.strategies.base import Strategy, get_strategy


@dataclass(frozen=True, slots=True)
class ChronologicalSplit:
    train: pd.DataFrame
    validation: pd.DataFrame
    out_of_sample: pd.DataFrame
    boundaries: dict[str, str]


@dataclass(frozen=True, slots=True)
class WalkForwardWindow:
    number: int
    train: pd.DataFrame
    validation: pd.DataFrame
    test: pd.DataFrame


@dataclass(slots=True)
class GridSelection:
    best_parameters: dict[str, Any]
    trials: list[dict[str, Any]]
    train_report: BacktestReport | None
    validation_report: BacktestReport | None
    out_of_sample_report: BacktestReport | None
    selection_metric: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "best_parameters": self.best_parameters,
            "trials": self.trials,
            "selection_metric": self.selection_metric,
            "train": self.train_report.as_dict() if self.train_report else None,
            "validation": self.validation_report.as_dict() if self.validation_report else None,
            "out_of_sample": self.out_of_sample_report.as_dict() if self.out_of_sample_report else None,
        }


def chronological_split(
    frame: pd.DataFrame,
    *,
    train_ratio: float = 0.6,
    validation_ratio: float = 0.2,
    minimum_segment_bars: int = 100,
) -> ChronologicalSplit:
    """Split by time only. No shuffling, random sampling, or future-derived normalization."""
    if not 0 < train_ratio < 1 or not 0 < validation_ratio < 1 or train_ratio + validation_ratio >= 1:
        raise ValueError("train_ratio and validation_ratio must leave a non-empty OOS segment")
    train_end = int(len(frame) * train_ratio)
    validation_end = int(len(frame) * (train_ratio + validation_ratio))
    if min(train_end, validation_end - train_end, len(frame) - validation_end) < minimum_segment_bars:
        raise ValueError("insufficient bars for chronological train/validation/OOS segments")
    train = frame.iloc[:train_end].copy()
    validation = frame.iloc[train_end:validation_end].copy()
    out_of_sample = frame.iloc[validation_end:].copy()
    return ChronologicalSplit(
        train=train,
        validation=validation,
        out_of_sample=out_of_sample,
        boundaries={
            "train_start": train.index[0].isoformat(),
            "train_end": train.index[-1].isoformat(),
            "validation_start": validation.index[0].isoformat(),
            "validation_end": validation.index[-1].isoformat(),
            "out_of_sample_start": out_of_sample.index[0].isoformat(),
            "out_of_sample_end": out_of_sample.index[-1].isoformat(),
        },
    )


def walk_forward_windows(
    frame: pd.DataFrame,
    *,
    train_bars: int,
    validation_bars: int,
    test_bars: int,
    step_bars: int | None = None,
) -> list[WalkForwardWindow]:
    if min(train_bars, validation_bars, test_bars) < 20:
        raise ValueError("walk-forward windows need at least 20 bars per segment")
    step_bars = step_bars or test_bars
    windows: list[WalkForwardWindow] = []
    start = 0
    number = 1
    while start + train_bars + validation_bars + test_bars <= len(frame):
        train_end = start + train_bars
        validation_end = train_end + validation_bars
        test_end = validation_end + test_bars
        windows.append(
            WalkForwardWindow(
                number=number,
                train=frame.iloc[start:train_end].copy(),
                validation=frame.iloc[train_end:validation_end].copy(),
                test=frame.iloc[validation_end:test_end].copy(),
            )
        )
        start += step_bars
        number += 1
    if not windows:
        raise ValueError("insufficient bars for one walk-forward window")
    return windows


def _filtered_funding(
    funding_events: list[tuple[datetime, float]], frame: pd.DataFrame
) -> list[tuple[datetime, float]]:
    return [event for event in funding_events if frame.index[0] <= event[0] <= frame.index[-1]]


def selection_score(metrics: dict[str, Any]) -> float:
    trades = int(metrics.get("trades") or 0)
    if trades < 1:
        return -1_000_000.0
    profit_factor = metrics.get("profit_factor")
    pf_component = min(float(profit_factor), 3.0) if profit_factor is not None else 0.0
    return (
        float(metrics.get("return_percent") or 0)
        - 0.5 * float(metrics.get("max_drawdown_percent") or 0)
        + pf_component
    )


def _run_segment(
    frame: pd.DataFrame,
    strategy: Strategy,
    *,
    direction: str,
    timeframe: str,
    config: BacktestConfig,
    funding_events: list[tuple[datetime, float]],
) -> BacktestReport:
    return run_backtest(
        frame,
        strategy,
        direction=direction,
        timeframe=timeframe,
        config=config,
        funding_events=_filtered_funding(funding_events, frame),
    )


def grid_search_chronological(
    frame: pd.DataFrame,
    strategy_name: str,
    *,
    direction: str,
    timeframe: str,
    parameter_grid: dict[str, list[Any]] | None = None,
    config: BacktestConfig | None = None,
    funding_events: list[tuple[datetime, float]] | None = None,
    train_ratio: float = 0.6,
    validation_ratio: float = 0.2,
    minimum_train_trades: int = 10,
    minimum_validation_trades: int = 5,
) -> GridSelection:
    """Select parameters using train/validation only, then evaluate OOS exactly once.

    The OOS report is never used to choose parameters, rank trials, or decide whether to rerun
    the search. The returned trial list records every attempted configuration.
    """
    config = config or BacktestConfig()
    funding_events = funding_events or []
    split = chronological_split(frame, train_ratio=train_ratio, validation_ratio=validation_ratio)
    parameter_grid = parameter_grid or {}
    names = list(parameter_grid)
    combinations = [
        dict(zip(names, values, strict=True))
        for values in itertools.product(*(parameter_grid[name] for name in names))
    ] or [{}]
    trials: list[dict[str, Any]] = []
    best: tuple[float, dict[str, Any], BacktestReport, BacktestReport] | None = None
    for parameters in combinations:
        strategy = get_strategy(strategy_name, parameters)
        try:
            train_report = _run_segment(
                split.train,
                strategy,
                direction=direction,
                timeframe=timeframe,
                config=config,
                funding_events=funding_events,
            )
            validation_report = _run_segment(
                split.validation,
                strategy,
                direction=direction,
                timeframe=timeframe,
                config=config,
                funding_events=funding_events,
            )
        except ValueError as exc:
            trials.append({"parameters": parameters, "status": "ERROR", "error": str(exc)})
            continue
        score = selection_score(validation_report.metrics)
        valid = (
            train_report.metrics["trades"] >= minimum_train_trades
            and validation_report.metrics["trades"] >= minimum_validation_trades
        )
        trials.append(
            {
                "parameters": parameters,
                "status": "EVALUATED",
                "eligible": valid,
                "score": score,
                "train": train_report.metrics,
                "validation": validation_report.metrics,
            }
        )
        if valid and (best is None or score > best[0]):
            best = (score, parameters, train_report, validation_report)
    if best is None:
        return GridSelection(
            best_parameters={},
            trials=trials,
            train_report=None,
            validation_report=None,
            out_of_sample_report=None,
            selection_metric="validation_return_minus_half_drawdown_plus_profit_factor",
        )
    _, best_parameters, train_report, validation_report = best
    oos_strategy = get_strategy(strategy_name, best_parameters)
    oos_report = _run_segment(
        split.out_of_sample,
        oos_strategy,
        direction=direction,
        timeframe=timeframe,
        config=config,
        funding_events=funding_events,
    )
    return GridSelection(
        best_parameters=best_parameters,
        trials=trials,
        train_report=train_report,
        validation_report=validation_report,
        out_of_sample_report=oos_report,
        selection_metric="validation_return_minus_half_drawdown_plus_profit_factor",
    )


def fixed_walk_forward(
    frame: pd.DataFrame,
    strategy: Strategy,
    *,
    direction: str,
    timeframe: str,
    config: BacktestConfig | None = None,
    funding_events: list[tuple[datetime, float]] | None = None,
    train_bars: int = 600,
    validation_bars: int = 300,
    test_bars: int = 300,
    step_bars: int | None = None,
) -> dict[str, Any]:
    """Fixed-parameter walk-forward: each test window follows its own train/validation window."""
    config = config or BacktestConfig()
    funding_events = funding_events or []
    windows = walk_forward_windows(
        frame,
        train_bars=train_bars,
        validation_bars=validation_bars,
        test_bars=test_bars,
        step_bars=step_bars,
    )
    reports: list[dict[str, Any]] = []
    for window in windows:
        train_report = _run_segment(
            window.train,
            strategy,
            direction=direction,
            timeframe=timeframe,
            config=config,
            funding_events=funding_events,
        )
        validation_report = _run_segment(
            window.validation,
            strategy,
            direction=direction,
            timeframe=timeframe,
            config=config,
            funding_events=funding_events,
        )
        test_report = _run_segment(
            window.test,
            strategy,
            direction=direction,
            timeframe=timeframe,
            config=config,
            funding_events=funding_events,
        )
        reports.append(
            {
                "window": window.number,
                "train": train_report.metrics,
                "validation": validation_report.metrics,
                "test": test_report.metrics,
                "test_fingerprint": test_report.data_fingerprint,
            }
        )
    positive = sum(1 for report in reports if (report["test"].get("net_pnl") or 0) > 0)
    return {
        "method": "FIXED_PARAMETER_WALK_FORWARD",
        "windows": reports,
        "positive_test_windows": positive,
        "total_windows": len(reports),
        "pass": positive >= max(1, int(len(reports) * 0.6)),
    }


def robustness_check(
    frame: pd.DataFrame,
    strategy_name: str,
    parameters: dict[str, Any],
    *,
    direction: str,
    timeframe: str,
    config: BacktestConfig | None = None,
    funding_events: list[tuple[datetime, float]] | None = None,
) -> dict[str, Any]:
    """Perturb parameters and double costs; this is a diagnostic, not another optimization."""
    config = config or BacktestConfig()
    funding_events = funding_events or []
    variants: list[tuple[str, dict[str, Any], BacktestConfig]] = [("base", parameters, config)]
    for key, value in parameters.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if key in {"fast", "medium", "slow", "rsi_length", "adx_length", "atr_length", "channel"}:
            continue
        for factor in (0.8, 1.2):
            changed = dict(parameters)
            changed[key] = type(value)(value * factor)
            variants.append((f"{key}_x_{factor}", changed, config))
    variants.append(
        (
            "double_costs",
            parameters,
            BacktestConfig(
                **{
                    **asdict(config),
                    "taker_fee_rate": config.taker_fee_rate * 2,
                    "base_slippage_bps": config.base_slippage_bps * 2,
                }
            ),
        )
    )
    results: list[dict[str, Any]] = []
    for name, variant_parameters, variant_config in variants:
        try:
            report = _run_segment(
                frame,
                get_strategy(strategy_name, variant_parameters),
                direction=direction,
                timeframe=timeframe,
                config=variant_config,
                funding_events=funding_events,
            )
            results.append(
                {
                    "variant": name,
                    "status": "EVALUATED",
                    "net_pnl": report.metrics["net_pnl"],
                    "profit_factor": report.metrics["profit_factor"],
                    "trades": report.metrics["trades"],
                }
            )
        except ValueError as exc:
            results.append({"variant": name, "status": "ERROR", "error": str(exc)})
    evaluated = [result for result in results if result["status"] == "EVALUATED"]
    positive = sum(1 for result in evaluated if (result["net_pnl"] or 0) > 0)
    return {
        "variants": results,
        "positive_variants": positive,
        "evaluated_variants": len(evaluated),
        "pass": bool(evaluated) and positive / len(evaluated) >= 0.6,
    }


def _valid_drawdown(metrics: dict[str, Any]) -> bool:
    value = metrics.get("max_drawdown_percent")
    return isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value <= 30


def promotion_decision(
    *,
    validation: dict[str, Any] | None,
    out_of_sample: dict[str, Any] | None,
    robustness: dict[str, Any] | None,
    paper: dict[str, Any] | None = None,
    manual_production_approval: bool = False,
) -> tuple[str, str]:
    """Return the highest justified stage and an explicit reason."""
    if not validation or validation.get("trades", 0) < 5:
        return "RESEARCH", "Insufficient validation trades"
    if (
        (validation.get("net_pnl") or 0) <= 0
        or (validation.get("profit_factor") or 0) < 1.05
        or not _valid_drawdown(validation)
    ):
        return "TESTING", "Validation profitability, profit factor, or drawdown threshold failed"
    if out_of_sample is None:
        return "CANDIDATE", "Validation passed; independent OOS evidence is not available"
    if (
        out_of_sample.get("trades", 0) < 5
        or (out_of_sample.get("net_pnl") or 0) <= 0
        or (out_of_sample.get("profit_factor") or 0) < 1.05
        or not _valid_drawdown(out_of_sample)
    ):
        return "CANDIDATE", "OOS profitability, sample size, profit factor, or drawdown threshold failed"
    if not robustness or not robustness.get("pass"):
        return "CANDIDATE", "OOS passed but parameter/cost robustness failed"
    if paper is None:
        return "PAPER_TRADING", "OOS and robustness passed; forward paper evidence is required"
    if (
        paper.get("trades", 0) < 20
        or (paper.get("net_pnl") or 0) <= 0
        or (paper.get("profit_factor") or 0) < 1.1
    ):
        return "PAPER_TRADING", "Paper sample or performance is insufficient for production"
    if not manual_production_approval:
        return "PAPER_TRADING", "Paper thresholds passed; explicit production approval is required"
    return "PRODUCTION", "OOS, robustness, paper, and manual approval requirements passed"


__all__ = [
    "ChronologicalSplit",
    "GridSelection",
    "WalkForwardWindow",
    "chronological_split",
    "fixed_walk_forward",
    "grid_search_chronological",
    "promotion_decision",
    "robustness_check",
    "selection_score",
    "walk_forward_windows",
]
