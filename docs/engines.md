# Engine behavior

Reviewed against code `67d3dd1`; enablement and production coverage depend on live configuration and data.

## Short-term scenarios

`modules/short_term` scans a volume-ranked, bounded universe, checks data quality and generates trend-pullback, breakout and momentum LONG/SHORT scenarios with levels, score and reasons. Core trading frames are 1m/3m/5m/15m, with higher frames used for context; actual enabled frames are settings-dependent. Scores are not calibrated probabilities. Selection, expiry, lifecycle, entry guards and dedup are implemented. If stop and target both occur in one OHLC candle, conservative stop-first handling is used where applicable; candle data cannot reveal actual intrabar order.

### BEST and delivery timing

The current selector waits for each fixed five-minute UTC window to close, then ranks eligible LONG and SHORT candidates together: at most three overall, with score and stable tie-breaks, deduplicated by contract/direction. Fewer than three and zero are possible. A shared rolling five-minute reservation also limits dispatch attempts to three and may be more conservative than the fixed-window selection. The selection worker runs every 30 seconds by default; Telegram retry runs every 60 seconds. Thus current behavior is not immediate event-driven finalization or a proven p95<2s delivery SLA. Sending the globally best three of a whole future window before seeing its future candidates is not generally possible; online ranking has a measurable trade-off.

The default interactive gate has per-chat decisions, a 15-minute decision timeout, entry validation against persisted 1m data and fresh exchange price, and a fixed 24-hour time stop. Entered subscriptions are monitored on a 15-second scheduled cycle; a REST candle is not a complete tick-by-tick feed. Events are persisted for edit/reply delivery. See `interactive.py`, `delivery_guard.py`, and tests for exact edge cases; do not infer guaranteed execution or latency.

## Historical ATL

`modules/atl/engine.py` pages backward through validated 1d Toobit candles and stores a contract-fingerprinted history. All active, trading, crypto perpetual contracts on active Toobit are eligible regardless of Core 50. Worker rotates 15 contracts per minute by default; a batch is not a universe cap. Each contract advances independently; history coverage takes time.

The baseline is the lowest valid low in available contract history, not a daily/weekly/monthly low. Empty response after pagination is treated as exhaustion, but `READY` additionally requires listing-start verification and no gaps. Otherwise the state is `PARTIAL` or `HISTORY_UNAVAILABLE`; do not describe it as proven complete lifetime coverage. A 1m wick below the baseline is a potential break; closed 1m below it confirms a change, subject to implementation thresholds for alerting. Near, potential-break and confirmed alerts are deduplicated. Live price and data gaps can affect timeliness. Inspect inventory and current state rather than assuming every contract has completed bootstrap.

## Market monitoring

`monitoring/anomalies.py` covers abnormal price/volume, spread, funding, OI, rapid moves and stale data. `overview.py` computes breadth and conditions from fresh tickers; absent fresh data produces `NO_DATA` rather than a fabricated state.

## Research and paper

Strategies, chronological validation, assignments, backtest, risk and paper execution are separate from short-term scenarios. Prior discovery results are exploratory and did not prove an edge. Fees, slippage, historical spread, small samples, repeated OOS inspection and contract quantity units matter; see [research methodology](research-methodology.md).

## Retired structural floor engine

`modules/floors`, floor scan/evaluation CLI commands and `/floors/*` endpoints are not present at this baseline. Legacy database tables and historical documentation are not evidence that this engine remains active. ATL is not that engine.
