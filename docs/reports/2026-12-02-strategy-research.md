# Strategy research, backtesting, and paper-trading report — 2026-12-02

> **Historical report:** Findings and implementation status refer to the date and revision described below; current behavior may differ. See [current handbook](../PROJECT_HANDBOOK_FA.md).

## Scope

This phase adds the strategy research layer on top of the real Toobit candle store:

- causal strategy interface and four strategy definitions (`trend_pullback`, `donchian_breakout`, `rsi_mean_reversion`, and the research-only Camac public adapter);
- event-driven backtester with next-bar entries, intrabar stop-first ambiguity handling, fees, spread/volume-sensitive slippage, actual funding settlements, liquidation checks, and optional explicitly-labelled constant-funding assumptions;
- chronological train/validation/out-of-sample separation, rolling fixed-parameter walk-forward checks, parameter perturbation, doubled-cost robustness checks, and a promotion state machine;
- persisted strategy definitions, assignments, backtest runs/trades, and validation results;
- strategy signal scanning with candle-quality, regime, expiry, and deduplication gates;
- conservative portfolio risk checks and a paper-trading engine with partial take-profits, stop movement, funding costs, and signal performance records;
- authenticated API endpoints for strategies, assignments, signals, backtests, validation, paper trading, risk snapshots, and a dashboard summary;
- wired multi-timeframe regime persistence into the worker and CLI, with an authenticated per-contract intelligence endpoint.

## Executed verification

```text
pytest -q
50 passed
```

Ruff passes for all source and test files. Mypy passes for all 58 source files.

A real-data research batch was executed against 12 Core assets on 1h and 4h candles (1,500 requested bars per scope):

```text
python -m titan.cli research \
  --symbols ZEC-SWAP-USDT,ANT-SWAP-USDT,KORU-SWAP-USDT,SOXL-SWAP-USDT,SOXS-SWAP-USDT,ETH-SWAP-USDT,LINK-SWAP-USDT,XAG-SWAP-USDT,SKDD-SWAP-USDT,XTI-SWAP-USDT,HYPE-SWAP-USDT,VVV-SWAP-USDT \
  --timeframes 1h,4h --bars 1500
```

Result: **168 scopes evaluated, 3 errors**. The errors were two `ANT-SWAP-USDT` scopes with insufficient closed candles (289 1h bars and 72 4h bars) and one `SOXL-SWAP-USDT` 4h scope rejected at data-quality score 90. These were rejected rather than padded or repaired with synthetic data.

## Promotion outcome

No strategy was promoted to `PAPER_TRADING` or `PRODUCTION` in this batch. This is an intentional refusal to promote weak evidence, not a missing execution path.

Notable outcomes:

- `ETH-SWAP-USDT` 1h SHORT `trend_pullback`: validation passed, but OOS net PnL was **-11.12 USDT over 2 trades**; remains `CANDIDATE`.
- `XAG-SWAP-USDT` 1h SHORT `trend_pullback`: OOS had **0 trades**; remains `CANDIDATE`.
- `XAG-SWAP-USDT` 4h SHORT `trend_pullback`: OOS net PnL was **+118.13 USDT over 3 trades**, but validation sample, walk-forward, and robustness requirements were not met; remains `TESTING`.

All other evaluated scopes remained `RESEARCH`. No profitability, production-readiness, or live-signal claim is made.

## Persistence

The local SQLite store now contains the strategy research artifacts, including 4 strategy definitions, 176 assignments, 36 persisted OOS backtest runs, 150 backtest trades, 180 validation results, 9,827 actual funding settlements, and 204 persisted multi-timeframe regime observations. Counts are point-in-time local artifacts, not fixed production constants.

## Safety properties

- OOS data is never used for parameter selection.
- Streamed candles remain provisional until REST closure confirmation.
- Actual funding history is required by default; the constant-funding mode is explicitly labelled `ASSUMED_CONSTANT_8H`.
- A strategy cannot reach production without OOS, robustness, paper evidence, and manual approval.
- The platform remains signal-only and has no private order-routing implementation.
