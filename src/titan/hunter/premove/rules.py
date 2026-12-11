"""P0-3 research rules → watchlist assessment (pure).

Thresholds come from the measured event-vs-control lifts in
docs/rebuild/03-big-move-research_FA.md and must be re-validated out-of-sample
(the scanner resolves every prediction against real price action). A direction
assessment is always returned; a *qualified prediction* requires readiness ≥ 0.5
(volume expansion alone is not enough — it needs corroboration).
"""

from __future__ import annotations

from dataclasses import dataclass, field

VOL_RATIO_THRESHOLD = 1.6      # pre/1h-window volume vs 24h baseline (P0-3: events 1.8-2.3x)
SPIKE_BARS_THRESHOLD = 2.0     # bars with volume ≥ 2× baseline in the pre window
LIVE_VOL_RATIO_THRESHOLD = 1.6  # same bar on the fresh 1m flow stream
TREND_48_UP_PCT = 0.5          # up-moves follow positive 4h legs (P0-3: +2..3%)
TREND_12_DOWN_PCT = -0.5       # down-moves follow short-term weakness (P0-3: ~-1%)
TREND_48_BLOWOFF_PCT = 15.0    # 50% crashes launched from parabolic run-ups (P0-3: +38%)
EXTENSION_PCT = 20.0           # launches sit far off the 24h low (P0-3: 24-37% vs 10-17%)
OI_BUILDUP_PCT = 5.0           # OI grew ≥5% in the hour before the move (P0-3: +11% at extremes)
QUALIFIED_READINESS = 0.5


@dataclass(frozen=True)
class DirectionAssessment:
    direction: str
    readiness: float
    signs: dict[str, bool] = field(default_factory=dict)

    @property
    def qualified(self) -> bool:
        return self.readiness >= QUALIFIED_READINESS


def evaluate_direction(
    direction: str,
    features: dict[str, float],
    *,
    oi_delta_1h_pct: float | None = None,
    vol_ratio_min: float = VOL_RATIO_THRESHOLD,
) -> DirectionAssessment:
    """Score one direction from live features; never raises on missing extras."""
    if direction not in ("up", "down"):
        raise ValueError("direction must be up or down")

    vol = features.get("vol_ratio", 0.0)
    spikes = features.get("spike_bars", 0.0)
    live = features.get("live_vol_ratio_1m", 0.0)
    t12 = features.get("trend_12bar_pct", 0.0)
    t48 = features.get("trend_48bar_pct", 0.0)
    dist_low = features.get("dist_low_24h_pct", 0.0)

    r_vol = vol >= vol_ratio_min or spikes >= SPIKE_BARS_THRESHOLD or live >= LIVE_VOL_RATIO_THRESHOLD
    if direction == "up":
        r_trend = t48 >= TREND_48_UP_PCT
    else:
        r_trend = t12 <= TREND_12_DOWN_PCT or t48 >= TREND_48_BLOWOFF_PCT
    r_ext = dist_low >= EXTENSION_PCT
    r_oi = oi_delta_1h_pct is not None and oi_delta_1h_pct >= OI_BUILDUP_PCT

    signs = {
        "vol_expansion": r_vol,
        "trend_continuation": r_trend,
        "extension": r_ext,
        "oi_buildup": r_oi,
    }
    readiness = (2.0 * float(r_vol) + float(r_trend) + float(r_ext) + float(r_oi)) / 5.0
    return DirectionAssessment(direction=direction, readiness=readiness, signs=signs)


HORIZON_HOURS = {"5m": 2.0, "15m": 2.0, "1h": 8.0}  # P0-3 lookahead horizons (1h/2h/8h + slack)
OUTCOME_THRESHOLD_PCT = 5.0  # the lowest "significant move" class from P0-3


def resolve_outcome(
    predicted_price: float,
    direction: str,
    horizon_bars: list[tuple[float, float, float]],  # (high, low, close) after prediction
    *,
    threshold_pct: float = OUTCOME_THRESHOLD_PCT,
) -> tuple[str, float, float]:
    """Resolve a prediction against post-prediction price action.

    Returns (status, favorable_pct, adverse_pct):
    - RESOLVED_WIN:  favorable ≥ threshold and favorable > adverse
    - RESOLVED_LOSS: adverse ≥ threshold and adverse ≥ favorable
    - RESOLVED_EXPIRED: no significant move inside the horizon (honest non-event)
    """
    if predicted_price <= 0:
        raise ValueError("predicted price must be positive")
    if direction not in ("up", "down"):
        raise ValueError("direction must be up or down")
    favorable = 0.0
    adverse = 0.0
    for high, low, _close in horizon_bars:
        if direction == "up":
            favorable = max(favorable, (high - predicted_price) / predicted_price * 100.0)
            adverse = max(adverse, (predicted_price - low) / predicted_price * 100.0)
        else:
            favorable = max(favorable, (predicted_price - low) / predicted_price * 100.0)
            adverse = max(adverse, (high - predicted_price) / predicted_price * 100.0)
    if favorable >= threshold_pct and favorable > adverse:
        status = "RESOLVED_WIN"
    elif adverse >= threshold_pct and adverse >= favorable:
        status = "RESOLVED_LOSS"
    else:
        status = "RESOLVED_EXPIRED"
    return status, round(favorable, 3), round(adverse, 3)
