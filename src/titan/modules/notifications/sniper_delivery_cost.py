"""Conservative point-in-time *estimate*, not a fill or future-funding guarantee."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import FundingHistory, MarketTicker, ShortTermSignal
from titan.modules.sniper.setups import SLIPPAGE, TAKER_FEE

QUOTE_MAX_AGE = timedelta(seconds=90)
FUNDING_MAX_AGE = timedelta(hours=24)
FUNDING_MODEL_HOURS = 24  # disclosed estimate; not a forced position exit


@dataclass(frozen=True)
class CostEstimate:
    rr: Decimal
    spread: Decimal
    funding_budget: Decimal
    funding_period_hours: int


def _aware(t: datetime) -> datetime:
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t


def estimate_costs(
    signal: ShortTermSignal, ticker: MarketTicker | None, funding: FundingHistory | None, now: datetime
) -> tuple[str | None, CostEstimate | None]:
    if ticker is None or ticker.is_stale or ticker.exchange_time is None:
        return "sniper_quote_unavailable", None
    if not (
        timedelta(0) <= now - _aware(ticker.observed_at) <= QUOTE_MAX_AGE
        and timedelta(0) <= now - _aware(ticker.exchange_time) <= QUOTE_MAX_AGE
    ):
        return "sniper_quote_stale", None
    if funding is None or not (timedelta(0) <= now - _aware(funding.funding_time) <= FUNDING_MAX_AGE):
        return "sniper_funding_unavailable", None
    match = re.fullmatch(r"(\d{1,2})H", str(funding.period or "").upper())
    if not match or not 1 <= int(match.group(1)) <= 24:
        return "sniper_funding_period_unavailable", None
    try:
        entry = Decimal(str(signal.entry_low))
        entry_hi = Decimal(str(signal.entry_high))
        stop = Decimal(str(signal.stop_loss))
        target = Decimal(str(signal.tp1))
        bid = Decimal(str(ticker.bid_price))
        ask = Decimal(str(ticker.ask_price))
        rate = Decimal(str(ticker.funding_rate))
    except (InvalidOperation, ValueError, TypeError):
        return "sniper_cost_input_missing", None
    if not all(x.is_finite() for x in (entry, entry_hi, stop, target, bid, ask, rate)):
        return "sniper_cost_input_invalid", None
    if min(entry, entry_hi, stop, target, bid, ask) <= 0 or ask < bid or entry != entry_hi:
        return "sniper_cost_input_invalid", None
    if signal.direction == "LONG":
        if not stop < entry < target or ask >= entry:
            return "sniper_entry_not_actionable", None
        gross_risk, gross_reward = entry - stop, target - entry
    elif signal.direction == "SHORT":
        if not target < entry < stop or bid <= entry:
            return "sniper_entry_not_actionable", None
        gross_risk, gross_reward = stop - entry, entry - target
    else:
        return "sniper_direction_invalid", None
    period_hours = int(match.group(1))
    funding_budget = entry * abs(rate) * math.ceil(FUNDING_MODEL_HOURS / period_hours)
    spread = ask - bid
    risk_cost = (entry + stop) * (TAKER_FEE + SLIPPAGE) + spread + funding_budget
    reward_cost = (entry + target) * (TAKER_FEE + SLIPPAGE) + spread + funding_budget
    rr = (gross_reward - reward_cost) / (gross_risk + risk_cost)
    if rr < 4:
        return "sniper_rr_after_costs_below_4", None
    return None, CostEstimate(
        rr=rr, spread=spread, funding_budget=funding_budget, funding_period_hours=period_hours
    )


async def check_costs(session: AsyncSession, signal: ShortTermSignal, now: datetime):
    ticker = await session.scalar(
        select(MarketTicker)
        .where(MarketTicker.contract_id == signal.contract_id)
        .order_by(MarketTicker.observed_at.desc())
        .limit(1)
    )
    funding = await session.scalar(
        select(FundingHistory)
        .where(FundingHistory.contract_id == signal.contract_id)
        .order_by(FundingHistory.funding_time.desc())
        .limit(1)
    )
    return estimate_costs(signal, ticker, funding, now)
