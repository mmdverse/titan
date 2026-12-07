# Engine behavior

Reviewed against code `67d3dd1`; enablement and production coverage depend on live configuration and data.

## Short-term scenarios

`modules/sniper` evaluates structure (swing order flow, BOS/CHOCH, range detection) across 1m/3m/5m/15m with 1h/4h/1d context frames and emits LONG/SHORT scenarios with levels, score and reasons only for setup families whose validation verdict is `VALIDATED` (`sniper/validation.py`). As of 2026-12-07 every family is `REJECTED` (see `DEPLOYMENT_LOG.md`), so the scan persists nothing and dispatches nothing; the path exists for shadow candidate evaluation. `modules/short_term` persists candidates, deduplicates (`sniper:` keys), tracks activation and TP/SL outcomes from subsequent closed candles (stop-first on ambiguous candles), and manages expiry. Scores are not calibrated probabilities.

### Validated live delivery (1d only)

As of 2026-12-07 the only VALIDATED slice is `BREAKOUT_RETEST LONG` on the **1d** frame under the production rule (daily detection + weekly Always-In gate resampled from closed daily bars, causal): fold PFs 1.83/1.33/1.46, regime eras A/B/C all positive (PF 1.33/1.57/1.65), funding-stress PF ≥ 1.26, beats the raw baseline every fold, 27/45 contracts profitable. Validated signals are persisted (`sniper:` dedupe keys) and dispatched to Telegram immediately; there is no send-rate budget and no selection window — hours or weeks of silence between signals is correct behavior. Everything else in the registry is REJECTED and remains fully silent; `TRADE_SIGNALS` in `telegram.py` is the hard kill-switch. Enabling any additional slice requires the same gate battery plus explicit owner approval; never weaken the gates to force dispatch. See `validation.py` and `docs/reports/2026-12-07-sniper-backtest_FA.md`.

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
