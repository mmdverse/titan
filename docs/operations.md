# Operations and CLI

Reviewed at `192dbd9`; schedules and flags on a running server may differ. Do not start/stop services, change notification settings, run migrations or deploy in production without explicit authorization.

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

Use `python -m titan.cli --help` and `<command> --help` as authoritative. Commands: `scan`, `score`, `backfill`, `bootstrap`, `intelligence`, `research`, `strategy-scan`, `paper`, `funding`, `universe-report`, `shared-sync`, `short-term-scan`, `anomaly-scan`, `market-overview`, `retention`, `worker`, `bot`. Many write to DB or contact external services; `retention` deletes data and `worker` may send notifications according to settings. Do not run them against production without permission. `floor-scan`, `floor-evaluate` and `scheduled-floor-evaluation` were removed with the retired structural floor engine. ATL runs as a scheduled job; inspect `run_atl_monitor` and inventory rather than using those commands.

## Read-only operational checks

Confirm actual deployed revision and migration state, notification category flags, job failure/skip rates and duration, candle/ticker freshness and gaps, ATL inventory by status and earliest history, DB pool/locks, CPU/RAM/disk, Redis limiter degradation, outbox failures and backup age. Ensure monitoring queries are bounded and do not reveal secrets. Latest historical measurements are in `TEST_RESULTS.md` and `DEPLOYMENT_LOG.md`, not proof of current health.

## Backup, migration, rollback

Before an approved deployment, make a fresh backup and verify its checksum and restorability in an isolated environment; record image/commit, migration and state. Use [ROLLBACK_GUIDE.md](../ROLLBACK_GUIDE.md), adjusted for the actual schema and backup. A database restore overwrites data and requires separate explicit authorization; never run restore against a live database casually. Off-host copies and periodic restore drills should be verified rather than assumed. Push and deployment require separate approvals.
