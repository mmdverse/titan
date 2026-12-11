"""Winner/loser forensics over per-signal battery dumps (pure stdlib).

The one hard rule (post-hoc selection trap, train +0.55 / val −0.37 seen before):
every candidate filter is judged on TRAIN first and MUST also hold on VAL and
OOS — a cut that only works on the window that suggested it is rejected.
Only PRE-ENTRY features may become live gates; outcome fields are diagnostics.
"""

from __future__ import annotations

import csv
from bisect import bisect_right
from statistics import fmean

DAY_MS = 86_400_000
HOUR_MS = 3_600_000


def load_signal_rows(path: str) -> list[dict]:
    """Load a per-signal dump CSV (``write_signal_dump`` format) with typing."""
    out: list[dict] = []
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh):
            ts = int(row["decision_ms"])
            out.append({
                "symbol": row["symbol"],
                "decision_ms": ts,
                "direction": row["direction"],
                "style": row["style"],
                "pa_setup": row["pa_setup"],
                "target_basis": row["target_basis"],
                "planned_net_rr": float(row["planned_net_rr"]),
                "risk_pct": float(row["risk_pct"]),
                "move_consumed_at_entry": float(row["move_consumed_at_entry"]),
                "status": row["status"],
                "hold_bars": int(row["hold_bars"]),
                "realized_r": float(row["realized_r"]),
                "hour_utc": (ts // HOUR_MS) % 24,
                "weekday_utc": ((ts // DAY_MS) + 3) % 7,  # 0=Monday
            })
    return out


def load_ref_series(path: str) -> tuple[list[int], list[float]]:
    times: list[int] = []
    closes: list[float] = []
    with open(path, newline="") as fh:
        for row in csv.reader(fh):
            if not row or row[0] == "open_ms":
                continue
            times.append(int(row[0]))
            closes.append(float(row[1]))
    return times, closes


def btc_ret24(
    times: list[int], closes: list[float], ts_ms: int, window_ms: int = DAY_MS
) -> float | None:
    """BTC trailing-window return at a decision time (None if out of range)."""
    if not times:
        return None
    i = bisect_right(times, ts_ms) - 1
    j = bisect_right(times, ts_ms - window_ms) - 1
    if i < 0 or j < 0 or closes[j] <= 0:
        return None
    return (closes[i] / closes[j] - 1.0) * 100.0


def annotate_btc(rows: list[dict], times: list[int], closes: list[float]) -> None:
    """Attach ``btc_ret24`` and ``btc_aligned`` (trade with the 24h drift)."""
    for r in rows:
        ret = btc_ret24(times, closes, r["decision_ms"])
        r["btc_ret24"] = ret
        if ret is None:
            r["btc_aligned"] = None
        else:
            r["btc_aligned"] = (ret >= 0) if r["direction"] == "up" else (ret <= 0)


def split_bounds_ms(rows: list[dict]) -> dict[str, tuple[int, int]]:
    """Train / val / OOS by decision wall-time (60/20/20, chronological)."""
    ts = [r["decision_ms"] for r in rows]
    lo, hi = min(ts), max(ts) + 1
    span = hi - lo
    t1, t2 = lo + int(span * 0.6), lo + int(span * 0.8)
    return {"train": (lo, t1), "val": (t1, t2), "oos": (t2, hi)}


def _net_r(r: dict, costs_pct: float) -> float:
    risk = r["risk_pct"]
    return r["realized_r"] - (costs_pct / risk if risk > 0 else 0.0)


def score_rows(rows: list[dict], costs_pct: float = 0.1825) -> dict:
    """Metrics on resolved trades only (CENSORED excluded — unresolved)."""
    scored = [r for r in rows if r["status"] != "CENSORED"]
    wins = [r for r in scored if r["realized_r"] > 0.1]
    losses = [r for r in scored if r["realized_r"] < -0.1]
    gross_win = sum(_net_r(r, costs_pct) for r in wins)
    gross_loss = abs(sum(_net_r(r, costs_pct) for r in losses))
    return {
        "n": len(rows),
        "scored": len(scored),
        "wins": len(wins),
        "losses": len(losses),
        "wr": round(len(wins) / len(scored), 4) if scored else None,
        "pf": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "avgR": round(fmean(_net_r(r, costs_pct) for r in scored), 4) if scored else None,
    }


def score_with_splits(
    rows: list[dict], bounds: dict[str, tuple[int, int]], costs_pct: float = 0.1825
) -> dict:
    out: dict[str, dict] = {"overall": score_rows(rows, costs_pct)}
    for name, (lo, hi) in bounds.items():
        out[name] = score_rows(
            [r for r in rows if lo <= r["decision_ms"] < hi], costs_pct
        )
    val_oos = [
        r for r in rows
        if bounds["val"][0] <= r["decision_ms"] < bounds["oos"][1]
    ]
    out["val+oos"] = score_rows(val_oos, costs_pct)
    return out


def evaluate_cut(
    rows: list[dict],
    keep,
    bounds: dict[str, tuple[int, int]],
    costs_pct: float = 0.1825,
    label: str = "",
) -> dict:
    """Score the rows a candidate filter KEEPS, split-wise."""
    kept = [r for r in rows if keep(r)]
    splits = score_with_splits(kept, bounds, costs_pct)
    return {"label": label, "dropped": len(rows) - len(kept), **splits}
