from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.core.config import Settings
from titan.db.models import (
    Contract,
    FundingHistory,
    MarketCandle,
    MarketTicker,
    PaperAccount,
    PaperTrade,
    Signal,
    SignalEvent,
    SignalPerformance,
)
from titan.modules.risk.manager import evaluate_signal_risk


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


async def get_or_create_account(
    session: AsyncSession, settings: Settings, name: str = "default"
) -> PaperAccount:
    account = await session.scalar(select(PaperAccount).where(PaperAccount.name == name))
    if account is None:
        balance = Decimal(str(settings.paper_starting_balance))
        account = PaperAccount(
            name=name,
            currency="USDT",
            starting_balance=balance,
            balance=balance,
            equity=balance,
            realized_pnl=Decimal(0),
            max_drawdown=Decimal(0),
            is_active=True,
        )
        session.add(account)
        await session.flush()
    return account


async def _latest_ticker(session: AsyncSession, contract_id: int) -> MarketTicker | None:
    return await session.scalar(
        select(MarketTicker)
        .where(MarketTicker.contract_id == contract_id)
        .order_by(MarketTicker.observed_at.desc())
        .limit(1)
    )


async def _add_event(
    session: AsyncSession,
    signal_id: str,
    event_type: str,
    event_time: datetime,
    *,
    price: float | None = None,
    quantity_fraction: float | None = None,
    realized_pnl: float | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    session.add(
        SignalEvent(
            signal_id=signal_id,
            event_type=event_type,
            event_time=event_time,
            price=Decimal(str(price)) if price is not None else None,
            quantity_fraction=Decimal(str(quantity_fraction)) if quantity_fraction is not None else None,
            realized_pnl=Decimal(str(realized_pnl)) if realized_pnl is not None else None,
            details=details or {},
        )
    )


async def execute_signal(
    session: AsyncSession,
    settings: Settings,
    account: PaperAccount,
    signal: Signal,
    contract: Contract,
    *,
    now: datetime | None = None,
    slippage_bps: float = 2.0,
) -> dict[str, Any]:
    now = now or datetime.now(tz=UTC)
    decision = await evaluate_signal_risk(session, settings, account, signal, contract, now=now)
    signal.risk_details = {**signal.risk_details, "risk_decision": decision.as_dict()}
    if not decision.approved or decision.position is None:
        signal.status = "REJECTED"
        signal.closed_at = now
        await _add_event(
            session,
            signal.id,
            "RISK_REJECTED",
            now,
            details={"reasons": decision.reasons},
        )
        return {"status": "REJECTED", "signal_id": signal.id, "reasons": decision.reasons}
    ticker = await _latest_ticker(session, contract.id)
    reference = (
        float(ticker.last_price)
        if ticker is not None and ticker.last_price is not None
        else (float(signal.entry_low) + float(signal.entry_high)) / 2
    )
    if reference <= 0:
        signal.status = "REJECTED"
        signal.closed_at = now
        return {"status": "REJECTED", "signal_id": signal.id, "reasons": ["NO_VALID_PRICE"]}
    direction = signal.direction
    entry_price = (
        reference * (1 + slippage_bps / 10_000)
        if direction == "LONG"
        else reference * (1 - slippage_bps / 10_000)
    )
    position = decision.position
    entry_notional = position.quantity * entry_price
    entry_fee = entry_notional * settings.default_taker_fee_rate
    slippage_cost = abs(entry_price - reference) * position.quantity
    trade = PaperTrade(
        account_id=account.id,
        signal_id=signal.id,
        contract_id=contract.id,
        direction=direction,
        status="OPEN",
        entry_time=now,
        entry_price=Decimal(str(entry_price)),
        quantity=Decimal(str(position.quantity)),
        leverage=Decimal(str(position.leverage)),
        stop_loss=signal.stop_loss,
        take_profits=[
            {"price": float(signal.tp1), "fraction": 0.5, "hit": False},
            *([{"price": float(signal.tp2), "fraction": 0.25, "hit": False}] if signal.tp2 else []),
            *([{"price": float(signal.tp3), "fraction": 0.25, "hit": False}] if signal.tp3 else []),
        ],
        fees=Decimal(str(entry_fee)),
        slippage_cost=Decimal(str(slippage_cost)),
        funding_cost=Decimal(0),
        net_pnl=Decimal(0),
        details={
            "original_quantity": position.quantity,
            "remaining_quantity": position.quantity,
            "entry_notional": entry_notional,
            "entry_fee": entry_fee,
            "risk_amount": position.risk_amount,
            "liquidation_price": position.liquidation_price,
            "liquidation_distance": position.liquidation_distance,
            "realized_gross": 0.0,
            "exit_fees": 0.0,
            "tp_hits": 0,
            "last_processed_time": None,
        },
    )
    session.add(trade)
    signal.status = "ACTIVE"
    signal.activated_at = now
    await session.flush()
    await _add_event(
        session,
        signal.id,
        "PAPER_OPENED",
        now,
        price=entry_price,
        quantity_fraction=1.0,
        details={"quantity": position.quantity, "leverage": position.leverage},
    )
    return {
        "status": "OPENED",
        "signal_id": signal.id,
        "trade_id": trade.id,
        "entry_price": entry_price,
        "quantity": position.quantity,
        "leverage": position.leverage,
        "risk_amount": position.risk_amount,
    }


def _trade_state(trade: PaperTrade) -> dict[str, Any]:
    return dict(trade.details or {})


def _close_fraction(
    trade: PaperTrade,
    *,
    quantity: float,
    price: float,
    fee_rate: float,
    when: datetime,
    reason: str,
) -> tuple[float, float]:
    direction = trade.direction
    gross = (
        (price - float(trade.entry_price)) * quantity
        if direction == "LONG"
        else (float(trade.entry_price) - price) * quantity
    )
    fee = price * quantity * fee_rate
    state = _trade_state(trade)
    state["realized_gross"] = float(state.get("realized_gross", 0)) + gross
    state["exit_fees"] = float(state.get("exit_fees", 0)) + fee
    state["remaining_quantity"] = max(0.0, float(state.get("remaining_quantity", 0)) - quantity)
    trade.details = state
    trade.quantity = Decimal(str(state["remaining_quantity"]))
    trade.fees = Decimal(str(float(trade.fees) + fee))
    return gross, fee


def _finalize_trade(
    trade: PaperTrade,
    account: PaperAccount,
    *,
    exit_price: float,
    when: datetime,
    reason: str,
) -> dict[str, Any]:
    state = _trade_state(trade)
    gross = float(state.get("realized_gross", 0))
    fees = float(trade.fees)
    slippage = float(trade.slippage_cost)
    funding = float(trade.funding_cost)
    net = gross - fees - slippage - funding
    trade.status = "CLOSED"
    trade.exit_time = when
    trade.exit_price = Decimal(str(exit_price))
    trade.net_pnl = Decimal(str(net))
    trade.details = {**state, "exit_reason": reason}
    account.balance = Decimal(str(float(account.balance) + net))
    account.realized_pnl = Decimal(str(float(account.realized_pnl) + net))
    account.equity = account.balance
    peak = max(float(account.starting_balance), float(account.equity))
    drawdown = (peak - float(account.equity)) / peak if peak else 0
    account.max_drawdown = Decimal(str(max(float(account.max_drawdown), drawdown)))
    return {
        "trade_id": trade.id,
        "status": "CLOSED",
        "reason": reason,
        "net_pnl": net,
        "gross_pnl": gross,
        "fees": fees,
        "funding": funding,
        "r_multiple": net / float(state.get("risk_amount", 1) or 1),
        "holding_seconds": int((when - _aware(trade.entry_time)).total_seconds()),
    }


async def _funding_between(
    session: AsyncSession,
    trade: PaperTrade,
    start: datetime,
    end: datetime,
) -> float:
    rows = (
        await session.scalars(
            select(FundingHistory).where(
                FundingHistory.contract_id == trade.contract_id,
                FundingHistory.funding_time > start,
                FundingHistory.funding_time <= end,
            )
        )
    ).all()
    state = _trade_state(trade)
    remaining = float(state.get("remaining_quantity", trade.quantity))
    if remaining <= 0:
        return 0.0
    total = 0.0
    for row in rows:
        # Settlement notional uses the close price of the interval's last known candle.
        close_price = await session.scalar(
            select(MarketCandle.close)
            .where(
                MarketCandle.contract_id == trade.contract_id,
                MarketCandle.timeframe == "1h",
                MarketCandle.open_time <= row.funding_time,
            )
            .order_by(MarketCandle.open_time.desc())
            .limit(1)
        )
        price = float(close_price) if close_price is not None else float(trade.entry_price)
        notional = remaining * price
        cashflow = -notional * float(row.rate) if trade.direction == "LONG" else notional * float(row.rate)
        total += -cashflow  # positive value is a cost in PaperTrade.funding_cost
    return total


async def update_open_positions(
    session: AsyncSession,
    settings: Settings,
    account: PaperAccount,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    now = now or datetime.now(tz=UTC)
    trades = (
        await session.scalars(
            select(PaperTrade).where(PaperTrade.account_id == account.id, PaperTrade.status == "OPEN")
        )
    ).all()
    events: list[dict[str, Any]] = []
    for trade in trades:
        contract = await session.get(Contract, trade.contract_id)
        symbol = contract.symbol if contract is not None else str(trade.contract_id)
        candles = (
            await session.scalars(
                select(MarketCandle)
                .where(
                    MarketCandle.contract_id == trade.contract_id,
                    MarketCandle.timeframe == "1h",
                    MarketCandle.is_closed.is_(True),
                    MarketCandle.open_time >= _aware(trade.entry_time) - timedelta(hours=1),
                )
                .order_by(MarketCandle.open_time)
                .limit(1000)
            )
        ).all()
        state = _trade_state(trade)
        last_processed = state.get("last_processed_time")
        for candle in candles:
            open_time = _aware(candle.open_time)
            if last_processed is not None and open_time <= datetime.fromisoformat(last_processed):
                continue
            if open_time < _aware(trade.entry_time):
                continue
            high = float(candle.high)
            low = float(candle.low)
            close_time = _aware(candle.close_time)
            funding = await _funding_between(session, trade, open_time - timedelta(hours=1), close_time)
            if funding:
                trade.funding_cost = Decimal(str(float(trade.funding_cost) + funding))
            state = _trade_state(trade)
            remaining = float(state.get("remaining_quantity", trade.quantity))
            if remaining <= 0:
                break
            direction = trade.direction
            stop = float(trade.stop_loss)
            stop_hit = low <= stop if direction == "LONG" else high >= stop
            if stop_hit:
                exit_price = stop * (1 - settings.default_taker_fee_rate * 0)  # price before exit fee
                gross, fee = _close_fraction(
                    trade,
                    quantity=remaining,
                    price=exit_price,
                    fee_rate=settings.default_taker_fee_rate,
                    when=close_time,
                    reason="STOP_LOSS",
                )
                result = _finalize_trade(
                    trade, account, exit_price=exit_price, when=close_time, reason="STOP_LOSS"
                )
                if trade.signal_id:
                    await _add_event(
                        session,
                        trade.signal_id,
                        "STOP_LOSS",
                        close_time,
                        price=exit_price,
                        quantity_fraction=1.0,
                        realized_pnl=gross - fee,
                    )
                    session.add(
                        SignalPerformance(
                            signal_id=trade.signal_id,
                            closed_at=close_time,
                            outcome="LOSS" if result["net_pnl"] < 0 else "BREAKEVEN",
                            gross_pnl=Decimal(str(result["gross_pnl"])),
                            fees=Decimal(str(result["fees"])),
                            slippage_cost=trade.slippage_cost,
                            funding_cost=trade.funding_cost,
                            net_pnl=Decimal(str(result["net_pnl"])),
                            r_multiple=Decimal(str(result["r_multiple"])),
                            roi_percent=Decimal(
                                str(result["net_pnl"] / float(account.starting_balance) * 100)
                            ),
                            holding_seconds=result["holding_seconds"],
                        )
                    )
                if trade.signal_id:
                    signal = await session.get(Signal, trade.signal_id)
                    if signal is not None:
                        signal.status = "STOPPED"
                        signal.closed_at = close_time
                result.update(
                    {
                        "trade_id": trade.id,
                        "signal_id": trade.signal_id,
                        "symbol": symbol,
                        "direction": trade.direction,
                        "event_type": "STOP_LOSS",
                        "final": True,
                    }
                )
                events.append(result)
                break
            targets = list(trade.take_profits or [])
            for target_index, target in enumerate(targets):
                if target.get("hit"):
                    continue
                target_price = float(target["price"])
                target_hit = high >= target_price if direction == "LONG" else low <= target_price
                if not target_hit:
                    continue
                state = _trade_state(trade)
                remaining = float(state.get("remaining_quantity", 0))
                fraction = float(target.get("fraction", 0))
                original = float(state.get("original_quantity", remaining))
                close_quantity = min(remaining, original * fraction)
                if target_index == len(targets) - 1:
                    close_quantity = remaining
                if close_quantity <= 0:
                    continue
                gross, fee = _close_fraction(
                    trade,
                    quantity=close_quantity,
                    price=target_price,
                    fee_rate=settings.default_taker_fee_rate,
                    when=close_time,
                    reason=f"TP{state.get('tp_hits', 0) + 1}",
                )
                target["hit"] = True
                state = _trade_state(trade)
                state["tp_hits"] = int(state.get("tp_hits", 0)) + 1
                trade.take_profits = targets
                trade.details = state
                if trade.signal_id:
                    signal = await session.get(Signal, trade.signal_id)
                    if signal is not None:
                        signal.status = f"TP{state['tp_hits']}_HIT"
                        if state["tp_hits"] >= 3:
                            signal.status = "TP3_HIT"
                            signal.closed_at = close_time
                    await _add_event(
                        session,
                        trade.signal_id,
                        f"TP{state['tp_hits']}",
                        close_time,
                        price=target_price,
                        quantity_fraction=close_quantity / original,
                        realized_pnl=gross - fee,
                    )
                events.append(
                    {
                        "trade_id": trade.id,
                        "signal_id": trade.signal_id,
                        "symbol": symbol,
                        "direction": trade.direction,
                        "event_type": f"TP{state['tp_hits']}",
                        "status": "PARTIAL",
                        "reason": f"TP{state['tp_hits']}",
                        "quantity": close_quantity,
                        "price": target_price,
                        "net_pnl": gross - fee,
                    }
                )
                if state["tp_hits"] == 1:
                    # Move the remaining stop to entry only after the first target is realized.
                    trade.stop_loss = trade.entry_price
                if float(_trade_state(trade).get("remaining_quantity", 0)) <= 1e-12:
                    result = _finalize_trade(
                        trade,
                        account,
                        exit_price=target_price,
                        when=close_time,
                        reason="TAKE_PROFIT",
                    )
                    if events and events[-1].get("event_type") == f"TP{state['tp_hits']}":
                        events[-1].update(
                            {
                                "final": True,
                                "net_pnl_final": result["net_pnl"],
                                "gross_pnl_final": result["gross_pnl"],
                                "fees_final": result["fees"],
                                "funding_final": result["funding"],
                                "r_multiple_final": result["r_multiple"],
                            }
                        )
                    if trade.signal_id:
                        session.add(
                            SignalPerformance(
                                signal_id=trade.signal_id,
                                closed_at=close_time,
                                outcome="WIN",
                                gross_pnl=Decimal(str(result["gross_pnl"])),
                                fees=Decimal(str(result["fees"])),
                                slippage_cost=trade.slippage_cost,
                                funding_cost=trade.funding_cost,
                                net_pnl=Decimal(str(result["net_pnl"])),
                                r_multiple=Decimal(str(result["r_multiple"])),
                                roi_percent=Decimal(
                                    str(result["net_pnl"] / float(account.starting_balance) * 100)
                                ),
                                holding_seconds=result["holding_seconds"],
                            )
                        )
                    events.append(result)
                    break
            if trade.status == "CLOSED":
                break
            state = _trade_state(trade)
            state["last_processed_time"] = open_time.isoformat()
            trade.details = state
        if trade.status == "OPEN":
            ticker = await _latest_ticker(session, trade.contract_id)
            mark_value = ticker.mark_price or ticker.last_price if ticker is not None else None
            mark = float(mark_value) if mark_value is not None else float(trade.entry_price)
            state = _trade_state(trade)
            remaining = float(state.get("remaining_quantity", trade.quantity))
            unrealized = (
                (mark - float(trade.entry_price)) * remaining
                if trade.direction == "LONG"
                else (float(trade.entry_price) - mark) * remaining
            )
            realized_partial = float(state.get("realized_gross", 0)) - float(state.get("exit_fees", 0))
            account.equity = Decimal(str(float(account.balance) + realized_partial + unrealized))
    return events


async def run_paper_cycle(
    database,
    settings: Settings,
    *,
    symbols: list[str] | None = None,
) -> dict[str, Any]:
    opened: list[dict[str, Any]] = []
    outcome_events: list[dict[str, Any]] = []
    async with database.session() as session:
        account = await get_or_create_account(session, settings)
        outcome_events = await update_open_positions(session, settings, account)
        now = datetime.now(tz=UTC)
        expired = (
            await session.scalars(
                select(Signal).where(Signal.status.in_(["NEW", "PENDING"]), Signal.expires_at < now)
            )
        ).all()
        for signal in expired:
            signal.status = "EXPIRED"
            signal.closed_at = now
            contract = await session.get(Contract, signal.contract_id)
            outcome_events.append(
                {
                    "trade_id": 0,
                    "signal_id": signal.id,
                    "symbol": contract.symbol if contract else str(signal.contract_id),
                    "direction": signal.direction,
                    "event_type": "EXPIRED",
                    "price": None,
                }
            )
        signals = (
            await session.scalars(
                select(Signal).where(Signal.status.in_(["NEW", "PENDING"])).order_by(Signal.created_at)
            )
        ).all()
        for signal in signals:
            contract = await session.get(Contract, signal.contract_id)
            if contract is None or (symbols and contract.symbol not in symbols):
                continue
            if not contract.is_crypto or not contract.is_active:
                signal.status = "CANCELLED"
                signal.closed_at = now
                outcome_events.append(
                    {
                        "trade_id": 0,
                        "signal_id": signal.id,
                        "symbol": contract.symbol,
                        "direction": signal.direction,
                        "event_type": "CANCELLED",
                        "price": None,
                    }
                )
                continue
            outcome = await execute_signal(session, settings, account, signal, contract)
            opened.append(outcome)
            if outcome.get("status") == "REJECTED":
                outcome_events.append(
                    {
                        "trade_id": 0,
                        "signal_id": signal.id,
                        "symbol": contract.symbol,
                        "direction": signal.direction,
                        "event_type": "REJECTED",
                        "price": None,
                    }
                )
        await session.flush()
    return {
        "account": account.name,
        "processed": len(opened),
        "results": opened,
        "outcome_events": outcome_events,
    }


__all__ = [
    "execute_signal",
    "get_or_create_account",
    "run_paper_cycle",
    "update_open_positions",
]
