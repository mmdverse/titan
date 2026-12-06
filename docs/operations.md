# Operations and CLI

Reviewed against `67d3dd1`; schedules and flags on a running server may differ. Follow the owner’s current authorization and operational safety constraints.

## Process and jobs

Reference deployment uses worker, PostgreSQL and Redis. Telegram long polling runs in the worker's dedicated thread when enabled. API is optional Compose profile `web`, not a requirement for Telegram-only operation.

| Job | Default period | Notes |
|---|---:|---|
| universe discovery | 6h | metadata/classification |
| market snapshot / shared market data | 60s | scheduler phases :18/:02 |
| ATL monitor | 60s | rotating 15-contract batches |
| market anomalies / overview | 60s / 5min | stale data excluded |
| short-term scan | 120s | scenario creation |
| short-term live lifecycle / outcomes / selection | 15s / 10s / 30s | interactive tracking, outbox and selection |
| asset scoring / core intelligence / strategy signals | 5min | phased separately |
| paper / funding / retention / notification retry | 60s / 8h / 6h / 60s | retention deletes old data; see data-model |

Cron phase is used at default periods; custom settings can switch corresponding jobs to interval triggers. See `workers/runner.py` for exact phases. Locks avoid overlap of the same job, not competition among different jobs.

## CLI

Use `python -m titan.cli --help` and `<command> --help` as authoritative. Commands: `scan`, `score`, `backfill`, `bootstrap`, `intelligence`, `research`, `strategy-scan`, `paper`, `funding`, `universe-report`, `shared-sync`, `short-term-scan`, `anomaly-scan`, `market-overview`, `retention`, `worker`, `bot`. Many write to DB or contact external services; `retention` deletes data and `worker` may send notifications according to settings. Run them against production only within the owner’s current authorization and after checking their effects. `floor-scan`, `floor-evaluate` and `scheduled-floor-evaluation` were removed with the retired structural floor engine. ATL runs as a scheduled job; inspect `run_atl_monitor` and inventory rather than using those commands.

## Read-only operational checks

Confirm actual deployed revision and migration state, notification category flags, job failure/skip rates and duration, candle/ticker freshness and gaps, ATL inventory by status and earliest history, DB pool/locks, CPU/RAM/disk, Redis limiter degradation, outbox failures and backup age. Ensure monitoring queries are bounded and do not reveal secrets. Latest historical measurements are in `TEST_RESULTS.md` and `DEPLOYMENT_LOG.md`, not proof of current health.

## Backup, migration, rollback

For ordinary reversible code deployments, record the active commit/image and retain a rollback image; do not create repetitive full database backups. For destructive schema changes, historical deletion/conversion or other irreversible operations, inspect disk and existing backups, then make one appropriate backup if needed, check integrity and catalog, and document scope and retention. A catalog check is not a restore test. Never restore over production casually. Use [ROLLBACK_GUIDE.md](../ROLLBACK_GUIDE.md); follow current owner authorization and never expose secrets.
