from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import Contract, PaperAccount, PaperTrade, Signal


@dataclass(frozen=True, slots=True)
class PositionSize:
    quantity: float
    notional: float
    leverage: float
    margin: float
    risk_amount: float
    liquidation_price: float
    liquidation_distance: float
    capped_by: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "quantity": self.quantity,
            "notional": self.notional,
            "leverage": self.leverage,
            "margin": self.margin,
            "risk_amount": self.risk_amount,
            "liquidation_price": self.liquidation_price,
            "liquidation_distance": self.liquidation_distance,
            "capped_by": self.capped_by,
        }


@dataclass(frozen=True, slots=True)
class RiskDecision:
    approved: bool
    reasons: list[str]
    position: PositionSize | None
    checks: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "reasons": self.reasons,
            "position": self.position.as_dict() if self.position else None,
            "checks": self.checks,
        }


def _round_step(value: float, step: float | None) -> float:
    if not step or step <= 0:
        return value
    increment = Decimal(str(step))
    units = (Decimal(str(value)) / increment).to_integral_value(rounding=ROUND_DOWN)
    return float(units * increment)


def position_size(
    *,
    direction: str,
    entry_price: float,
    stop_price: float,
    equity: float,
    settings: Settings,
    contract: Contract | None = None,
) -> PositionSize | None:
    if entry_price <= 0 or equity <= 0 or stop_price <= 0:
        return None
    stop_distance = abs(entry_price - stop_price)
    if stop_distance <= 0:
        return None
    risk_amount = equity * settings.risk_per_trade
    quantity = risk_amount / stop_distance
    requested_notional = quantity * entry_price
    leverage_cap = min(
        settings.max_leverage,
        float(contract.max_leverage)
        if contract is not None and contract.max_leverage
        else settings.max_leverage,
    )
    max_notional = equity * settings.max_position_fraction * leverage_cap
    capped_by = None
    if requested_notional > max_notional:
        quantity = max_notional / entry_price
        requested_notional = max_notional
        capped_by = "MAX_POSITION_NOTIONAL"
    if contract is not None:
        if contract.max_quantity:
            quantity = min(quantity, float(contract.max_quantity))
        if contract.step_size:
            quantity = _round_step(quantity, float(contract.step_size))
        if contract.min_quantity and quantity < float(contract.min_quantity):
            return None
        if contract.min_notional and quantity * entry_price < float(contract.min_notional):
            return None
    if quantity <= 0:
        return None
    notional = quantity * entry_price
    leverage = min(leverage_cap, max(1.0, notional / (equity * settings.max_position_fraction)))
    # Isolated-margin approximation. Real maintenance tiers must be supplied by exchange metadata
    # before any live routing is ever considered; this build never routes orders.
    maintenance_margin_rate = 0.005
    if direction == "LONG":
        liquidation_price = entry_price * (1 - 1 / leverage + maintenance_margin_rate)
        liquidation_distance = (entry_price - liquidation_price) / entry_price
        if stop_price <= liquidation_price:
            return None
    else:
        liquidation_price = entry_price * (1 + 1 / leverage - maintenance_margin_rate)
        liquidation_distance = (liquidation_price - entry_price) / entry_price
        if stop_price >= liquidation_price:
            return None
    return PositionSize(
        quantity=quantity,
        notional=notional,
        leverage=leverage,
        margin=notional / leverage,
        risk_amount=risk_amount,
        liquidation_price=liquidation_price,
        liquidation_distance=liquidation_distance,
        capped_by=capped_by,
    )


async def _period_pnl(session: AsyncSession, account_id: int, start: datetime) -> float:
    value = await session.scalar(
        select(func.coalesce(func.sum(PaperTrade.net_pnl), 0)).where(
            PaperTrade.account_id == account_id,
            PaperTrade.status == "CLOSED",
            PaperTrade.exit_time >= start,
        )
    )
    return float(value or 0)


async def _portfolio_exposure(session: AsyncSession, account_id: int) -> tuple[int, float, float]:
    trades = (
        await session.scalars(
            select(PaperTrade).where(PaperTrade.account_id == account_id, PaperTrade.status == "OPEN")
        )
    ).all()
    gross = sum(float(trade.quantity) * float(trade.entry_price) for trade in trades)
    risk = sum(
        abs(float(trade.entry_price) - float(trade.stop_loss)) * float(trade.quantity) for trade in trades
    )
    return len(trades), gross, risk


async def evaluate_signal_risk(
    session: AsyncSession,
    settings: Settings,
    account: PaperAccount,
    signal: Signal,
    contract: Contract,
    *,
    now: datetime | None = None,
) -> RiskDecision:
    now = now or datetime.now(tz=UTC)
    reasons: list[str] = []
    checks: dict[str, Any] = {}
    if signal.status not in {"NEW", "PENDING", "ACTIVE"}:
        reasons.append(f"SIGNAL_STATUS_{signal.status}")
    expires_at = signal.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at < now:
        reasons.append("SIGNAL_EXPIRED")
    score = float(signal.signal_score)
    if score < settings.min_signal_score:
        reasons.append("SIGNAL_SCORE_BELOW_THRESHOLD")
    risk_reward = float(signal.risk_reward)
    if risk_reward < settings.min_risk_reward:
        reasons.append("RISK_REWARD_BELOW_THRESHOLD")
    if contract.tier not in {"CORE", "WATCHLIST"}:
        reasons.append("ASSET_OUTSIDE_QUALITY_UNIVERSE")
    if contract.data_quality_score is not None and float(contract.data_quality_score) < 95:
        reasons.append("ASSET_DATA_QUALITY_BELOW_THRESHOLD")
    open_positions, gross_exposure, aggregate_risk = await _portfolio_exposure(session, account.id)
    equity = float(account.equity)
    checks.update(
        {
            "open_positions": open_positions,
            "gross_exposure": gross_exposure,
            "aggregate_risk": aggregate_risk,
            "equity": equity,
        }
    )
    if open_positions >= settings.max_concurrent_positions:
        reasons.append("MAX_CONCURRENT_POSITIONS")
    daily_pnl = await _period_pnl(session, account.id, now.replace(hour=0, minute=0, second=0, microsecond=0))
    weekly_pnl = await _period_pnl(session, account.id, now - timedelta(days=7))
    checks["daily_pnl"] = daily_pnl
    checks["weekly_pnl"] = weekly_pnl
    if daily_pnl <= -abs(equity * settings.max_daily_loss):
        reasons.append("DAILY_LOSS_LIMIT")
    if weekly_pnl <= -abs(equity * settings.max_weekly_loss):
        reasons.append("WEEKLY_LOSS_LIMIT")
    peak_equity = max(float(account.starting_balance), equity)
    drawdown = (peak_equity - equity) / peak_equity if peak_equity else 0
    checks["drawdown"] = drawdown
    if drawdown >= settings.max_drawdown:
        reasons.append("MAX_DRAWDOWN_LIMIT")
    if aggregate_risk + equity * settings.risk_per_trade > equity * settings.max_portfolio_risk:
        reasons.append("PORTFOLIO_RISK_LIMIT")
    entry = (float(signal.entry_low) + float(signal.entry_high)) / 2
    size = position_size(
        direction=signal.direction,
        entry_price=entry,
        stop_price=float(signal.stop_loss),
        equity=equity,
        settings=settings,
        contract=contract,
    )
    if size is None:
        reasons.append("INVALID_POSITION_OR_LIQUIDATION_DISTANCE")
    else:
        if size.liquidation_distance < settings.min_liquidation_distance:
            reasons.append("LIQUIDATION_TOO_CLOSE")
        checks["position"] = size.as_dict()
    if size is not None and size.notional + gross_exposure > equity * settings.max_leverage:
        reasons.append("GROSS_EXPOSURE_LIMIT")
    return RiskDecision(
        approved=not reasons,
        reasons=reasons,
        position=size if not reasons else None,
        checks=checks,
    )


__all__ = [
    "PositionSize",
    "RiskDecision",
    "capture_risk_snapshot",
    "evaluate_signal_risk",
    "position_size",
]


async def capture_risk_snapshot(
    session: AsyncSession,
    account: PaperAccount,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    from titan.db.models import PortfolioRiskSnapshot

    now = now or datetime.now(tz=UTC)
    open_positions, gross, aggregate_risk = await _portfolio_exposure(session, account.id)
    daily = await _period_pnl(session, account.id, now.replace(hour=0, minute=0, second=0, microsecond=0))
    weekly = await _period_pnl(session, account.id, now - timedelta(days=7))
    active_signals = await session.scalar(
        select(func.count()).select_from(Signal).where(Signal.status.in_(["NEW", "PENDING", "ACTIVE"]))
    )
    snapshot = PortfolioRiskSnapshot(
        observed_at=now,
        active_signals=int(active_signals or 0),
        gross_exposure=Decimal(str(gross)),
        net_exposure=Decimal(str(gross)),
        aggregate_risk=Decimal(str(aggregate_risk)),
        daily_pnl=Decimal(str(daily)),
        weekly_pnl=Decimal(str(weekly)),
        max_drawdown=account.max_drawdown,
        details={"open_positions": open_positions, "equity": float(account.equity)},
    )
    session.add(snapshot)
    await session.flush()
    return {
        "observed_at": now.isoformat(),
        "active_signals": int(active_signals or 0),
        "open_positions": open_positions,
        "gross_exposure": gross,
        "aggregate_risk": aggregate_risk,
        "daily_pnl": daily,
        "weekly_pnl": weekly,
        "max_drawdown": float(account.max_drawdown),
    }
