"""Brooks-inspired causal setup detectors (OHLCV only).

Each detector returns SetupSignal with entry trigger (stop order above/below
the signal bar), structural stop, structural target and the net RR after fees
and slippage. A signal is emitted only when net RR >= MIN_NET_RR.

Detectors look at bars [0..index] only; the entry executes on the NEXT bar.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

import pandas as pd

from titan.modules.sniper.structure import StructureState, range_bounds

TAKER_FEE = Decimal("0.0006")   # 0.06% per side (Toobit VIP0)
SLIPPAGE = Decimal("0.0002")    # 0.02% per side, liquid majors
MIN_NET_RR = Decimal("4.0")


@dataclass(frozen=True, slots=True)
class SetupSignal:
    setup: str
    direction: str  # LONG | SHORT
    index: int
    entry_stop: Decimal
    stop_loss: Decimal
    target: Decimal
    net_rr: Decimal
    reasons: tuple[str, ...]


def _net_rr(entry: Decimal, stop: Decimal, target: Decimal) -> Decimal:
    risk = abs(entry - stop) + entry * (TAKER_FEE + SLIPPAGE) + stop * (TAKER_FEE + SLIPPAGE)
    reward = abs(target - entry) - (entry * (TAKER_FEE + SLIPPAGE) + target * (TAKER_FEE + SLIPPAGE))
    if risk <= 0:
        return Decimal("0")
    return reward / risk


def _bull_signal_bar(o_, h_, l_, c_) -> bool:
    if not c_ > o_:
        return False
    rng = max(h_ - l_, 1e-12)
    return (c_ - l_) / rng >= 0.6


def _bear_signal_bar(o_, h_, l_, c_) -> bool:
    if not c_ < o_:
        return False
    rng = max(h_ - l_, 1e-12)
    return (h_ - c_) / rng >= 0.6


def detect_h2_pullback(
    frame: pd.DataFrame,
    states: list[StructureState],
    index: int,
    *,
    direction: str,
    leg_lookback: int = 30,
) -> SetupSignal | None:
    """Second-entry pullback continuation (H2 long / L2 short).

    Conditions (long, mirrored for short):
      * Always-in regime is up (BOS_UP most recently, trend==UP)
      * a pullback leg of >= 1 counter-trend bar occurred after the last swing high
      * the prior bar attempt failed (entry trigger of the earlier bar was never filled
        or leg made a lower low) -- approximated as "two down-swings inside the leg"
      * this bar is a bull signal bar closing in the upper 60%
      * entry stop one tick above this bar's high; stop below the leg's lowest low
      * target = pole projection: entry +/- the height of the last completed
        impulse leg (leg = leg measured move); RR net >= 4 required
    """
    st = states[index]
    long = direction == "LONG"
    if long and st.trend != "UP":
        return None
    if not long and st.trend != "DOWN":
        return None
    if index < 5:
        return None
    o_ = float(frame["open"].iloc[index])
    h_ = float(frame["high"].iloc[index])
    l_ = float(frame["low"].iloc[index])
    c_ = float(frame["close"].iloc[index])
    if long and not _bull_signal_bar(o_, h_, l_, c_):
        return None
    if not long and not _bear_signal_bar(o_, h_, l_, c_):
        return None

    leg_start = max(0, index - leg_lookback)
    if long:
        leg_low = float(frame["low"].iloc[leg_start:index].min())
        # count leg dips: local lower lows since leg_start
        lows = frame["low"].iloc[leg_start:index + 1].to_numpy(dtype=float)
        dips = sum(
            1 for j in range(1, len(lows) - 1)
            if lows[j] < lows[j - 1] and lows[j] <= lows[j + 1]
        )
        if dips < 2:  # require second attempt structure
            return None
        last_h = st.last_swing_high
        prev_l = st.prev_swing_low
        if last_h is None or prev_l is None:
            return None
        pole = last_h.price - prev_l.price
        if pole <= 0:
            return None
        entry, stop = Decimal(str(h_ + 1e-12)), Decimal(str(leg_low))
        risk = entry - stop
        if risk <= 0:
            return None
        target = entry + Decimal(str(pole))
    else:
        leg_high = float(frame["high"].iloc[leg_start:index].max())
        highs = frame["high"].iloc[leg_start:index + 1].to_numpy(dtype=float)
        dips = sum(
            1 for j in range(1, len(highs) - 1)
            if highs[j] > highs[j - 1] and highs[j] >= highs[j + 1]
        )
        if dips < 2:
            return None
        prev_h = st.prev_swing_high
        last_l = st.last_swing_low
        if prev_h is None or last_l is None:
            return None
        pole = prev_h.price - last_l.price
        if pole <= 0:
            return None
        entry, stop = Decimal(str(l_ - 1e-12)), Decimal(str(leg_high))
        risk = stop - entry
        if risk <= 0:
            return None
        target = entry - Decimal(str(pole))
    net = _net_rr(entry, stop, target)
    if net < MIN_NET_RR:
        return None
    return SetupSignal(
        setup="H2_PULLBACK" if long else "L2_PULLBACK",
        direction=direction,
        index=index,
        entry_stop=entry,
        stop_loss=stop,
        target=target,
        net_rr=net,
        reasons=("AI trend regime", "second structural leg", "signal bar close>0.6", "structural stop"),
    )


def detect_breakout_retest(
    frame: pd.DataFrame,
    states: list[StructureState],
    index: int,
    *,
    direction: str,
    lookback: int = 20,
) -> SetupSignal | None:
    """Breakout-pullback (BOP) continuation.

    Requirements (long, mirrored for short):
      * a BOS_UP printed within the last `lookback` bars (fresh breakout)
      * a pullback retraced into the broken level zone (within 1 ATR of the
        broken swing high) without closing back deep inside
      * this bar is a bull signal bar
      * entry stop above bar high; stop below the retest low; target = BOS origin
        + measured move (range height); net RR >= 4
    """
    states[index]
    long = direction == "LONG"
    bos_bar = None
    for j in range(max(0, index - lookback), index + 1):
        bos = states[j].bos
        if long and bos == "BOS_UP":
            bos_bar = j
        elif not long and bos == "BOS_DOWN":
            bos_bar = j
    if bos_bar is None or bos_bar == index:
        return None
    o_ = float(frame["open"].iloc[index])
    h_ = float(frame["high"].iloc[index])
    l_ = float(frame["low"].iloc[index])
    c_ = float(frame["close"].iloc[index])
    if long and not _bull_signal_bar(o_, h_, l_, c_):
        return None
    if not long and not _bear_signal_bar(o_, h_, l_, c_):
        return None
    broken = states[bos_bar].last_swing_high if long else states[bos_bar].last_swing_low
    if broken is None:
        return None
    level = broken.price
    atr = float((frame["high"] - frame["low"]).iloc[max(0, index - 14):index + 1].mean())
    if long:
        if not (abs(l_ - level) <= atr or l_ <= level <= h_):
            return None
        entry, stop = Decimal(str(h_ + 1e-12)), Decimal(str(l_ - atr * 0.25))
        rng = range_bounds(frame, bos_bar, lookback=60)
        height = (rng[1] - rng[0]) if rng else abs(c_ - level)
        target = entry + Decimal(str(height))
    else:
        if not (abs(h_ - level) <= atr or l_ <= level <= h_):
            return None
        entry, stop = Decimal(str(l_ - 1e-12)), Decimal(str(h_ + atr * 0.25))
        rng = range_bounds(frame, bos_bar, lookback=60)
        height = (rng[1] - rng[0]) if rng else abs(level - c_)
        target = entry - Decimal(str(height))
    net = _net_rr(entry, stop, target)
    if net < MIN_NET_RR:
        return None
    return SetupSignal(
        setup="BREAKOUT_RETEST",
        direction=direction,
        index=index,
        entry_stop=entry,
        stop_loss=stop,
        target=target,
        net_rr=net,
        reasons=("fresh BOS", "retest into broken level", "signal bar", "measured-move target"),
    )


def detect_failed_breakout(
    frame: pd.DataFrame,
    states: list[StructureState],
    index: int,
    *,
    direction: str,
    lookback: int = 20,
) -> SetupSignal | None:
    """Failed breakout fade (Upthrust/Spring).

    prior bar(s) closed outside the lookback range extreme, and this bar
    closes back inside with a strong opposite signal close.
    Entry against the failed break; stop beyond the sweep extreme;
    target = opposite range edge; net RR >= 4.
    """
    long = direction == "LONG"
    if index < lookback + 2:
        return None
    seg_lo = float(frame["low"].iloc[index - lookback - 1 : index - 1].min())
    seg_hi = float(frame["high"].iloc[index - lookback - 1 : index - 1].max())
    window_hi = float(frame["high"].iloc[index - 1])
    window_lo = float(frame["low"].iloc[index - 1])
    o_ = float(frame["open"].iloc[index])
    h_ = float(frame["high"].iloc[index])
    l_ = float(frame["low"].iloc[index])
    c_ = float(frame["close"].iloc[index])
    if long:
        swept = window_lo < seg_lo
        if not (swept and c_ > seg_lo and _bull_signal_bar(o_, h_, l_, c_)):
            return None
        entry, stop = Decimal(str(h_ + 1e-12)), Decimal(str(l_))
        target = Decimal(str(seg_hi))
    else:
        swept = window_hi > seg_hi
        if not (swept and c_ < seg_hi and _bear_signal_bar(o_, h_, l_, c_)):
            return None
        entry, stop = Decimal(str(l_ - 1e-12)), Decimal(str(h_))
        target = Decimal(str(seg_lo))
    net = _net_rr(entry, stop, target)
    if net < MIN_NET_RR:
        return None
    return SetupSignal(
        setup="FAILED_BREAKOUT",
        direction=direction,
        index=index,
        entry_stop=entry,
        stop_loss=stop,
        target=target,
        net_rr=net,
        reasons=("sweep of range extreme", "close back inside", "strong opposite close"),
    )


DETECTORS = (detect_h2_pullback, detect_breakout_retest, detect_failed_breakout)


def detect_signals(
    frame: pd.DataFrame,
    states: list[StructureState],
    *,
    direction: str,
) -> list[SetupSignal]:
    out: list[SetupSignal] = []
    for i in range(len(frame)):  # noqa: B007
        for det in DETECTORS:
            sig = det(frame, states, i, direction=direction)
            if sig is not None:
                out.append(sig)
    return out
