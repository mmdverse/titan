import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any, Literal

import numpy as np
import pandas as pd

from titan.modules.strategies.base import SignalIntent, Strategy


@dataclass(frozen=True, slots=True)
class BacktestConfig:
    starting_balance: float = 10_000.0
    risk_per_trade: float = 0.005
    max_leverage: float = 3.0
    max_position_fraction: float = 0.20
    max_bar_volume_participation: float = 0.01
    min_order_notional: float = 0.0
    quantity_step_size: float = 0.0
    minimum_quantity: float = 0.0
    taker_fee_rate: float = 0.0006
    maker_fee_rate: float = 0.0002
    base_slippage_bps: float = 2.0
    max_slippage_bps: float = 75.0
    maintenance_margin_rate: float = 0.005
    funding_mode: Literal["ACTUAL_REQUIRED", "ASSUMPTION"] = "ACTUAL_REQUIRED"
    assumed_funding_rate_per_8h: float = 0.0001
    tp_fractions: tuple[float, ...] = (0.5, 0.25, 0.25)
    move_stop_to_breakeven_after_tp1: bool = True
    max_holding_bars: int | None = None
    warmup_bars: int = 210

    def validate(self) -> None:
        if not 0 < self.risk_per_trade <= 0.05:
            raise ValueError("risk_per_trade must be in (0, 0.05]")
        if not 1 <= self.max_leverage <= 125:
            raise ValueError("max_leverage must be in [1, 125]")
        if not 0 < self.max_position_fraction <= 1:
            raise ValueError("max_position_fraction must be in (0, 1]")
        if not 0 < self.max_bar_volume_participation <= 1:
            raise ValueError("max_bar_volume_participation must be in (0, 1]")
        if self.min_order_notional < 0 or self.quantity_step_size < 0 or self.minimum_quantity < 0:
            raise ValueError("contract quantity and notional limits cannot be negative")
        if self.taker_fee_rate < 0 or self.maker_fee_rate < 0 or self.base_slippage_bps < 0:
            raise ValueError("fees and slippage cannot be negative")
        if not self.tp_fractions or any(value <= 0 for value in self.tp_fractions):
            raise ValueError("tp_fractions must contain positive values")
        if sum(self.tp_fractions) > 1.000001:
            raise ValueError("tp_fractions cannot exceed 1")


@dataclass(slots=True)
class _Position:
    direction: str
    entry_index: int
    entry_time: datetime
    entry_price: float
    quantity: float
    remaining: float
    leverage: float
    stop_price: float
    targets: list[float]
    target_index: int
    initial_risk: float
    fees: float
    slippage_cost: float
    funding_cost: float
    gross_pnl: float
    partials: list[dict[str, Any]]
    entry_reason: dict[str, Any]


@dataclass(frozen=True, slots=True)
class TradeResult:
    direction: str
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    quantity: float
    leverage: float
    gross_pnl: float
    fees: float
    slippage_cost: float
    funding_cost: float
    net_pnl: float
    r_multiple: float
    exit_reason: str
    holding_bars: int
    targets_hit: int
    details: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "entry_time": self.entry_time.isoformat(),
            "exit_time": self.exit_time.isoformat(),
        }


@dataclass(slots=True)
class BacktestReport:
    status: str
    direction: str
    strategy: str
    strategy_version: str
    timeframe: str
    data_start: datetime
    data_end: datetime
    data_fingerprint: str
    funding_source: str
    funding_event_count: int
    assumptions: dict[str, Any]
    warnings: list[str]
    metrics: dict[str, Any]
    trades: list[TradeResult]
    equity_curve: list[dict[str, Any]]
    config: dict[str, Any]

    def as_dict(self, *, include_equity_curve: bool = False) -> dict[str, Any]:
        result = {
            "status": self.status,
            "direction": self.direction,
            "strategy": self.strategy,
            "strategy_version": self.strategy_version,
            "timeframe": self.timeframe,
            "data_start": self.data_start.isoformat(),
            "data_end": self.data_end.isoformat(),
            "data_fingerprint": self.data_fingerprint,
            "funding_source": self.funding_source,
            "funding_event_count": self.funding_event_count,
            "assumptions": self.assumptions,
            "warnings": self.warnings,
            "metrics": self.metrics,
            "trades": [trade.as_dict() for trade in self.trades],
            "config": self.config,
        }
        if include_equity_curve:
            result["equity_curve"] = self.equity_curve
        return result


# Fingerprints must not reuse reports created by the former lookahead execution model.
EXECUTION_MODEL_VERSION = "causal-guardrails-v2"


def _known_quote_volume(bar: pd.Series) -> float | None:
    """Quote liquidity observable at the close of a completed, preceding bar."""
    quote = bar.get("quote_volume")
    if quote is not None and np.isfinite(quote) and quote > 0:
        return float(quote)
    volume, close = bar.get("volume"), bar.get("close")
    if volume is None or close is None or not np.isfinite(volume) or not np.isfinite(close):
        return None
    estimated = float(volume) * float(close)
    return estimated if estimated > 0 else None


def _slippage_rate(
    price: float,
    quantity: float,
    known_quote_volume: float | None,
    config: BacktestConfig,
) -> float:
    # No observed past liquidity: exit with the configured worst-case slippage.
    if known_quote_volume is None:
        return config.max_slippage_bps / 10_000
    participation = (quantity * price) / max(known_quote_volume, 1.0)
    impact_bps = min(config.max_slippage_bps, config.base_slippage_bps + participation * 10_000 * 0.1)
    return max(0.0, impact_bps) / 10_000


def _fill_price(raw_price: float, side: str, slippage_rate: float) -> float:
    return raw_price * (1 + slippage_rate) if side == "BUY" else raw_price * (1 - slippage_rate)


def _metrics(
    *,
    starting_balance: float,
    balance: float,
    equity_curve: list[dict[str, Any]],
    trades: list[TradeResult],
    timeframe: str,
    frame: pd.DataFrame,
) -> dict[str, Any]:
    net_pnl = balance - starting_balance
    returns = [trade.net_pnl for trade in trades]
    wins = [value for value in returns if value > 0]
    losses = [value for value in returns if value < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    equity_values = [float(row["equity"]) for row in equity_curve]
    peak = starting_balance
    max_drawdown = 0.0
    for value in equity_values:
        peak = max(peak, value)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - value) / peak)
    bar_returns = pd.Series(equity_values).pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    interval_minutes = {
        "1m": 1,
        "3m": 3,
        "5m": 5,
        "15m": 15,
        "30m": 30,
        "1h": 60,
        "2h": 120,
        "4h": 240,
        "6h": 360,
        "12h": 720,
        "1d": 1440,
    }.get(timeframe, 60)
    periods_per_year = 365 * 24 * 60 / interval_minutes
    sharpe = None
    sortino = None
    if len(bar_returns) >= 20 and float(bar_returns.std(ddof=1)) > 0:
        sharpe = float(bar_returns.mean() / bar_returns.std(ddof=1) * np.sqrt(periods_per_year))
        downside = bar_returns[bar_returns < 0]
        if len(downside) >= 5 and float(downside.std(ddof=1)) > 0:
            sortino = float(bar_returns.mean() / downside.std(ddof=1) * np.sqrt(periods_per_year))
    buy_hold = None
    if len(frame) > 1 and float(frame["close"].iloc[0]) > 0:
        buy_hold = float((frame["close"].iloc[-1] / frame["close"].iloc[0] - 1) * 100)
    return {
        "starting_balance": starting_balance,
        "ending_balance": round(balance, 8),
        "net_pnl": round(net_pnl, 8),
        "return_percent": round(net_pnl / starting_balance * 100, 6),
        "max_drawdown_percent": round(max_drawdown * 100, 6),
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_percent": round(len(wins) / len(trades) * 100, 4) if trades else None,
        "profit_factor": (
            round(gross_profit / gross_loss, 6) if gross_loss > 0 else (999.0 if gross_profit > 0 else None)
        ),
        "expectancy": round(float(np.mean(returns)), 8) if returns else None,
        "average_r": round(float(np.mean([trade.r_multiple for trade in trades])), 6) if trades else None,
        "total_fees": round(sum(trade.fees for trade in trades), 8),
        "total_slippage": round(sum(trade.slippage_cost for trade in trades), 8),
        "total_funding": round(sum(trade.funding_cost for trade in trades), 8),
        "sharpe": round(sharpe, 6) if sharpe is not None and np.isfinite(sharpe) else None,
        "sortino": round(sortino, 6) if sortino is not None and np.isfinite(sortino) else None,
        "buy_and_hold_return_percent": round(buy_hold, 6) if buy_hold is not None else None,
        "exposure_percent": round(
            sum(1 for row in equity_curve if row.get("position_open")) / max(1, len(equity_curve)) * 100, 4
        ),
    }


def _fingerprint(
    frame: pd.DataFrame,
    strategy: Strategy,
    direction: str,
    timeframe: str,
    config: BacktestConfig,
    funding_events: list[tuple[datetime, float]],
    context_by_index: dict[int, dict[str, Any]] | None = None,
) -> str:
    digest = hashlib.sha256()
    digest.update(pd.util.hash_pandas_object(frame, index=True).values.tobytes())
    digest.update(
        json.dumps(
            {
                "strategy": strategy.metadata.name,
                "version": strategy.metadata.version,
                "execution_model": EXECUTION_MODEL_VERSION,
                "parameters": strategy.parameters,
                "direction": direction,
                "timeframe": timeframe,
                "config": asdict(config),
                "funding_events": [(value[0].isoformat(), value[1]) for value in funding_events],
                "context_by_index": context_by_index or {},
            },
            sort_keys=True,
            default=str,
        ).encode()
    )
    return digest.hexdigest()


class BacktestEngine:
    def __init__(self, config: BacktestConfig | None = None):
        self.config = config or BacktestConfig()
        self.config.validate()

    def run(
        self,
        frame: pd.DataFrame,
        strategy: Strategy,
        *,
        direction: str,
        timeframe: str,
        funding_events: list[tuple[datetime, float]] | None = None,
        context_by_index: dict[int, dict[str, Any]] | None = None,
    ) -> BacktestReport:
        if direction not in {"LONG", "SHORT"}:
            raise ValueError("direction must be LONG or SHORT")
        if len(frame) < self.config.warmup_bars + 5:
            raise ValueError("insufficient bars for configured warmup")
        if not frame.index.is_monotonic_increasing or not frame.index.is_unique:
            raise ValueError("backtest frame must have a unique increasing time index")
        if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None:
            raise ValueError("backtest requires a timezone-aware DatetimeIndex")
        intervals = {
            "1m": 1,
            "3m": 3,
            "5m": 5,
            "15m": 15,
            "30m": 30,
            "1h": 60,
            "2h": 120,
            "4h": 240,
            "6h": 360,
            "12h": 720,
            "1d": 1440,
        }
        if timeframe not in intervals:
            raise ValueError("unsupported backtest timeframe")
        expected = timedelta(minutes=intervals[timeframe])
        if any(delta != expected for delta in frame.index.to_series().diff().iloc[1:]):
            raise ValueError("missing or irregular candles in backtest frame")
        if "is_closed" in frame and not frame["is_closed"].eq(True).all():  # noqa: E712
            raise ValueError("backtest frame contains unclosed candles")
        required = ["open", "high", "low", "close", "volume"]
        if not set(required).issubset(frame.columns):
            raise ValueError("missing required OHLCV columns")
        values = frame[required].apply(pd.to_numeric, errors="coerce")
        if (
            not np.isfinite(values.to_numpy()).all()
            or (values[["open", "high", "low", "close"]] <= 0).any().any()
            or (values["volume"] < 0).any()
        ):
            raise ValueError("invalid OHLCV values")
        if (
            (values["high"] < values[["open", "close", "low"]].max(axis=1))
            | (values["low"] > values[["open", "close", "high"]].min(axis=1))
        ).any():
            raise ValueError("inconsistent OHLC candle")
        funding_events = sorted(funding_events or [], key=lambda item: item[0])
        if self.config.funding_mode == "ACTUAL_REQUIRED":
            in_range = [event for event in funding_events if frame.index[0] <= event[0] <= frame.index[-1]]
            if not in_range:
                raise ValueError("actual funding history is required for this backtest")
            funding_source = "TOOBIT_ACTUAL"
            funding_event_count = len(in_range)
        else:
            funding_source = "ASSUMED_CONSTANT_8H"
            funding_event_count = 0
        prepared = strategy.prepare(frame)
        config = self.config
        balance = config.starting_balance
        position: _Position | None = None
        pending: SignalIntent | None = None
        trades: list[TradeResult] = []
        equity_curve: list[dict[str, Any]] = []
        warnings: list[str] = [
            "Research only: funding coverage, intrabar event ordering, mark-price liquidation, "
            "spread, latency, partial fills and feature causality are not fully verified."
        ]
        funding_cursor = 0

        def close_quantity(
            current: _Position,
            bar: pd.Series,
            raw_price: float,
            quantity: float,
            reason: str,
            timestamp: datetime,
            bar_index: int,
        ) -> None:
            nonlocal balance
            exit_side = "SELL" if current.direction == "LONG" else "BUY"
            known_volume = _known_quote_volume(frame.iloc[bar_index - 1]) if bar_index > 0 else None
            slippage_rate = _slippage_rate(raw_price, quantity, known_volume, config)
            fill = _fill_price(raw_price, exit_side, slippage_rate)
            gross = (
                (fill - current.entry_price) * quantity
                if current.direction == "LONG"
                else (current.entry_price - fill) * quantity
            )
            fee = fill * quantity * config.taker_fee_rate
            slippage_cost = abs(fill - raw_price) * quantity
            balance += gross - fee
            current.gross_pnl += gross
            current.fees += fee
            current.slippage_cost += slippage_cost
            current.remaining -= quantity
            current.partials.append(
                {
                    "time": timestamp.isoformat(),
                    "reason": reason,
                    "quantity": quantity,
                    "price": fill,
                    "gross_pnl": gross,
                    "fee": fee,
                }
            )
            current.target_index += int(reason.startswith("TP"))
            if reason == "TP1" and config.move_stop_to_breakeven_after_tp1:
                current.stop_price = current.entry_price
            if current.remaining <= max(1e-12, current.quantity * 1e-9):
                current.remaining = 0.0
                net = current.gross_pnl - current.fees - current.funding_cost
                exit_price = (
                    sum(float(item["price"]) * float(item["quantity"]) for item in current.partials)
                    / current.quantity
                )
                trades.append(
                    TradeResult(
                        direction=current.direction,
                        entry_time=current.entry_time,
                        exit_time=timestamp,
                        entry_price=current.entry_price,
                        exit_price=exit_price,
                        quantity=current.quantity,
                        leverage=current.leverage,
                        gross_pnl=current.gross_pnl,
                        fees=current.fees,
                        slippage_cost=current.slippage_cost,
                        funding_cost=current.funding_cost,
                        net_pnl=net,
                        r_multiple=net / current.initial_risk if current.initial_risk > 0 else 0.0,
                        exit_reason=reason,
                        holding_bars=bar_index - current.entry_index,
                        targets_hit=current.target_index,
                        details={
                            "entry_reason": current.entry_reason,
                            "partial_exits": current.partials,
                            "funding_source": funding_source,
                        },
                    )
                )

        for index in range(len(frame)):
            bar = frame.iloc[index]
            timestamp = frame.index[index].to_pydatetime()
            if pending is not None and position is None:
                entry_reference = float(bar["open"])
                if pending.stop_distance <= 0 or entry_reference <= 0:
                    pending = None
                else:
                    risk_amount = balance * config.risk_per_trade
                    quantity = risk_amount / pending.stop_distance
                    max_notional = balance * config.max_leverage * config.max_position_fraction
                    quantity = min(quantity, max_notional / entry_reference)
                    # The entry bar has not finished at its open. Its full volume is future data.
                    known_volume = _known_quote_volume(frame.iloc[index - 1]) if index > 0 else None
                    if known_volume is None:
                        warnings.append(
                            f"Trade at {timestamp.isoformat()} rejected: prior liquidity unavailable"
                        )
                        quantity = 0.0
                    else:
                        max_liquid_notional = known_volume * config.max_bar_volume_participation
                        quantity = min(quantity, max_liquid_notional / entry_reference)
                    if config.quantity_step_size > 0:
                        step = Decimal(str(config.quantity_step_size))
                        quantity = float(
                            (Decimal(str(quantity)) / step).to_integral_value(rounding=ROUND_DOWN) * step
                        )
                    if quantity < config.minimum_quantity:
                        warnings.append(
                            f"Trade at {timestamp.isoformat()} rejected: quantity falls below "
                            "contract minimum"
                        )
                        quantity = 0.0
                    if quantity > 0 and quantity * entry_reference < config.min_order_notional:
                        warnings.append(
                            f"Trade at {timestamp.isoformat()} rejected: order falls below "
                            "contract minimum notional"
                        )
                        quantity = 0.0
                    if quantity > 0:
                        entry_side = "BUY" if direction == "LONG" else "SELL"
                        slippage_rate = _slippage_rate(entry_reference, quantity, known_volume, config)
                        entry_price = _fill_price(entry_reference, entry_side, slippage_rate)
                        stop_price = (
                            entry_price - pending.stop_distance
                            if direction == "LONG"
                            else entry_price + pending.stop_distance
                        )
                        liquidation_price = (
                            entry_price * (1 - 1 / config.max_leverage + config.maintenance_margin_rate)
                            if direction == "LONG"
                            else entry_price * (1 + 1 / config.max_leverage - config.maintenance_margin_rate)
                        )
                        unsafe = (direction == "LONG" and stop_price <= liquidation_price) or (
                            direction == "SHORT" and stop_price >= liquidation_price
                        )
                        if unsafe:
                            warnings.append(
                                "Trade at "
                                f"{timestamp.isoformat()} rejected: stop lies beyond "
                                "estimated liquidation"
                            )
                        else:
                            entry_fee = entry_price * quantity * config.taker_fee_rate
                            balance -= entry_fee
                            targets = [
                                entry_price + pending.stop_distance * multiple
                                if direction == "LONG"
                                else entry_price - pending.stop_distance * multiple
                                for multiple in pending.target_r_multiples
                            ]
                            position = _Position(
                                direction=direction,
                                entry_index=index,
                                entry_time=timestamp,
                                entry_price=entry_price,
                                quantity=quantity,
                                remaining=quantity,
                                leverage=config.max_leverage,
                                stop_price=stop_price,
                                targets=targets,
                                target_index=0,
                                initial_risk=quantity * pending.stop_distance,
                                fees=entry_fee,
                                slippage_cost=abs(entry_price - entry_reference) * quantity,
                                funding_cost=0.0,
                                gross_pnl=0.0,
                                partials=[],
                                entry_reason=pending.reasons,
                            )
                    pending = None

            if position is not None:
                if index > 0:
                    bar_duration = frame.index[index] - frame.index[index - 1]
                else:
                    bar_duration = frame.index[min(1, len(frame) - 1)] - frame.index[0]
                bar_end = timestamp + bar_duration.to_pytimedelta()
                # Funding is applied only at actual exchange events, or explicitly assumed 8h
                # boundaries in ASSUMPTION mode. Multi-hour bars process every contained event.
                if config.funding_mode == "ACTUAL_REQUIRED":
                    while (
                        funding_cursor < len(funding_events) and funding_events[funding_cursor][0] < timestamp
                    ):
                        funding_cursor += 1
                    event_index = funding_cursor
                    while event_index < len(funding_events):
                        event_time, rate = funding_events[event_index]
                        if not (timestamp <= event_time < bar_end):
                            break
                        notional = position.remaining * float(bar["close"])
                        cashflow = -notional * rate if direction == "LONG" else notional * rate
                        balance += cashflow
                        position.funding_cost -= cashflow
                        event_index += 1
                    funding_cursor = max(funding_cursor, event_index)
                else:
                    funding_time = timestamp.replace(
                        hour=(timestamp.hour // 8) * 8, minute=0, second=0, microsecond=0
                    )
                    while funding_time < bar_end:
                        if funding_time >= timestamp:
                            notional = position.remaining * float(bar["close"])
                            cashflow = (
                                -notional * config.assumed_funding_rate_per_8h
                                if direction == "LONG"
                                else notional * config.assumed_funding_rate_per_8h
                            )
                            balance += cashflow
                            position.funding_cost -= cashflow
                        funding_time += timedelta(hours=8)

                stop_hit = (
                    float(bar["low"]) <= position.stop_price
                    if direction == "LONG"
                    else float(bar["high"]) >= position.stop_price
                )
                target_price = (
                    position.targets[position.target_index]
                    if position.target_index < len(position.targets)
                    else None
                )
                target_hit = target_price is not None and (
                    float(bar["high"]) >= target_price
                    if direction == "LONG"
                    else float(bar["low"]) <= target_price
                )
                if stop_hit and target_hit:
                    warnings.append(
                        f"Ambiguous SL/TP ordering at {timestamp.isoformat()}: stop processed first"
                    )
                if stop_hit:
                    raw_stop = position.stop_price
                    if direction == "LONG" and float(bar["open"]) < raw_stop:
                        raw_stop = float(bar["open"])
                    elif direction == "SHORT" and float(bar["open"]) > raw_stop:
                        raw_stop = float(bar["open"])
                    close_quantity(
                        position,
                        bar,
                        raw_stop,
                        position.remaining,
                        "STOP_LOSS",
                        timestamp,
                        index,
                    )
                    position = None
                elif target_hit and target_price is not None:
                    fraction_index = min(position.target_index, len(config.tp_fractions) - 1)
                    fraction = config.tp_fractions[fraction_index]
                    quantity = min(position.remaining, position.quantity * fraction)
                    if position.target_index == len(position.targets) - 1:
                        quantity = position.remaining
                    reason = f"TP{position.target_index + 1}"
                    close_quantity(position, bar, target_price, quantity, reason, timestamp, index)
                    if position.remaining <= 0:
                        position = None
                elif (
                    config.max_holding_bars is not None
                    and index - position.entry_index >= config.max_holding_bars
                ):
                    close_quantity(
                        position,
                        bar,
                        float(bar["close"]),
                        position.remaining,
                        "MAX_HOLDING",
                        timestamp,
                        index,
                    )
                    position = None

            unrealized = 0.0
            if position is not None:
                unrealized = (
                    (float(bar["close"]) - position.entry_price) * position.remaining
                    if direction == "LONG"
                    else (position.entry_price - float(bar["close"])) * position.remaining
                )
            equity_curve.append(
                {
                    "time": timestamp.isoformat(),
                    "equity": balance + unrealized,
                    "balance": balance,
                    "position_open": position is not None,
                }
            )

            if (
                position is None
                and pending is None
                and index >= config.warmup_bars
                and index < len(frame) - 1
            ):
                context = context_by_index.get(index) if context_by_index else None
                pending = strategy.generate(prepared.iloc[: index + 1], index, direction, context)

        if position is not None:
            last_bar = frame.iloc[-1]
            timestamp = frame.index[-1].to_pydatetime()
            close_quantity(
                position,
                last_bar,
                float(last_bar["close"]),
                position.remaining,
                "END_OF_DATA",
                timestamp,
                len(frame) - 1,
            )
            position = None
            # The final mark-to-market row predates the forced closing fee and impact.
            equity_curve[-1].update(equity=balance, balance=balance, position_open=False)

        metrics = _metrics(
            starting_balance=config.starting_balance,
            balance=balance,
            equity_curve=equity_curve,
            trades=trades,
            timeframe=timeframe,
            frame=frame,
        )
        assumptions = {
            "entry": "next_bar_open_after_signal_close",
            "intrabar_ambiguity": "STOP_FIRST",
            "fees": "configurable_taker_fee_on_entry_and_exit",
            "slippage": "base_bps_plus_participation_impact_using_previous_completed_bar",
            "execution_model_version": EXECUTION_MODEL_VERSION,
            "liquidity": {
                "max_bar_quote_volume_participation": config.max_bar_volume_participation,
                "volume_source": "previous_completed_bar_quote_volume_or_base_volume_times_close",
                "min_order_notional": config.min_order_notional,
                "quantity_step_size": config.quantity_step_size,
                "minimum_quantity": config.minimum_quantity,
            },
            "funding": funding_source,
            "position_sizing": "fractional_equity_risk_by_stop_distance",
            "liquidation": "isolated_margin_estimate_with_maintenance_margin",
        }
        return BacktestReport(
            status="COMPLETED",
            direction=direction,
            strategy=strategy.metadata.name,
            strategy_version=strategy.metadata.version,
            timeframe=timeframe,
            data_start=frame.index[0].to_pydatetime(),
            data_end=frame.index[-1].to_pydatetime(),
            data_fingerprint=_fingerprint(
                frame, strategy, direction, timeframe, config, funding_events, context_by_index
            ),
            funding_source=funding_source,
            funding_event_count=funding_event_count,
            assumptions=assumptions,
            warnings=warnings,
            metrics=metrics,
            trades=trades,
            equity_curve=equity_curve,
            config=asdict(config),
        )


def run_backtest(
    frame: pd.DataFrame,
    strategy: Strategy,
    *,
    direction: str,
    timeframe: str,
    config: BacktestConfig | None = None,
    funding_events: list[tuple[datetime, float]] | None = None,
    context_by_index: dict[int, dict[str, Any]] | None = None,
) -> BacktestReport:
    return BacktestEngine(config).run(
        frame,
        strategy,
        direction=direction,
        timeframe=timeframe,
        funding_events=funding_events,
        context_by_index=context_by_index,
    )


__all__ = [
    "BacktestConfig",
    "BacktestEngine",
    "BacktestReport",
    "TradeResult",
    "run_backtest",
]
