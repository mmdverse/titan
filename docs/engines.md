# Engine behavior

Reviewed against code `67d3dd1`; enablement and production coverage depend on live configuration and data.

## Short-term scenarios

`modules/sniper` evaluates structure (swing order flow, BOS/CHOCH, range detection) across 1m/3m/5m/15m with 1h/4h/1d context frames and emits LONG/SHORT scenarios with levels, score and reasons only for setup families whose validation verdict is `VALIDATED` (`sniper/validation.py`). As of 2026-12-07 every family is `REJECTED` (see `DEPLOYMENT_LOG.md`), so the scan persists nothing and dispatches nothing; the path exists for shadow candidate evaluation. `modules/short_term` persists candidates, deduplicates (`sniper:` keys), tracks activation and TP/SL outcomes from subsequent closed candles (stop-first on ambiguous candles), and manages expiry. Scores are not calibrated probabilities.

### Shadow delivery contract

The sniper engine runs hidden by default: candidates are built and persisted for review but are never sent to Telegram, never sampled for sending, and are not subject to any fixed-window "at most three" dispatch budget (the old five-minute selection queue was removed). `TRADE_SIGNALS` in `telegram.py` remains the hard kill-switch for any signal delivery. Enabling live dispatch requires an explicit owner decision after the validation gates pass.

### Interactive gate

The interactive gate machinery (per-chat decisions, 15-minute decision timeout, entry confirmation against persisted 1m data and fresh exchange price, 24-hour time stop, per-user TP/SL monitoring) still exists for owner-approved delivery modes, but shadow sniper signals are never marked `interactive_gate_v1`: nothing is offered, so nothing is sampled. See `interactive.py` and tests for exact edge cases; do not infer guaranteed execution or latency.

## Historical ATL

`modules/atl/engine.py` pages backward through validated 1d Toobit candles and stores a contract-fingerprinted history. All active, trading, crypto perpetual contracts on active Toobit are eligible regardless of Core 50. Worker rotates 15 contracts per minute by default; a batch is not a universe cap. Each contract advances independently; history coverage takes time.

The baseline is the lowest valid low in available contract history, not a daily/weekly/monthly low. Empty response after pagination is treated as exhaustion, but `READY` additionally requires listing-start verification and no gaps. Otherwise the state is `PARTIAL` or `HISTORY_UNAVAILABLE`; do not describe it as proven complete lifetime coverage. A 1m wick below the baseline is a potential break; closed 1m below it confirms a change, subject to implementation thresholds for alerting. Near, potential-break and confirmed alerts are deduplicated. Live price and data gaps can affect timeliness. Inspect inventory and current state rather than assuming every contract has completed bootstrap.

## Market monitoring

`monitoring/anomalies.py` covers abnormal price/volume, spread, funding, OI, rapid moves and stale data. `overview.py` computes breadth and conditions from fresh tickers; absent fresh data produces `NO_DATA` rather than a fabricated state.

## Research and paper

Strategies, chronological validation, assignments, backtest, risk and paper execution are separate from short-term scenarios. Prior discovery results are exploratory and did not prove an edge. Fees, slippage, historical spread, small samples, repeated OOS inspection and contract quantity units matter; see [research methodology](research-methodology.md).

## Retired structural floor engine

`modules/floors`, floor scan/evaluation CLI commands and `/floors/*` endpoints are not present at this baseline. Legacy database tables and historical documentation are not evidence that this engine remains active. ATL is not that engine.
