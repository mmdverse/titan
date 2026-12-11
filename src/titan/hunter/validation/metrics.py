"""Performance aggregation for replay results (pure).

Mission metrics: win rate, expectancy, profit factor, net PnL (fixed-risk equity),
max drawdown, MAE/MFE averages, captured fraction of the main move, immediately-
favorable share, late-signal count, per-direction splits. Costs are included in
the net figures via ``net_cost_pct``.
"""

from __future__ import annotations

from statistics import fmean

from titan.hunter.validation.replay import EpisodeRecord, ReplayConfig, ReplayResult, net_cost_pct


def summarize_signals(result: ReplayResult, config: ReplayConfig) -> dict[str, object]:
    signals = result.signals
    costs_pct = net_cost_pct(config)
    summary: dict[str, object] = {
        "signals": len(signals),
        "unfilled": result.unfilled,
        "bars": result.bars,
        "costs_pct": round(costs_pct, 4),
        "funnel": {
            "episodes": len(result.episodes),
            "passed_moving": result.gate_moving,
            "passed_pressure": result.gate_pressure,
            "passed_pa": result.gate_pa,
            "passed_evidence": result.gate_evidence,
            "passed_drift": result.gate_drift,
            "passed_plan": result.gate_plan,
            "passed_consumed": result.gate_consumed,
            "filled": len(signals) + result.unfilled,
        },
    }
    if not signals:
        return summary

    # win/loss by REALIZED R (management can stop at breakeven -> scratch).
    # CENSORED = still open at data end (no-time-expiry mode): unresolved, so it
    # is excluded from every score and reported on its own.
    censored = [s for s in signals if s.status == "CENSORED"]
    scored = [s for s in signals if s.status != "CENSORED"]
    wins = [s for s in scored if s.realized_r > 0.1]
    losses = [s for s in scored if s.realized_r < -0.1]
    scratches = [s for s in scored if -0.1 <= s.realized_r <= 0.1]
    expired = [s for s in scored if s.status == "EXPIRED"]
    resolved = wins + losses + scratches

    def _net_r(s) -> float:
        risk_pct = abs(s.entry - s.sl) / s.entry * 100.0 if s.entry > 0 else 1.0
        return s.realized_r - (costs_pct / risk_pct if risk_pct > 0 else 0.0)

    net_rs = [_net_r(s) for s in scored]
    gross_win = sum(_net_r(s) for s in wins)
    gross_loss = abs(sum(_net_r(s) for s in losses))

    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in net_rs:
        equity += r * 1.0  # fixed 1%-risk per signal, in R units
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)

    immediate = [
        s for s in scored
        if s.first_favorable_bar is not None and s.first_favorable_bar <= s.entry_index + 1
    ]

    summary.update({
        "wins": len(wins),
        "losses": len(losses),
        "scratches": len(scratches),
        "expired": len(expired),
        "censored": len(censored),
        "avg_censored_mtm_r": (
            round(fmean(s.realized_r for s in censored), 3) if censored else None
        ),
        "win_rate": round(len(wins) / len(resolved), 4) if resolved else None,
        "expectancy_r_net": round(fmean(net_rs), 4) if net_rs else None,
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "by_setup": {
            f"{style}:{setup}": {
                "signals": len(sub),
                "win_rate": (
                    round(sum(1 for s in sub if s.realized_r > 0.1) / max(1, len(sub)), 4)
                ),
                "expectancy_r_net": round(fmean(_net_r(s) for s in sub), 3) if sub else None,
            }
            for style, setup in sorted({(s.style, s.pa_setup) for s in scored})
            for sub in [[s for s in scored if s.style == style and s.pa_setup == setup]]
        },
        "avg_planned_net_rr": round(fmean(s.planned_net_rr for s in scored), 3) if scored else None,
        "avg_realized_r_gross": round(fmean(s.realized_r for s in scored), 3) if scored else None,
        "max_drawdown_r": round(max_dd, 3),
        "avg_mfe_pct": round(fmean(s.mfe_pct for s in scored), 3) if scored else None,
        "avg_mae_pct": round(fmean(s.mae_pct for s in scored), 3) if scored else None,
        "pct_immediately_favorable": round(len(immediate) / len(scored), 4) if scored else None,
        "avg_captured_fraction": round(
            fmean(s.captured_fraction for s in wins), 3
        ) if wins else None,
        "late_signals": sum(1 for s in scored if s.move_consumed_at_entry > 0.5),
        "by_direction": {
            d: {
                "signals": len(sub),
                "win_rate": (
                    round(sum(1 for s in sub if s.realized_r > 0.1) / max(1, len(sub)), 4)
                ),
            }
            for d in ("up", "down")
            for sub in [[s for s in scored if s.direction == d]]
            if sub
        },
    })
    return summary


def summarize_episodes(episodes: list[EpisodeRecord]) -> dict[str, object]:
    if not episodes:
        return {"episodes": 0}
    moved = [e for e in episodes if e.outcome == "MOVED"]
    triggered = [e for e in episodes if e.triggered]
    return {
        "episodes": len(episodes),
        "moved_rate": round(len(moved) / len(episodes), 4),
        "triggered_rate": round(len(triggered) / len(episodes), 4),
        "avg_favorable_pct": round(fmean(e.favorable_pct for e in episodes), 3),
        "by_direction": {
            d: {
                "episodes": len(sub),
                "moved_rate": round(sum(1 for e in sub if e.outcome == "MOVED") / len(sub), 4),
            }
            for d in ("up", "down")
            for sub in [[e for e in episodes if e.direction == d]]
            if sub
        },
    }
