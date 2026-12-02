# Operations and CLI

## Process model

Run two long-lived processes:

1. `titan-api` / `uvicorn titan.main:app` — HTTP API and dashboard.
2. `titan-worker` / `python -m titan.cli worker` — scheduled acquisition and engines.

Use PostgreSQL and Redis in production. Do not run multiple workers without the
database lock table; locks prevent duplicate job execution, while APScheduler's
`max_instances=1` only protects within one process.

## Worker jobs

| Job | Default cadence | Notes |
|---|---:|---|
| `universe-discovery` | 6 h | Contract metadata and classification |
| `market-snapshot` | 60 s | Tickers, book, funding, mark/index, optional OI |
| `shared-market-data` | 60 s | Due and missing timeframes |
| `floor-monitor` | 60 s | Rotating full-market batch |
| `market-anomalies` | 60 s | Per-contract anomalies |
| `market-overview` | 5 min | Breadth and market conditions |
| `short-term-signals` | 2 min | Lifecycle and new scenarios |
| `floor-evaluation` | 6 h | Rotating causal replay |
| `asset-scoring` | 5 min | Deep-research scoring |
| `core-intelligence` | 5 min | Multi-timeframe intelligence |
| `strategy-signals` | 5 min | Promoted strategy signals |
| `paper-trading` | 60 s | Paper cycle and risk snapshot |
| `funding-sync` | 8 h | Funding history |
| `retention` | Daily | Configured retention cleanup |

Every run is recorded in `job_runs`; locks are recorded in `job_locks`.

## CLI reference

All commands print JSON and read `.env` through the standard settings loader.

| Command | Purpose |
|---|---|
| `scan [--skip-open-interest]` | Discover universe and capture public snapshot |
| `score` | Score assets and select Core/Watchlist |
| `backfill --symbols ... [--timeframes ...] [--bars 1500]` | Backfill explicit contracts |
| `bootstrap [--top 120] [--bars 1500]` | Build initial quality universe from real history |
| `intelligence [--symbols ...] [--timeframes ...]` | Compute multi-timeframe regimes |
| `research --symbols ... [--timeframes ...] [--strategies ...] [--bars ...]` | Chronological strategy research |
| `strategy-scan [--symbols ...] [--timeframe ...] [--stage ...]` | Generate promoted-assignment signals |
| `paper [--symbols ...]` | Run one paper cycle |
| `funding --symbols ...` | Sync actual funding history |
| `universe-report` | Asset-class counts and classification rule |
| `shared-sync [--timeframes ...] [--bars 600]` | Shared full-market candle acquisition |
| `floor-scan [--batch-size 100] [--after-id 0]` | Rotating full-market floor scan |
| `floor-evaluate --symbol ... [--timeframe 1h] [--preset BALANCED]` | Causal floor replay |
| `short-term-scan [--timeframes ...]` | Short-term lifecycle and scan |
| `anomaly-scan` | Per-contract anomaly detection |
| `market-overview` | Capture breadth and market conditions |
| `scheduled-floor-evaluation` | One rotating evaluation batch |
| `retention` | Apply retention immediately |
| `worker` | Run the scheduler |

Examples:

```bash
python -m titan.cli research \
  --symbols BTC-SWAP-USDT,ETH-SWAP-USDT \
  --timeframes 1h,4h --bars 1500

python -m titan.cli shared-sync \
  --timeframes 1m,3m,5m,15m,30m,1h,4h,1d --bars 600

python -m titan.cli floor-scan --batch-size 100 --after-id 0
python -m titan.cli floor-evaluate --symbol BTC-SWAP-USDT --timeframe 1h --bars 600
```

## Monitoring checklist

- `/api/v1/health` returns `database: ok`.
- `job_runs` has no repeated `FAILED` entries.
- Latest ticker and candle timestamps are fresh.
- `market_overview_snapshots` continues to grow.
- Floor cursor advances; `next_after_id` wraps after the final contract.
- Notification delivery statuses are understood (`DISABLED`, `FILTERED`, `SENT`, `FAILED`).
- PostgreSQL disk, connection count, and backup jobs are healthy.

## Backup and restore

For PostgreSQL:

```bash
pg_dump "$DATABASE_URL" --format=custom --file=titan.dump
pg_restore --clean --if-exists --dbname "$DATABASE_URL" titan.dump
```

Use a SQLAlchemy-compatible URL for application configuration; `pg_dump` expects
a standard PostgreSQL URL. Test restores regularly. SQLite backups should be
file copies made while the application is stopped or through SQLite's backup API.

## Troubleshooting

### No contracts discovered

- Check outbound access to Toobit.
- Verify `exchangeInfo` returns a non-empty `contracts` list.
- Inspect job errors and API health.

### Signals are skipped

- Check ticker staleness, spread, and quote-volume filters.
- Confirm candles are closed, fresh, and pass validation.
- Short-term scenarios require at least 210 usable bars and quality score >= 85.

### Floor alerts repeat or disappear

- Review `min_alert_interval_seconds`, stage/timeframe filters, and score thresholds.
- Confirm the floor scan cursor is advancing.
- Inspect `floor_alert_events` before changing thresholds.

### `NO_DATA` market overview

- Capture a fresh market snapshot.
- Check ticker age and the stale flag.
- The engine intentionally refuses to use old tickers as current breadth.

### SQLite lock errors

- Reduce concurrent workers/jobs.
- Use PostgreSQL for production or multi-process operation.
- Keep the configured 30-second SQLite busy timeout and avoid network filesystems.

### Migration failure

- Back up the database first.
- Check `alembic current` and `alembic history`.
- Never edit an already-applied production migration; add a new revision.
