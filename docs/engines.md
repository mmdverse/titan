# Engine Behavior

## 1. Short-term futures scenarios

**Code:** `src/titan/modules/short_term/`

### Scope

- Timeframes: `1m`, `3m`, `5m`, `15m`, `30m`, `1h`, `4h`.
- Universe: active crypto perpetuals ranked by current quote volume, bounded by
  `TITAN_SHORT_TERM_MAX_CONTRACTS`.
- Inputs: validated closed candles and the latest ticker when available.
- No dependency on research promotion or validated strategy assignments.

### Setups

| Setup | Core idea |
|---|---|
| `TREND_PULLBACK` | Trend-aligned pullback into EMA21/EMA50 followed by rejection |
| `BREAKOUT` | Close outside the prior 20-bar range with elevated volume |
| `MOMENTUM` | EMA/MACD continuation with RSI in a non-exhausted band |

Scores combine trend, momentum, structure, relative volume, volatility, and
higher-timeframe context. They are ranking scores, not calibrated probabilities.

### Output and lifecycle

Each scenario stores direction, setup, timeframe, score, entry interval, stop,
TP1/TP2/TP3, R:R, reasons, indicators, signal time, and expiry.

```text
NEW -> ACTIVE -> TP1_HIT -> TP2_HIT -> TP3_HIT
  |       |
  |       +---------------> STOPPED
  +----------------------> EXPIRED
```

- A candle must overlap the entry interval to activate a scenario; a gap through
  the zone is not treated as a fill.
- If stop and target are both touched in one candle, stop is processed first.
- Same-bar opposite setups are rejected when scores differ by less than five
  points; otherwise only the stronger direction is kept.
- Same-bar deduplication and configurable cooldown reduce repeated alerts.

## 2. Full-market floor discovery and alerts

**Code:** `src/titan/modules/floors/`

### Scope

- Timeframes: `1m`, `3m`, `5m`, `15m`, `30m`, `1h`, `4h`, `1d`.
- Universe: every active, metadata-valid crypto perpetual.
- No Core, Watchlist, or fixed Top-N filter.
- Rotation uses `after_id`/`next_after_id`; batch size limits work per run, not
  total market coverage.

### Floor types

`SWING_LOW`, `STRUCTURAL_FLOOR`, `RANGE_FLOOR`, `ROLLING_FLOOR`, `NEW_LOW`,
and `POTENTIAL_REVERSAL`.

Swing pivots are emitted only after right-side confirmation. Rolling floors use
bars before the current bar. A level's origin, zone, and first causal
confirmation are immutable once observed.

### Confluence

Levels are clustered only when the complete cluster retains a common overlap.
This prevents a chain such as A touching B and B touching C from merging A and C
when they do not share a meaningful region. Cluster timeframes and component
scores are exposed in the API.

### Alert stages

| Stage | Meaning |
|---|---|
| `APPROACHING` | Price is above the zone and within configured distance |
| `TOUCHED` | Current candle overlaps the zone without enough reversal evidence |
| `PROBABLE_FLOOR` | Rejection and momentum/structure evidence support a possible floor |
| `CONFIRMED_REVERSAL` | Stronger confirmation plus reclaim conditions |
| `BROKEN` | Close below the floor and volatility buffer |

A breakdown updates an already tracked alert even if the score has fallen below
the current notification filter. Broken is a risk event, not a buy signal.

### Identity and reactivation

`identity_key` is unique and derived from contract, timeframe, floor type,
origin, and price. Re-detecting a broken/expired identity reuses its history
instead of causing a unique-key failure. Quiet alerts extend validity without
generating a new notification; meaningful stage/score/touch/timeframe changes do.

### Historical evaluation

`floor-evaluate` replays truncated prefixes and reserves future bars for outcome
measurement. Metrics include touch, reversal, false-break, follow-through,
return, MFE, and MAE. Scores remain uncalibrated and historical cross-timeframe
cluster membership is not reconstructed.

## 3. General market monitoring

**Code:** `src/titan/modules/monitoring/`

### Per-contract anomalies

- `ABNORMAL_24H_MOVE`
- `ABNORMAL_SPREAD`
- `ABNORMAL_FUNDING`
- `ABNORMAL_OPEN_INTEREST`
- `VOLUME_SPIKE`
- `RAPID_5M_MOVE`
- `RAPID_15M_MOVE`
- `STALE_MARKET_DATA`

Candle-based checks require fresh closed 1-minute data. Ticker-based checks use
the latest observation and expose staleness explicitly.

### Market-wide overview

- Advancers, decliners, unchanged.
- Median and average 24h change.
- Aggregate quote volume.
- BTC and ETH change.
- Strongest/weakest contracts.
- Stale ticker count.
- Conditions: `MARKET_BROAD_DECLINE`, `MARKET_BROAD_ADVANCE`,
  `MARKET_HIGH_VOLATILITY`, and `MARKET_DATA_STALE`.

Old tickers (over five minutes) and stale tickers are excluded from breadth
calculations and counted separately. If no fresh observations remain, the
result is `NO_DATA` rather than a fabricated market state.

## Validated strategy and paper path

The research path is intentionally separate:

1. Register causal strategy definitions.
2. Run event-driven backtests with fees/slippage assumptions.
3. Split history chronologically into train, validation, and out-of-sample windows.
4. Select parameters without using OOS data for selection.
5. Promote only assignments that satisfy validation gates.
6. Generate strategy signals from active assignments.
7. Simulate execution in the paper account with risk limits.

This path never enables live order routing.
