# Research and backtest methodology

This document describes both the intended validation standard and the implementation's present limitations. It is **not** evidence that an edge or a promotion has been established.

## Current model: `causal-guardrails-v2`

`research/backtest.py` simulates next-bar-open entry after a closed-bar intent, fees, liquidity caps based on the previous completed candle, slippage/impact, stops and targets. It validates chronological order, regular timeframe spacing and OHLCV consistency; if an `is_closed` column is supplied, unclosed bars are rejected. Forced final-exit costs are reflected in final equity. The fingerprint includes data, config, model, funding and supplied context.

The following remain material limitations:

- `strategy.prepare` receives the entire frame. Restricting rows passed to `generate` does **not** prove feature causality; future-derived columns and supplied contexts need independent audits.
- Actual funding mode checks for an event, **not complete coverage**. Funding is applied using candle close before intrabar exits, so event order and valuation are not reliably modeled.
- Liquidation is an isolated-margin estimate, not exchange mark-price liquidation. Historical spread, realistic latency, partial/unfilled orders and all possible intrabar sequences are not modeled. Multiple targets in one candle are simplified.
- Previous-bar liquidity is an approximation; zero/missing liquidity denies entry and an exit uses configured maximum slippage. Fees, contract increments and funding assumptions must be recorded per run.
- Candles without an `is_closed` column do not by themselves prove they were closed when used. Dataset provenance, publication time and freshness require separate validation.

Accordingly, do not use this model alone to promote any strategy or assert live profitability. Existing discovery reports are exploratory; prior OOS was repeatedly inspected and is not an untouched final holdout.

## Required study design

Freeze each algorithmic setup and candidate parameter set; record data provenance, contract lifecycle, timeframes, gaps and costs. Separate train, validation and untouched chronological OOS; conduct walk-forward with no future leakage, cost stress including impact, parameter sensitivity and cross-symbol/regime analysis. Report sample size, net return, expectancy, profit factor, drawdown, average R, costs, long/short and uncertainty. Annualized Sharpe/Sortino can be misleading on short or autocorrelated data.

`grid_search_chronological` separates its segments, but this does not repair previously inspected OOS or guarantee feature causality. `fixed_walk_forward` uses fixed parameters rather than reoptimizing each training window, and the current promotion gate is not a substitute for the full protocol. Shadow/Paper must be isolated from real user messages and live orders.

See [backtest results](../BACKTEST_RESULTS.md), [strategy research](../STRATEGY_RESEARCH.md), and [audit](../STRATEGY_AUDIT.md) for evidence and historical context.
