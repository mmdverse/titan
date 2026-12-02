# Architecture

## Design goals

1. **Signal-only safety.** Research and alerting are separated from any execution capability.
2. **Causal correctness.** Detection at time *t* cannot use information after *t*.
3. **Shared data, independent decisions.** One acquisition path feeds independent engines.
4. **Full-market coverage.** Floor discovery is not constrained by the deep-research Core universe.
5. **Explicit data quality.** Missing, stale, or malformed data is surfaced and blocks unsafe use.
6. **Testability.** Engines are pure where practical; persistence and delivery are separate.

## Layers

| Layer | Main paths | Responsibility |
|---|---|---|
| API | `src/titan/api`, `src/titan/main.py` | Authentication, validation, query endpoints, manual triggers, dashboard |
| Configuration | `src/titan/core` | Environment settings, safety invariants, structured logging |
| Exchange | `src/titan/exchange/toobit` | Public REST client, schemas, rate limiting/retries |
| Universe | `src/titan/modules/universe` | Contract discovery, metadata classification, snapshots |
| Market data | `src/titan/modules/market_data` | Candle sync/derivation, validation, funding/OI, WebSocket support |
| Intelligence | `src/titan/modules/intelligence` | Indicators, multi-timeframe context, regimes |
| Independent engines | `short_term`, `floors`, `monitoring` | Operational scenarios, floor alerts, market-wide observations |
| Research | `research`, `strategies`, `strategy_engine` | Causal strategies, backtests, validation, promotion, signal generation |
| Risk and paper | `risk`, `paper` | Position sizing constraints and simulated execution |
| Notifications | `notifications` | Category filters, deduplicated Telegram delivery |
| Workers | `workers` | Scheduling, database locks, job tracking, retention |
| Persistence | `db`, `migrations` | SQLAlchemy models and Alembic migrations |

## Data flow

### Acquisition

1. `discover_universe` reads `exchangeInfo` and stores contract metadata.
2. `capture_snapshot` stores ticker, book, funding, mark/index, and optional OI observations.
3. `sync_shared_market_data` determines due/missing timeframes and downloads closed candles.
4. Validation checks ordering, duplicates, gaps, OHLC consistency, and freshness.
5. Complete lower-timeframe bars may be derived into higher timeframes; every component
   bar is required.

### Decision engines

- **Short-term:** validates a rolling window, computes indicators, evaluates setups,
  resolves conflicting directions, persists scenarios, and updates their lifecycle.
- **Floors:** detects confirmed structures, upserts immutable identities, clusters common
  overlap across timeframes, evaluates the current stage, and emits alerts.
- **Monitoring:** computes per-contract anomalies and market-wide breadth/conditions from
  fresh observations.
- **Validated strategies:** use only promoted assignments from chronological research;
  they do not share the short-term engine's looser scenario semantics.

## Independence boundaries

| Concern | Independent engines | Validated strategy path |
|---|---|---|
| Strategy promotion required | No | Yes |
| Universe | Full eligible crypto set for floors; bounded liquid set for short-term | Promoted assignments |
| Output semantics | Technical scenarios/observations | Validated strategy signals |
| Execution | None | Paper only |
| Notification category | FLOOR_ALERTS / MARKET_ANOMALIES / TRADE_SIGNALS | TRADE_SIGNALS |

## Scheduling and concurrency

`TitanWorker` uses APScheduler with `max_instances=1`, coalescing, and a database
lock (`job_locks`) for cross-process exclusion. Each run is recorded in `job_runs`.

- Shared candle sync: due timeframes plus missing-timeframe repair.
- Floor scan: rotating cursor persisted as a `SystemEvent`.
- Short-term scan: bounded universe with per-contract savepoints.
- Floor evaluation: separate rotating cursor and historical replay.
- Market overview/anomalies: independent intervals.

## Persistence choices

- SQLite is supported for local development and tests.
- PostgreSQL is required in production (`TITAN_ENVIRONMENT=production`).
- `data/`, database files, and raw artifacts are excluded from Git.
- Production migrations are explicit: `alembic upgrade head`.

## Failure isolation

- Shared candle jobs catch failures per contract/timeframe.
- Floor and short-term batches use nested transactions (savepoints) per contract.
- Worker failures are recorded with status, error, duration, CPU, and memory.
- A failed job does not silently convert missing data into synthetic data.

## Extension points

- Add a strategy under `modules/strategies` and register it in the research service.
- Add a floor type in `modules/floors/engine.py` and expose it through settings.
- Add an anomaly/condition in `modules/monitoring`.
- Add an API route to the appropriate router; operational routes are protected by default.
- Add a migration whenever SQLAlchemy models change.
