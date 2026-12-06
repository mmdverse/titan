# Research Methodology and Limitations

## Principles

1. **Causality first.** A signal at time *t* may use only data available at *t*.
2. **Chronological evaluation.** No random shuffling of time-series observations.
3. **No OOS selection.** Out-of-sample data is not used to choose parameters.
4. **Costs matter.** Backtests include configurable fee/slippage assumptions.
5. **Evidence is not certainty.** Promotion is a research decision, not a profit guarantee.

## Strategy research

- Strategies are implemented as causal transformations of validated candles.
- Event-driven backtests simulate entries, exits, stops, targets, and portfolio constraints.
- History is split chronologically into train, validation, and out-of-sample segments.
- Parameter selection uses train/validation only; OOS is reserved for final evaluation.
- Validation results and promoted assignments are persisted separately.
- The live strategy-signal engine reads active assignments only.

## Historical floor research

The former structural floor evaluator and `floor-evaluate` command were retired. Earlier replay reports are historical and do not describe the ATL engine. ATL coverage and completeness must be assessed separately; see [engines](engines.md).

## Short-term lifecycle

- Activation requires overlap between the candle range and persisted entry zone.
- If stop and target are both touched in one candle, stop is processed first.
- Expiry and cooldown are explicit; stale candles do not create scenarios.
- The engine does not claim historical validation for each setup.

## Data quality

- Duplicate, missing, malformed, and non-monotonic candles are reported.
- Derived timeframes require every component bar.
- Stale tickers are excluded from current market breadth.
- Stale 1-minute candles are excluded from anomaly calculations.
- Production paths do not substitute synthetic data for missing market data.

## Known limitations

- Public exchange data can be delayed, revised, or unavailable.
- Rate limits and outages can create temporary blind spots.
- Full-market 1-minute acquisition is resource-intensive.
- SQLite is unsuitable for heavy concurrent production workloads.
- Notification delivery depends on Telegram and is not guaranteed.
- Backtest fill assumptions may differ from live market conditions.
- No research output should be interpreted as personalized financial advice.

## Reporting standard

Every research report should state:

- Data source and exact time range.
- Symbols/timeframes and selection method.
- Fees, slippage, and execution assumptions.
- Train/validation/OOS boundaries.
- Sample sizes and failure cases.
- Whether relevant historical cross-timeframe context was reconstructed.
- Limitations and whether results are in-sample or out-of-sample.
