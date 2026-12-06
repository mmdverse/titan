# Data model and retention

Reviewed against code `67d3dd1`. SQLAlchemy models are in `src/titan/db/models.py`, migrations in `migrations/versions/`, retention in `src/titan/workers/retention.py`. PostgreSQL is the production database; SQLite is for isolated development/tests.

## Data groups

- Market/universe: `contracts`, `market_candles` (unique contract/timeframe/open time), tickers, orderbooks, funding, open interest and quality reports.
- Sync/operations: `candle_sync_state`, `timeframe_sync_state`, `runtime_state`, `job_runs`, `job_locks`, system and API events.
- ATL: `atl_contract_states`, `atl_historical_candles`, `atl_alerts`; fingerprint separates contract generations.
- Scenarios: `short_term_signals`, lifecycle events, settings, selection windows/candidates, per-chat `short_term_signal_subscriptions` and `short_term_subscription_events` outbox.
- Research/paper: strategy definitions, backtests/trades, validation, assignments, signals/events/performance, paper accounts/trades and risk snapshots.
- Market monitoring and Telegram: anomalies, overview/conditions, `notification_settings`, `telegram_deliveries`.
- `floor_*` tables are legacy of the retired structural floor engine, not evidence of an active floor scanner. Do not drop them without explicit authorization.

## Implemented retention defaults

Worker schedules retention every 6 hours. It deletes in committed batches, with per-table policies and protections; TTLs are in code, not assumed to be environment settings. Deletion of historical data is an intentional current policy; this is not an archive of all raw history.

| Dataset | Default policy |
|---|---|
| `market_candles` | 1m: 3d; 3m: 7d; 5m: 10d; 15m: 25d; 30m: 50d; 1h: 60d; 4h: 270d **minimum** plus newest 2,200 closed bars per contract/timeframe. A row is pruned only beyond both boundaries, subject to active-signal/paper protections. |
| 1d/1w market candles, ATL historical candles, funding history | Not pruned by this retention routine. |
| Tickers / orderbooks / OI | 24h / 3d / 7d respectively. |
| Quality reports / asset scores and rankings / regimes | 7d / 14d / 14d. |
| Asset rotation / job runs / API health | 90d / 7d / 7d. |
| System events | 14d; ERROR/CRITICAL events protected to 30d by conditions. |
| Market overview / conditions / anomalies / portfolio risk | 7d / 14d / 14d / 30d. |
| Telegram deliveries and interactive subscription records | Terminal delivery records are subject to 30d policy and conditions; completed interactive subscriptions/events to 14d policy and conditions. Inspect source for statuses and references protected. |

The oldest relevant active paper trade, signal or awaiting/entered subscription extends candle protection back by two days. Exact predicates, batching and exceptions are authoritative in `retention.py`; retention is not equivalent to indefinite preservation or verified archive/restore. Check storage capacity, recovery and research lookbacks before policy changes.

## Migrations

Linear chain: `b084507cd456 → c5990975b931 → d7e8f9a0b1c2 → 919792e09556 → e0f6a1b2c3d4 → f4a2c7d91e30 → a62d1c34e921 → 5b37d9ac8421 → c8f1a2b3d4e5 → d9e1f2a3b4c5` (head). Repository head is not proof of the version deployed. Check `alembic current` against the actual target; migrations change schema and require backup, testing, rollback planning and explicit deployment approval.
