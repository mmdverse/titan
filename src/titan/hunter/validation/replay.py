"""Event-driven candle replay of the production pre-move + trigger modules (pure).

Zero-lookahead contract: at bar ``i`` the engine sees only bars ``<= i`` (the bar
has CLOSED). Prediction and trigger decisions happen on bar close and fills occur
at ``open[i+1]`` (next-bar execution). Within a monitoring bar the STOP is checked
first (mission: stop-first on ties); gaps fill at the open (worse for stops); a
gap beyond SL/TP at fill time rejects the entry (setup dead / move done). Costs
are applied at settlement via ``risk.cost_pct`` (``costs_scale=2`` = double-cost).

The rule/gate/plan code paths are the PRODUCTION modules (premove.rules,
trigger.price_action, trigger.risk) — this replay validates those exact
decisions, not a re-implementation.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field

from titan.hunter.premove.features import ContextStats, compute_context_features
from titan.hunter.premove.rules import OUTCOME_THRESHOLD_PCT, evaluate_direction
from titan.hunter.research.moves import Candle
from titan.hunter.trigger.gates import passes_time_gate
from titan.hunter.trigger.price_action import analyze_price_action
from titan.hunter.trigger.risk import (
    MAX_ENTRY_DRIFT_PCT,
    MAX_MOVE_CONSUMED,
    MIN_NET_RR,
    cost_pct,
    executable_zone,
    plan_trade,
)

PRESSURE_RATIO_MIN = 1.6
ZONE_BAND_PCT = 0.1
PA_BAR_LOOKBACK = 30
BASE_BARS = 288
PRE_BARS = 12


@dataclass(frozen=True)
class ReplayConfig:
    timeframe: str
    horizon_hours: float
    costs_scale: float = 1.0
    pressure_min: float = PRESSURE_RATIO_MIN
    min_net_rr: float = MIN_NET_RR
    drift_max_pct: float = MAX_ENTRY_DRIFT_PCT
    vol_ratio_min: float = 1.6
    min_readiness: float = 0.5
    # v2 entry model: "retest" rests a limit at the signal-bar 50% level (Brooks)
    # and fills on the retest; "confirmation" is the v1 market-at-confirmation.
    entry_style: str = "retest"
    fill_window_bars: int = 0  # 0 = one horizon
    # live parity: momentum entries are off in production (battery-measured).
    allow_momentum: bool = False
    # trade management (mission: partial TP + stop management):
    #   "none" = fixed SL/TP; "breakeven" = SL->entry after +1R;
    #   "be_partial" = breakeven + take 50% at +2R.
    management: str = "none"
    # Market-Intelligence gate (mission module): trade only with the BTC 24h
    # drift — longs need ret24 >= 0, shorts need ret24 <= 0.
    btc_filter: bool = False
    # live policy (owner, 2026-12-11): signals have NO time expiry — the replay
    # tracks a filled trade until TP or SL, and a resting limit fills on any
    # later touch. False = that policy. True (default) keeps the legacy
    # research semantics (outcome window 2x horizon, EXPIRED at close).
    time_expiry: bool = True
    # quality gates (live parity — trigger.gates): decision times in these UTC
    # hours/weekdays (0=Monday) create no signal. Empty = off.
    skip_hours_utc: tuple[int, ...] = ()
    skip_weekdays_utc: tuple[int, ...] = ()


@dataclass
class EpisodeRecord:
    direction: str
    start_index: int
    predicted_price: float
    readiness: float
    signs: dict[str, bool]
    features: dict = field(default_factory=dict)  # frozen at episode birth (pre-move context)
    base_vol: float = 0.0  # frozen baseline for the pressure gate
    triggered: bool = False
    outcome: str = ""  # MOVED / NOT_MOVED (resolved at horizon)
    favorable_pct: float = 0.0
    adverse_pct: float = 0.0


@dataclass
class SignalRecord:
    direction: str
    decision_index: int
    entry_index: int
    entry: float
    sl: float
    tp: float
    target_basis: str
    planned_net_rr: float
    pa_setup: str = "NONE"  # H1/H2/L1/L2/FAILED_BREAKOUT/NONE
    style: str = "momentum"  # setup | momentum
    be_armed: bool = False  # stop moved to breakeven
    partial_price: float = 0.0  # 50% taken at +2R (0 = none)
    exit_index: int = 0
    exit_price: float = 0.0
    status: str = "SIGNALLED"  # TP_HIT / SL_HIT / EXPIRED / CENSORED (open at data end)
    mfe_pct: float = 0.0
    mae_pct: float = 0.0
    first_favorable_bar: int | None = None
    first_adverse_bar: int | None = None
    move_consumed_at_entry: float = 0.0

    @property
    def realized_r(self) -> float:
        risk = abs(self.entry - self.sl)
        if risk <= 0:
            return 0.0
        if self.partial_price:
            leg1 = (
                (self.partial_price - self.entry)
                if self.direction == "up"
                else (self.entry - self.partial_price)
            )
            leg2 = (
                (self.exit_price - self.entry) if self.direction == "up" else (self.entry - self.exit_price)
            )
            return (0.5 * leg1 + 0.5 * leg2) / risk
        gross = (self.exit_price - self.entry) if self.direction == "up" else (self.entry - self.exit_price)
        return gross / risk

    @property
    def captured_fraction(self) -> float:
        """Realized share of the maximum favorable move actually available."""
        if self.mfe_pct <= 0 or self.entry <= 0:
            return 0.0
        realized_pct = self.realized_r * abs(self.entry - self.sl) / self.entry * 100.0
        return max(0.0, min(1.0, realized_pct / self.mfe_pct))


@dataclass
class ReplayResult:
    episodes: list[EpisodeRecord] = field(default_factory=list)
    signals: list[SignalRecord] = field(default_factory=list)
    unfilled: int = 0
    bars: int = 0
    # gate funnel: how far candidates got before rejection (battery diagnostics)
    gate_moving: int = 0
    gate_pressure: int = 0
    gate_pa: int = 0
    gate_evidence: int = 0
    gate_drift: int = 0
    gate_plan: int = 0
    gate_consumed: int = 0
    gate_time: int = 0  # passed every gate but decision time is skipped (quality)
    gate_zone: int = 0  # executable entry zone invalid (too wide / stop or target inside)

    def add_funnel(self, other: ReplayResult) -> None:
        for name in (
            "gate_moving",
            "gate_pressure",
            "gate_pa",
            "gate_evidence",
            "gate_drift",
            "gate_plan",
            "gate_zone",
            "gate_consumed",
            "gate_time",
            "unfilled",
            "bars",
        ):
            setattr(self, name, getattr(self, name) + getattr(other, name))


def _tf_minutes(tf: str) -> float:
    return {
        "5m": 5.0,
        "15m": 15.0,
        "30m": 30.0,
        "1h": 60.0,
        "4h": 240.0,
        "12h": 720.0,
        "1d": 1440.0,
    }.get(tf, 5.0)


def _features_at(candles: list[Candle], i: int) -> tuple[dict[str, float], float] | None:
    """As-of features at the CLOSE of bar ``i`` (bars ``<= i`` only) + base vol."""
    start = i - PRE_BARS - BASE_BARS + 1
    if start < 0:
        return None
    window = candles[start : i + 1]  # 300 bars ending at i (i closed)
    if len(window) < PRE_BARS + 2:
        return None
    base = window[:-PRE_BARS]
    pre = window[-PRE_BARS:]
    base_vol = sum(c.volume for c in base) / len(base)
    stats = ContextStats(
        base_vol_mean=base_vol,
        high_window=max(c.high for c in window),
        low_window=min(c.low for c in window),
        close_now=candles[i].close,
        close_12_back=window[-PRE_BARS - 1].close,
        close_48_back=window[-49].close if len(window) >= 49 else 0.0,
    )
    try:
        feats = compute_context_features([c.volume for c in pre], stats, price=candles[i].close)
    except ValueError:
        return None
    feats["high_window"] = stats.high_window
    feats["low_window"] = stats.low_window
    return feats, base_vol


def replay_symbol(
    candles: list[Candle],
    config: ReplayConfig,
    ref_series: list[tuple[int, float]] | None = None,
) -> ReplayResult:
    """Replay one (symbol, timeframe) closed-candle series, ascending."""
    result = ReplayResult(bars=len(candles))
    context = PRE_BARS + BASE_BARS
    if len(candles) < context + 10:
        return result
    horizon_bars = max(2, int(config.horizon_hours * 60 / _tf_minutes(config.timeframe)))
    fill_window = config.fill_window_bars or horizon_bars
    if not config.time_expiry:
        fill_window = len(candles)  # resting limits never expire (fill on any touch)
    ref_times: list[int] = []
    ref_closes: list[float] = []
    if config.btc_filter and ref_series:
        ref_times = [t for t, _ in ref_series]
        ref_closes = [c for _, c in ref_series]
    active: dict[str, EpisodeRecord] = {}
    pending: list[SignalRecord] = []
    resting: list[SignalRecord] = []

    for i in range(context, len(candles)):
        bar = candles[i]
        # ---- resting limit orders (retest style): fill on touch, expire on window
        if resting:
            still_resting: list[SignalRecord] = []
            for rec in resting:
                if rec.direction == "up":
                    if bar.open <= rec.entry:
                        fill = bar.open  # gap through the limit -> better price
                    elif bar.low <= rec.entry:
                        fill = rec.entry
                    else:
                        fill = None
                else:
                    if bar.open >= rec.entry:
                        fill = bar.open
                    elif bar.high >= rec.entry:
                        fill = rec.entry
                    else:
                        fill = None
                if fill is None:
                    if i - rec.decision_index > fill_window:
                        result.unfilled += 1
                    else:
                        still_resting.append(rec)
                    continue
                dead = (
                    (fill <= rec.sl or fill >= rec.tp)
                    if rec.direction == "up"
                    else (fill >= rec.sl or fill <= rec.tp)
                )
                if dead:
                    result.unfilled += 1  # gap beyond invalidation/target at fill
                    continue
                rec.entry = fill
                rec.entry_index = i
                rec.status = "SIGNALLED"
                pending.append(rec)
                result.signals.append(rec)
            resting = still_resting
        packed = _features_at(candles, i)
        if packed is None:
            continue
        feats, base_vol = packed

        # ---- P1: prediction episodes (production rules, closed bars ≤ i)
        for direction in ("up", "down"):
            if direction in active:
                continue
            assess = evaluate_direction(direction, feats, vol_ratio_min=config.vol_ratio_min)
            if assess.readiness >= config.min_readiness:
                ep = EpisodeRecord(
                    direction=direction,
                    start_index=i,
                    predicted_price=bar.close,
                    readiness=assess.readiness,
                    signs=dict(assess.signs),
                    features=dict(feats),
                    base_vol=base_vol,
                )
                active[direction] = ep
                result.episodes.append(ep)

        # ---- P2: trigger gates at this close for active, untriggered episodes
        for direction in ("up", "down"):
            ep = active.get(direction)
            if ep is None or ep.triggered:
                continue
            if i - ep.start_index > 2 * horizon_bars:
                _resolve_episode(ep, candles, ep.start_index, 2 * horizon_bars)
                active.pop(direction, None)
                continue
            price = bar.close
            band = ep.predicted_price * ZONE_BAND_PCT / 100.0
            edge = ep.predicted_price + band if direction == "up" else ep.predicted_price - band
            moving = price >= edge if direction == "up" else price <= edge
            if not moving:
                continue
            result.gate_moving += 1
            pressure = (bar.volume / ep.base_vol) if ep.base_vol > 0 else 0.0
            if pressure < config.pressure_min:
                continue
            result.gate_pressure += 1
            pa_bars = [(c.open, c.high, c.low, c.close) for c in candles[max(0, i - PA_BAR_LOOKBACK) : i + 1]]
            try:
                pa = analyze_price_action(pa_bars, direction)
            except ValueError:
                continue
            result.gate_pa += 1
            contradicts = (direction == "up" and pa.trend_state == "TREND_DOWN") or (
                direction == "down" and pa.trend_state == "TREND_UP"
            )
            if contradicts or (not pa.confirmed and not config.allow_momentum):
                continue
            if ref_times:
                # Market-Intelligence gate: trade with the BTC 24h drift only
                k = bisect_right(ref_times, bar.open_ms) - 1
                k2 = bisect_right(ref_times, bar.open_ms - 24 * 3600 * 1000) - 1
                if k >= 0 and k2 >= 0 and ref_closes[k2] > 0:
                    ret24 = (ref_closes[k] / ref_closes[k2] - 1.0) * 100.0
                    if (direction == "up" and ret24 < 0.0) or (direction == "down" and ret24 > 0.0):
                        continue
            result.gate_evidence += 1
            retest = config.entry_style == "retest" and pa.confirmed and bool(pa.retest_ref)
            if retest:
                entry_ref = float(pa.retest_ref)
                # a resting limit: the close must stay on the trade's side of the zone
                if (direction == "up" and price <= entry_ref) or (direction == "down" and price >= entry_ref):
                    continue
            elif pa.confirmed and pa.confirmation_extreme:
                entry_ref = pa.confirmation_extreme
                if abs(price - entry_ref) / entry_ref * 100.0 > config.drift_max_pct:
                    continue
            else:
                entry_ref = edge
                if abs(price - entry_ref) / entry_ref * 100.0 > config.drift_max_pct:
                    continue
            result.gate_drift += 1
            sl_candidate = (
                pa.invalidation
                if (pa.confirmed and pa.invalidation is not None)
                else (
                    ep.predicted_price * (1 - ZONE_BAND_PCT / 100.0)
                    if direction == "up"
                    else ep.predicted_price * (1 + ZONE_BAND_PCT / 100.0)
                )
            )
            plan = plan_trade(
                direction=direction,
                price=price,
                sl_candidate=sl_candidate,
                high_window=ep.features["high_window"],
                low_window=ep.features["low_window"],
                horizon_hours=config.horizon_hours,
            )
            if plan is None or plan.net_rr < config.min_net_rr:
                continue
            result.gate_plan += 1
            # same executable-zone rule as the live engine (parity)
            zone = executable_zone(
                direction=direction,
                entry_ref=entry_ref,
                price=price,
                plan_sl=plan.sl,
                plan_tp=plan.tp,
            )
            if not zone.valid:
                result.gate_zone += 1
                continue
            total = abs(plan.tp - ep.predicted_price)
            consumed = abs(price - ep.predicted_price) / total if total > 0 else 1.0
            if consumed > MAX_MOVE_CONSUMED:
                continue
            result.gate_consumed += 1
            if not passes_time_gate(candles[i].open_ms, config.skip_hours_utc, config.skip_weekdays_utc):
                result.gate_time += 1
                continue
            signal = SignalRecord(
                direction=direction,
                decision_index=i,
                entry_index=i + 1,
                entry=entry_ref,
                sl=plan.sl,
                tp=plan.tp,
                target_basis=plan.target_basis,
                planned_net_rr=plan.net_rr,
                pa_setup=pa.setup,
                style="setup" if pa.confirmed else "momentum",
                move_consumed_at_entry=consumed,
            )
            ep.triggered = True
            if retest:
                signal.status = "PENDING_FILL"
                resting.append(signal)  # fills on a later bar via the resting scan
                continue
            # v1 market semantics: fill at the next open (within drift of the
            # reference) or limit-touch at the reference; otherwise unfilled.
            if i + 1 >= len(candles):
                continue
            nxt = candles[i + 1]
            entry = None
            if abs(nxt.open - entry_ref) / entry_ref * 100.0 <= config.drift_max_pct:
                entry = nxt.open  # market fill at the next open
            elif direction == "up" and nxt.low <= entry_ref:
                entry = entry_ref  # resting buy-limit touched
            elif direction == "down" and nxt.high >= entry_ref:
                entry = entry_ref  # resting sell-limit touched
            if entry is None:
                result.unfilled += 1
                continue
            # fill-time gap guards: beyond invalidation = setup dead; beyond target = done
            if direction == "up":
                if entry <= plan.sl or entry >= plan.tp:
                    result.unfilled += 1
                    continue
            else:
                if entry >= plan.sl or entry <= plan.tp:
                    result.unfilled += 1
                    continue
            signal.entry = entry
            pending.append(signal)
            result.signals.append(signal)

        # ---- monitoring on closed bars from the entry bar onward (stop-first)
        still: list[SignalRecord] = []
        for signal in pending:
            if i < signal.entry_index:
                still.append(signal)
                continue
            _update_path(signal, bar, i)
            status, exit_price = _monitor_bar(signal, bar, config.management)
            if status is None and config.time_expiry and i - signal.entry_index > 2 * horizon_bars:
                status, exit_price = "EXPIRED", bar.close
            if status is not None:
                signal.status = status
                signal.exit_price = exit_price
                signal.exit_index = i
                active.pop(signal.direction, None)  # episode ends with its signal
            else:
                still.append(signal)
        pending = still

    result.unfilled += len(resting)  # resting limits that never filled
    final_status = "EXPIRED" if config.time_expiry else "CENSORED"
    for signal in pending:
        # without time expiry an open trade at data end is UNRESOLVED (censored),
        # not a loss/expiry: TP/SL may still resolve after the export window.
        signal.status = final_status
        signal.exit_price = candles[-1].close
        signal.exit_index = len(candles) - 1
    for ep in result.episodes:
        if not ep.outcome:
            _resolve_episode(ep, candles, ep.start_index, 2 * horizon_bars)
    return result


def _monitor_bar(signal: SignalRecord, bar: Candle, mode: str = "none") -> tuple[str | None, float]:
    """Stop-first within the bar; gaps fill at the open. Management arms at the
    END of a bar (no intra-bar path assumptions): stop -> breakeven after +1R
    and, in ``be_partial`` mode, 50% of the position exits at +2R."""
    up = signal.direction == "up"
    risk = abs(signal.entry - signal.sl)
    stop = signal.entry if signal.be_armed else signal.sl
    # 1. stop first (conservative)
    if (up and bar.low <= stop) or (not up and bar.high >= stop):
        gapped = (up and bar.open < stop) or (not up and bar.open > stop)
        return "SL_HIT", (bar.open if gapped else stop)
    # 2. management updates (end-of-bar state change)
    if mode != "none" and risk > 0:
        arm = signal.entry + risk if up else signal.entry - risk
        part = signal.entry + 2.0 * risk if up else signal.entry - 2.0 * risk
        if mode == "be_partial" and not signal.partial_price:
            if (up and bar.high >= part) or (not up and bar.low <= part):
                signal.partial_price = part
                signal.be_armed = True
        if (up and bar.high >= arm) or (not up and bar.low <= arm):
            signal.be_armed = True
    # 3. target
    if (up and bar.high >= signal.tp) or (not up and bar.low <= signal.tp):
        gapped = (up and bar.open > signal.tp) or (not up and bar.open < signal.tp)
        return "TP_HIT", (bar.open if gapped else signal.tp)
    return None, 0.0


def _update_path(signal: SignalRecord, bar: Candle, i: int) -> None:
    entry = signal.entry
    if signal.direction == "up":
        fav = (bar.high - entry) / entry * 100.0
        adv = (entry - bar.low) / entry * 100.0
        favorable_close = bar.close > entry
    else:
        fav = (entry - bar.low) / entry * 100.0
        adv = (bar.high - entry) / entry * 100.0
        favorable_close = bar.close < entry
    signal.mfe_pct = max(signal.mfe_pct, fav)
    signal.mae_pct = max(signal.mae_pct, adv)
    if favorable_close and signal.first_favorable_bar is None:
        signal.first_favorable_bar = i
    if not favorable_close and signal.first_adverse_bar is None:
        signal.first_adverse_bar = i


def _resolve_episode(ep: EpisodeRecord, candles: list[Candle], start: int, horizon: int) -> None:
    end = min(len(candles), start + horizon)
    ref = ep.predicted_price
    if ref <= 0 or start >= len(candles):
        return
    fav = adv = 0.0
    for bar in candles[start:end]:
        if ep.direction == "up":
            fav = max(fav, (bar.high - ref) / ref * 100.0)
            adv = max(adv, (ref - bar.low) / ref * 100.0)
        else:
            fav = max(fav, (ref - bar.low) / ref * 100.0)
            adv = max(adv, (bar.high - ref) / ref * 100.0)
    ep.favorable_pct = fav
    ep.adverse_pct = adv
    ep.outcome = "MOVED" if (fav >= OUTCOME_THRESHOLD_PCT and fav > adv) else "NOT_MOVED"


def net_cost_pct(config: ReplayConfig) -> float:
    return cost_pct(config.horizon_hours) * config.costs_scale
