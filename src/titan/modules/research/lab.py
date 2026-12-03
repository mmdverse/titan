"""Persistent, idempotent Strategy Discovery Lab over TITAN's validated backtest engine.

The lab deliberately reuses StrategyDefinition, BacktestRun, BacktestTrade and ValidationResult
rather than inventing a second promotion path. Nothing here can place exchange orders.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from titan.db.models import BacktestRun, Contract, StrategyDefinition
from titan.modules.research.backtest import BacktestConfig, BacktestReport, _fingerprint, run_backtest
from titan.modules.research.service import ensure_strategy_definitions, persist_backtest
from titan.modules.strategies import get_strategy

FOCUS_TIMEFRAMES = ("1m", "3m", "5m", "15m")

# Sources are research priors, not proof that the claimed setup is profitable on Toobit.
RESEARCH_SOURCES: tuple[dict[str, str], ...] = (
    {
        "id": "shen-urquhart-wang-2022",
        "title": "Bitcoin intraday time-series momentum",
        "url": "https://centaur.reading.ac.uk/100181/",
        "use": (
            "Prior for conditional intraday momentum and volume/volatility filters; "
            "market and sampling differ."
        ),
    },
    {
        "id": "wen-et-al-2022",
        "title": "Intraday return predictability: momentum, reversal, or both",
        "url": "https://papers.ssrn.com/sol3/papers.cfm?abstractid=4080253",
        "use": "Motivates regime-separated momentum and reversal tests, not a universal directional rule.",
    },
    {
        "id": "de-nicola-2021",
        "title": "On the Intraday Behavior of Bitcoin",
        "url": "https://ledger.pitt.edu/ojs/ledger/article/download/213/212/1232",
        "use": "Documents intraday dependence/mean-reversion hypotheses; not Toobit perpetual evidence.",
    },
    {
        "id": "perpetual-futures-2022",
        "title": "Fundamentals of Perpetual Futures",
        "url": "https://arxiv.org/html/2212.06888v7",
        "use": "Funding/basis mechanics and the need to cost funding and venue liquidity.",
    },
    {
        "id": "deflated-sharpe-2014",
        "title": "The Deflated Sharpe Ratio",
        "url": "https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf",
        "use": (
            "Multiple-testing and non-normality correction; all attempted variants must remain in the ledger."
        ),
    },
    {
        "id": "pbo-2017",
        "title": "The Probability of Backtest Overfitting",
        "url": "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2326253",
        "use": "CSCV/PBO methodology for checking selection instability after adequate trial history exists.",
    },
    {
        "id": "microstructure-ofi-2026",
        "title": "Explainable Patterns in Cryptocurrency Microstructure",
        "url": "https://arxiv.org/abs/2602.00776",
        "use": (
            "Order-flow imbalance and spread hypotheses; reported results are another venue, "
            "not Toobit proof."
        ),
    },
    {
        "id": "liquidation-cascade-2026",
        "title": "Where does the criticality live? Liquidation cascades across crypto perpetuals",
        "url": "https://arxiv.org/abs/2607.27070",
        "use": (
            "Caution that OI and flow are proxies when actual intraday liquidation events are unavailable."
        ),
    },
    {
        "id": "freqtrade-lookahead",
        "title": "Freqtrade strategy customization and lookahead analysis",
        "url": "https://www.freqtrade.io/en/stable/strategy-customization/",
        "use": "Causal closed-candle discipline, startup warmup, and explicit lookahead tests.",
    },
    {
        "id": "smc-open-source",
        "title": "joshyattridge/smart-money-concepts",
        "url": "https://github.com/joshyattridge/smart-money-concepts",
        "use": (
            "SMC/FVG/BOS/OB definitions; pivot definitions need confirmation delay to avoid future leakage."
        ),
    },
    {
        "id": "crypto-order-flow-open-source",
        "title": "CarlosDsuarez/order-flow-system",
        "url": "https://github.com/CarlosDsuarez/order-flow-system",
        "use": "OFI/CVD/orderbook feature design; deeper book/trade data exceeds current historical sample.",
    },
    {
        "id": "microstructure-costs-open-source",
        "title": "Microstructure predictability vs executable alpha",
        "url": "https://github.com/AMIRMAHMOUDINIA/microstructure-signals-vs-executable-alpha",
        "use": "A useful distinction between predictable returns and cost-surviving executable edge.",
    },
    {
        "id": "toobit-market-data",
        "title": "Toobit USDT-M market data API",
        "url": "https://api-docs.toobit.com/api/usdt-m-market-data",
        "use": (
            "Exchange OHLCV, funding, order-book and market-data constraints; "
            "actual historical coverage varies."
        ),
    },
    {
        "id": "toobit-fees",
        "title": "Toobit fee schedule",
        "url": "https://www.toobit.com/en-US/support/fee-rate",
        "use": (
            "Published futures maker/taker fees vary by VIP tier; tests must use the account's actual tier."
        ),
    },
    {
        "id": "tradingview-ict-open-script",
        "title": "ICT 2022 Model – Liquidity Sweep, MSS & FVG Entry",
        "url": "https://www.tradingview.com/script/Doc312Ae-ICT-2022-Model-Liquidity-Sweep-MSS-FVG-Entry/",
        "use": (
            "Practitioner hypothesis and example rules; its author reports no "
            "reliable mechanical edge in their sample."
        ),
    },
    {
        "id": "tradingview-sweep-structure",
        "title": "ICT Liquidity Sweep & Structure [JOAT]",
        "url": "https://www.tradingview.com/script/hhAt4Q6Z-ICT-Liquidity-Sweep-Structure-JOAT/",
        "use": "Practitioner implementation of confirmed swing, sweep, structure-shift and FVG ideas.",
    },
)

# Pre-registered families already implemented in TITAN, plus explicitly named combinations.
# A combination is a testable hypothesis, not an assertion of alpha.
STRATEGY_SOURCE_REFERENCES: dict[str, str] = {
    "trend_pullback": "https://centaur.reading.ac.uk/100181/",
    "donchian_breakout": "https://centaur.reading.ac.uk/100181/",
    "rsi_mean_reversion": "https://ledger.pitt.edu/ojs/ledger/article/download/213/212/1232",
    "price_action_reversal": "https://www.tradingview.com/script/hhAt4Q6Z-ICT-Liquidity-Sweep-Structure-JOAT/",
    "rsi_divergence": "https://ledger.pitt.edu/ojs/ledger/article/download/213/212/1232",
    "volume_expansion": "https://centaur.reading.ac.uk/100181/",
    "trend_following": "https://centaur.reading.ac.uk/100181/",
    "momentum_macd": "https://centaur.reading.ac.uk/100181/",
    "zscore_mean_reversion": "https://ledger.pitt.edu/ojs/ledger/article/download/213/212/1232",
    "range_breakout_volume": "https://centaur.reading.ac.uk/100181/",
    "breakout_pullback": "https://www.tradingview.com/script/Doc312Ae-ICT-2022-Model-Liquidity-Sweep-MSS-FVG-Entry/",
    "market_structure_shift": "https://www.tradingview.com/script/hhAt4Q6Z-ICT-Liquidity-Sweep-Structure-JOAT/",
    "vwap_reclaim": "https://arxiv.org/html/2602.00776",
    "volatility_compression": "https://arxiv.org/html/2602.00776",
    "hybrid_confluence": "https://centaur.reading.ac.uk/100181/",
    "order_flow_imbalance_proxy": "https://arxiv.org/html/2602.00776",
    "taker_flow_momentum": "https://arxiv.org/html/2602.00776",
    "sweep_reclaim_taker_flow": "https://www.tradingview.com/script/hhAt4Q6Z-ICT-Liquidity-Sweep-Structure-JOAT/",
    "futures_liquidation_proxy": "https://arxiv.org/html/2607.27070",
}

DISCOVERY_SET: tuple[dict[str, Any], ...] = (
    {
        "strategy": "trend_pullback",
        "hypothesis": "EMA-aligned trend pullback with RSI/ADX gate and ATR-defined risk.",
    },
    {
        "strategy": "donchian_breakout",
        "hypothesis": "Prior-channel breakout with relative-volume confirmation.",
    },
    {
        "strategy": "rsi_mean_reversion",
        "hypothesis": "Bollinger re-entry with RSI extreme and ADX range filter.",
    },
    {
        "strategy": "trend_following",
        "hypothesis": "HTF-compatible trend continuation; ADX and prior range gate.",
    },
    {
        "strategy": "momentum_macd",
        "hypothesis": "Momentum continuation; test separately by direction and volatility regime.",
    },
    {
        "strategy": "zscore_mean_reversion",
        "hypothesis": "Range-only fade; require ADX cap and rejection close.",
    },
    {"strategy": "range_breakout_volume", "hypothesis": "Range expansion with relative volume confirmation."},
    {"strategy": "breakout_pullback", "hypothesis": "Breakout retest; avoids buying the initial extension."},
    {
        "strategy": "market_structure_shift",
        "hypothesis": "Confirmed swing break; pivots are delayed until confirmation.",
    },
    {
        "strategy": "price_action_reversal",
        "hypothesis": "Wick rejection or engulfing at prior-range extremes, confirmed on bar close.",
    },
    {
        "strategy": "rsi_divergence",
        "hypothesis": "Regular/hidden RSI divergence at right-bar-confirmed pivots.",
    },
    {
        "strategy": "volume_expansion",
        "hypothesis": "Relative-volume expansion with OBV confirmation.",
    },
    {
        "strategy": "vwap_reclaim",
        "hypothesis": "VWAP reclaim/loss plus RSI context; rolling VWAP proxy, not anchored VWAP.",
    },
    {
        "strategy": "volatility_compression",
        "hypothesis": "Compression followed by expansion; directional confirmation required.",
    },
    {
        "strategy": "hybrid_confluence",
        "hypothesis": "Trend + pullback + RSI + volume confluence; intentionally low signal rate.",
    },
    {
        "strategy": "order_flow_imbalance_proxy",
        "hypothesis": "OHLCV close-location delta proxy only; not true aggressor-side CVD.",
    },
    {
        "strategy": "taker_flow_momentum",
        "hypothesis": "Causal five-bar Toobit taker imbalance aligned with EMA and rolling VWAP.",
    },
    {
        "strategy": "sweep_reclaim_taker_flow",
        "hypothesis": (
            "Prior 20-bar sweep/reclaim plus observed taker delta and relative volume; "
            "no FVG/order-block claim."
        ),
    },
    {
        "strategy": "futures_liquidation_proxy",
        "hypothesis": "Wick/volume sweep proxy only; no liquidation feed is inferred.",
    },
)


def attach_higher_timeframe_bias(
    frame: pd.DataFrame, hourly: pd.DataFrame, base_timeframe: str
) -> pd.DataFrame:
    """Attach the last fully closed 1h EMA regime to each lower-timeframe bar without lookahead."""
    intervals = {"1m": 1, "3m": 3, "5m": 5, "15m": 15}
    if base_timeframe not in intervals:
        raise ValueError("higher-timeframe context supports only 1m/3m/5m/15m execution bars")
    if frame.empty or hourly.empty:
        raise ValueError("both execution and 1h context candles are required")
    if not frame.index.is_monotonic_increasing or not hourly.index.is_monotonic_increasing:
        raise ValueError("execution and context candles must be ordered")
    context = hourly[["close"]].copy()
    context["ema20"] = context["close"].ewm(span=20, adjust=False, min_periods=20).mean()
    context["ema50"] = context["close"].ewm(span=50, adjust=False, min_periods=50).mean()
    context["known_at"] = context.index + timedelta(hours=1)
    context["htf_bias"] = 0
    context.loc[(context["close"] > context["ema20"]) & (context["ema20"] > context["ema50"]), "htf_bias"] = 1
    context.loc[
        (context["close"] < context["ema20"]) & (context["ema20"] < context["ema50"]), "htf_bias"
    ] = -1
    left = pd.DataFrame(
        {"signal_time": frame.index + timedelta(minutes=intervals[base_timeframe])},
        index=frame.index,
    ).reset_index(names="bar_time")
    right = context[["known_at", "htf_bias"]].reset_index(drop=True).sort_values("known_at")
    aligned = pd.merge_asof(
        left.sort_values("signal_time"),
        right,
        left_on="signal_time",
        right_on="known_at",
        direction="backward",
    ).set_index("bar_time")
    stale = aligned["signal_time"] - aligned["known_at"] > timedelta(hours=2)
    aligned.loc[stale, "htf_bias"] = pd.NA
    result = frame.copy()
    result["htf_bias"] = aligned["htf_bias"].reindex(result.index).astype("Float64")
    return result


def validate_lab_contract(contract: Contract) -> None:
    """Keep research restricted to crypto futures; equity/index-linked contracts are excluded."""
    if not contract.is_crypto or contract.asset_class != "CRYPTO":
        raise ValueError("Strategy Discovery Lab accepts crypto contracts only")
    if contract.contract_type not in {"PERPETUAL", "SWAP", "PERP"}:
        raise ValueError("Strategy Discovery Lab accepts perpetual futures only")
    if contract.trading_status != "TRADING" or not contract.is_active:
        raise ValueError("inactive or non-trading contracts cannot enter a new experiment")


async def register_lab_catalog(session: AsyncSession) -> dict[str, StrategyDefinition]:
    """Register/version strategies and attach a public hypothesis source to each definition."""
    definitions = await ensure_strategy_definitions(session)
    for name, definition in definitions.items():
        source = STRATEGY_SOURCE_REFERENCES.get(name)
        if source and not definition.source_reference:
            definition.source_reference = source
    await session.flush()
    return definitions


async def run_trial_once(
    session: AsyncSession,
    *,
    strategy_definition: StrategyDefinition,
    contract: Contract,
    frame: pd.DataFrame,
    direction: str,
    timeframe: str,
    funding_events: list[tuple[datetime, float]],
    config: BacktestConfig | None = None,
) -> tuple[BacktestRun, bool]:
    """Run a fully specified trial once; return (persisted run, was_new).

    The fingerprint includes exact candles, parameters, costs and funding observations. Replaying
    the same trial returns its existing run instead of creating a duplicate ledger entry.
    """
    validate_lab_contract(contract)
    if timeframe not in FOCUS_TIMEFRAMES:
        raise ValueError(f"unsupported lab execution timeframe: {timeframe}")
    if direction not in {"LONG", "SHORT"}:
        raise ValueError("direction must be LONG or SHORT")
    if not frame.index.is_monotonic_increasing or not frame.index.is_unique:
        raise ValueError("trial candles must have a unique increasing time index")
    strategy = get_strategy(strategy_definition.name, strategy_definition.parameters)
    if (
        strategy_definition.name in {"taker_flow_momentum", "sweep_reclaim_taker_flow"}
        and "htf_bias" not in frame
    ):
        raise ValueError("this strategy requires causal 1h htf_bias features in the trial frame")
    config = config or BacktestConfig(
        taker_fee_rate=0.0006,
        maker_fee_rate=0.0002,
        base_slippage_bps=2.0,
        max_slippage_bps=75.0,
        funding_mode="ACTUAL_REQUIRED",
    )
    config = replace(
        config,
        min_order_notional=max(config.min_order_notional, float(contract.min_notional or 0)),
        quantity_step_size=max(config.quantity_step_size, float(contract.step_size or 0)),
        minimum_quantity=max(config.minimum_quantity, float(contract.min_quantity or 0)),
    )
    expected_fingerprint = _fingerprint(frame, strategy, direction, timeframe, config, funding_events)
    existing = await session.scalar(
        select(BacktestRun).where(
            BacktestRun.strategy_id == strategy_definition.id,
            BacktestRun.contract_id == contract.id,
            BacktestRun.direction == direction,
            BacktestRun.timeframe == timeframe,
            BacktestRun.data_fingerprint == expected_fingerprint,
        )
    )
    if existing is not None:
        return existing, False
    report: BacktestReport = run_backtest(
        frame,
        strategy,
        direction=direction,
        timeframe=timeframe,
        config=config,
        funding_events=funding_events,
    )
    run = await persist_backtest(
        session,
        strategy=strategy_definition,
        contract=contract,
        report=report,
        direction=direction,
        timeframe=timeframe,
    )
    run.parameters = {
        **run.parameters,
        "lab": {
            "registered_at": datetime.now(tz=UTC).isoformat(),
            "trial_key": expected_fingerprint,
            "execution": "PAPER_BACKTEST_ONLY",
        },
    }
    await session.flush()
    return run, True


__all__ = [
    "DISCOVERY_SET",
    "FOCUS_TIMEFRAMES",
    "RESEARCH_SOURCES",
    "register_lab_catalog",
    "run_trial_once",
    "validate_lab_contract",
]
