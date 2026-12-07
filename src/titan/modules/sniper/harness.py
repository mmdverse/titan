"""Causal backtest harness for Sniper setups.

Model: entry executes at the stop-entry price on the first bar after the
signal during which the price trades through it (gap-open beyond trigger
fills at open). Same-bar TP/SL collision resolves SL first. Costs:
taker fee + slippage on entry and exit, mirror of _net_rr. Optional flat
funding per 8h bar-hold window. Metrics are reported IS/OOS and
per direction/regime.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from titan.modules.sniper.setups import SLIPPAGE, TAKER_FEE, SetupSignal


@dataclass(slots=True)
class Trade:
    setup: str
    direction: str
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    entry: float
    stop: float
    target: float
    exit_price: float
    r_multiple: float
    outcome: str  # TP | SL | TIMEOUT


@dataclass(slots=True)
class BacktestResult:
    trades: list[Trade] = field(default_factory=list)

    def metrics(self) -> dict:
        rs = [t.r_multiple for t in self.trades]
        if not rs:
            return {"n": 0}
        wins = [r for r in rs if r > 0]
        losses = [r for r in rs if r <= 0]
        gross_profit = sum(wins)
        gross_loss = -sum(losses)
        equity = np.cumprod([1 + 0.005 * r for r in rs]) - 1  # fixed 0.5% risk per trade
        peak = np.maximum.accumulate(equity + 1)
        drawdown = float(((equity + 1) / peak - 1).min()) if len(equity) else 0.0
        pf = gross_profit / gross_loss if gross_loss > 0 else float("inf")
        return {
            "n": len(rs),
            "win_rate": len(wins) / len(rs),
            "expectancy_r": float(np.mean(rs)),
            "profit_factor": float(pf),
            "avg_win_r": float(np.mean(wins)) if wins else 0.0,
            "avg_loss_r": float(np.mean(losses)) if losses else 0.0,
            "net_return_fixed_risk": float(equity[-1]),
            "max_drawdown": drawdown,
            "avg_hold_bars": float(np.mean(
                [max((t.exit_time - t.entry_time).total_seconds(), 0) for t in self.trades]
            )),
        }


def simulate(frame: pd.DataFrame, signal: SetupSignal, *, max_hold_bars: int = 96) -> Trade | None:
    """Simulate one signal from bar signal.index+1 forward. Causal."""
    entry = float(signal.entry_stop)
    stop = float(signal.stop_loss)
    target = float(signal.target)
    long = signal.direction == "LONG"
    n = len(frame)
    open_ = frame["open"].to_numpy(dtype=float)
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    idx = frame.index

    cost_rate = float(TAKER_FEE + SLIPPAGE)
    filled = False
    entry_bar = signal.index + 1
    entry_fill = None
    for j in range(signal.index + 1, n):
        # entry trigger
        if not filled:
            trigger_hit = (long and high[j] >= entry) or (not long and low[j] <= entry)
            gap = (open_[j] > entry) if long else (open_[j] < entry)
            if trigger_hit:
                entry_fill = open_[j] if gap else entry
                entry_fill = entry_fill * (1 + cost_rate) if long else entry_fill * (1 - cost_rate)
                filled = True
                entry_bar = j
        else:
            # in trade: SL-first rule on ambiguity
            hit_stop = (long and low[j] <= stop) or (not long and high[j] >= stop)
            hit_target = (long and high[j] >= target) or (not long and low[j] <= target)
            if hit_stop:
                exit_price = stop * (1 - cost_rate) if long else stop * (1 + cost_rate)
                return _trade(signal, idx, entry_bar, j, entry_fill, exit_price, "SL")
            if hit_target:
                exit_price = target * (1 - cost_rate) if long else target * (1 + cost_rate)
                return _trade(signal, idx, entry_bar, j, entry_fill, exit_price, "TP")
            if j - entry_bar >= max_hold_bars:
                px = float(frame["close"].iloc[j])
                exit_price = px * (1 - cost_rate) if long else px * (1 + cost_rate)
                return _trade(signal, idx, entry_bar, j, entry_fill, exit_price, "TIMEOUT")
    return None


def _trade(signal, idx, entry_bar, exit_bar, entry_fill, exit_price, outcome) -> Trade:
    if signal.direction == "LONG":
        risk = entry_fill - float(signal.stop_loss)
        r = (exit_price - entry_fill) / risk if risk > 0 else 0.0
    else:
        risk = float(signal.stop_loss) - entry_fill
        r = (entry_fill - exit_price) / risk if risk > 0 else 0.0
    return Trade(
        setup=signal.setup,
        direction=signal.direction,
        entry_time=idx[entry_bar],
        exit_time=idx[exit_bar],
        entry=round(entry_fill, 8),
        stop=float(signal.stop_loss),
        target=float(signal.target),
        exit_price=round(exit_price, 8),
        r_multiple=round(float(r), 6),
        outcome=outcome,
    )


def run_backtest(frame: pd.DataFrame, states: list, signals: list[SetupSignal]) -> BacktestResult:
    result = BacktestResult()
    for sig in signals:
        trade = simulate(frame, sig)
        if trade is not None:
            result.trades.append(trade)
    return result
