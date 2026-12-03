# Data Model

TITAN uses SQLAlchemy 2 async models and Alembic migrations. SQLite is suitable
for local work; PostgreSQL is the production target.

## Market and universe

| Table | Contents |
|---|---|
| `exchanges` | Exchange identity and public endpoints |
| `contracts` | Symbol, contract type, tick/step/min size, asset class, crypto flag, tier, metadata |
| `market_candles` | Shared OHLCV candles by contract/timeframe/open time |
| `market_tickers` | Point-in-time 24h ticker, spread, funding, volume, staleness |
| `orderbook_snapshots` | Best bid/ask and book observations |
| `funding_history` | Historical funding rates |
| `open_interest_history` | Open-interest observations |
| `data_quality_reports` | Validation status, scores, gaps, and issues |

Important invariants:

- Candle uniqueness is per contract, timeframe, and open time.
- `market_candles` is the shared source for all engines.
- `contracts.is_crypto` and metadata classification drive monitoring eligibility.
- Non-crypto/RWA contracts are retained for audit but excluded from crypto engines.

## Asset intelligence and research

| Table | Contents |
|---|---|
| `asset_scores` | Liquidity/quality/risk component scores |
| `asset_rankings` | Ranked universe snapshots |
| `asset_rotation_history` | Core/Watchlist changes |
| `market_regimes` | Multi-timeframe regime observations |
| `strategy_definitions` | Registered strategy metadata/status |
| `backtest_runs` | Backtest configuration and aggregate results |
| `backtest_trades` | Simulated historical trades |
| `validation_results` | Train/validation/OOS evidence |
| `strategy_assignments` | Promoted symbol/timeframe/strategy assignments |

## Strategy signals and paper

| Table | Contents |
|---|---|
| `signals` | Validated strategy signals |
| `signal_events` | Signal lifecycle events |
| `signal_performance` | Outcome measurements |
| `paper_accounts` | Simulated balances |
| `paper_trades` | Simulated orders/positions/trades |
| `portfolio_risk_snapshots` | Exposure and risk state |

## Independent engines

| Table | Contents |
|---|---|
| `short_term_signals` | Short-term scenarios, levels, scores, status, dedupe key |
| `short_term_settings` | Enabled flag, thresholds, timeframes, cooldown, liquidity filters |
| `floor_levels` | Causal floor identity, zone, score components, touches, validity |
| `floor_alerts` | Current alert state, stage, score, price, expiry, notification time |
| `floor_alert_events` | Created/updated/stage-change/broken/expired history |
| `floor_settings` | Active profile, score/distance/confirmation filters |
| `floor_evaluation_runs` | Causal replay metrics and limitations |
| `market_anomalies` | Per-contract abnormal observations |
| `market_overview_snapshots` | Breadth and volume snapshots |
| `market_conditions` | Market-wide condition observations |

## Operations and delivery

| Table | Contents |
|---|---|
| `system_events` | Operational events and rotation cursors |
| `api_health_logs` | API health observations |
| `job_runs` | Job status, duration, resource use, errors |
| `job_locks` | Cross-process job exclusion |
| `notification_settings` | Category enablement, filters, destinations |
| `telegram_deliveries` | Delivery dedupe, attempts, status, errors |

## Lifecycle vocabularies

### Short-term signals

`NEW`, `ACTIVE`, `TP1_HIT`, `TP2_HIT`, `TP3_HIT`, `STOPPED`, `EXPIRED`,
`INVALIDATED`, `CLOSED`.

### Floor alerts

Stages: `APPROACHING`, `TOUCHED`, `PROBABLE_FLOOR`, `CONFIRMED_REVERSAL`, `BROKEN`.

Statuses: `NEW`, `UPDATED`, `CONFIRMED`, `BROKEN`, `EXPIRED`, `CLOSED`.

## Retention

Current workspace policy (see `src/titan/workers/jobs.py`):

- **Candles are not automatically deleted.** Historical candles support ATL, research, and reconstruction; archive/prune only after a durable archive and restore path are verified.
- Tickers older than 14 days are pruned.
- Order-book snapshots older than 3 days are pruned.

The candle-preservation change has a regression test in `tests/unit/test_retention.py`. If changing any TTL, verify data criticality and recovery first. PostgreSQL backups remain an operator responsibility.

## Migration chain

```text
b084507cd456  initial TITAN schema
  -> c5990975b931  strategy assignments
  -> d7e8f9a0b1c2  independent floor engine, monitoring, asset classification
  -> 919792e09556  short-term signals and market overview
  -> e0f6a1b2c3d4  historical ATL engine
  -> f4a2c7d91e30  drop duplicate candle lookup index (workspace only; not deployed)
```

Always run `alembic upgrade head` during deployment and verify with
`alembic current`.
