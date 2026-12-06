# Configuration Reference

TITAN uses `pydantic-settings`. Variables are read from the environment and then
from `.env`; environment variables take precedence. Names are case-insensitive
and use the `TITAN_` prefix.

List values use JSON syntax, for example:

```dotenv
TITAN_CORS_ORIGINS=["https://titan.example.com"]
TITAN_TELEGRAM_CHAT_IDS=[123456789,-1001234567890]
```

## Runtime and API

| Variable | Default | Purpose |
|---|---|---|
| `TITAN_ENVIRONMENT` | `development` | `development`, `test`, `staging`, or `production` |
| `TITAN_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `TITAN_API_HOST` | `0.0.0.0` | Bind address |
| `TITAN_API_PORT` | `8000` | HTTP port |
| `TITAN_API_PREFIX` | `/api/v1` | API route prefix |
| `TITAN_CORS_ORIGINS` | localhost origins | Allowed browser origins |
| `TITAN_ADMIN_API_KEY` | development placeholder | Required admin credential; must be changed in production |

## Persistence

| Variable | Default | Purpose |
|---|---|---|
| `TITAN_DATABASE_URL` | `sqlite+aiosqlite:///./data/titan.db` | Async SQLAlchemy URL |
| `TITAN_DATABASE_ECHO` | `false` | SQL logging; keep off in production |
| `TITAN_REDIS_URL` | empty | Redis URL for shared Toobit rate limiting |

Production validation rejects SQLite and the default admin key.

## Toobit public client

| Variable | Default | Purpose |
|---|---|---|
| `TITAN_TOOBIT_REST_URL` | `https://api.toobit.com` | Public REST base URL |
| `TITAN_TOOBIT_WS_URL` | `wss://stream.toobit.com/quote/ws/v1` | Public WebSocket URL |
| `TITAN_TOOBIT_TIMEOUT_SECONDS` | `15` | Request timeout, 0–120 |
| `TITAN_TOOBIT_MAX_CONCURRENCY` | `12` | Concurrent public requests, 1–50 |
| `TITAN_TOOBIT_REQUESTS_PER_MINUTE` | `2400` | Client rate budget, 60–3000 |
| `TITAN_TOOBIT_MAX_RETRIES` | `3` | Retry count, 0–8 |

## Discovery and deep-research universe

| Variable | Default | Purpose |
|---|---|---|
| `TITAN_UNIVERSE_SCAN_INTERVAL_SECONDS` | `21600` | Contract metadata refresh |
| `TITAN_MARKET_SNAPSHOT_INTERVAL_SECONDS` | `60` | Ticker/book/funding snapshot cadence |
| `TITAN_CORE_ANALYSIS_INTERVAL_SECONDS` | `300` | Scoring, intelligence, strategy jobs |
| `TITAN_MAX_CORE_ASSETS` | `50` | Deep-research Core limit |
| `TITAN_MAX_WATCHLIST_ASSETS` | `30` | Watchlist limit |

These limits apply to deep research and do not cap ATL monitoring.

## Shared data and independent engines

| Variable | Default | Purpose |
|---|---|---|
| `TITAN_MARKET_DATA_SYNC_INTERVAL_SECONDS` | `60` | Shared candle acquisition cadence |
| `TITAN_FLOOR_SCAN_INTERVAL_SECONDS` | `60` | Legacy setting; no active floor scheduler |
| `TITAN_FLOOR_SCAN_BATCH_SIZE` | `100` | Legacy setting; no active floor scheduler |
| `TITAN_FLOOR_HISTORY_BARS` | `600` | Shared history target, 100–5000 |
| `TITAN_FLOOR_EVALUATION_INTERVAL_SECONDS` | `21600` | Legacy setting; no active floor evaluator |
| `TITAN_MARKET_ANOMALY_INTERVAL_SECONDS` | `60` | Anomaly cadence |
| `TITAN_MARKET_OVERVIEW_INTERVAL_SECONDS` | `300` | Breadth/condition cadence |
| `TITAN_SHORT_TERM_SCAN_INTERVAL_SECONDS` | `120` | Short-term scan cadence |
| `TITAN_SHORT_TERM_MAX_CONTRACTS` | `100` | Short-term universe bound, 1–514 |
| `TITAN_SHORT_TERM_HISTORY_BARS` | `400` | Short-term history, 220–1500 |

ATL rotates through the full eligible universe in worker batches of 15; the legacy floor settings do not schedule a floor engine.

## Telegram

| Variable | Default | Purpose |
|---|---|---|
| `TITAN_TELEGRAM_ENABLED` | `false` | Master delivery switch |
| `TITAN_TELEGRAM_BOT_TOKEN` | empty | Bot token; required when enabled |
| `TITAN_TELEGRAM_CHAT_IDS` | `[]` | Default destination chat IDs |

Category-level settings are stored in `notification_settings` and can be changed
through the API. Categories used include `TRADE_SIGNALS`, `ATL_ALERTS`, and `MARKET_ANOMALIES`; legacy `FLOOR_ALERTS` does not restore the retired engine.

## Pool, rate limiting and interactive gate

Defaults in `core/config.py`: Worker DB pool 6 + 4 overflow, Telegram DB pool 2 + 1 overflow, pool timeout 30s, recycle 1800s; Toobit low-priority budget 900/min, OI batch 171 and staleness 900s. `TITAN_MARKET_DATA_DERIVE_FROM_1M=true`; interactive gate defaults enabled, decision timeout 15 minutes and entry tolerance 50 bps. These are code defaults, not assertions about production overrides. See `Settings` for validation bounds and the complete list.

`TITAN_TELEGRAM_POLLING_ENABLED=true` controls polling when the master Telegram flag is enabled; `TITAN_TELEGRAM_ADMIN_CHAT_IDS` controls admin chats.

## Risk and paper trading

| Variable | Default | Constraint |
|---|---:|---|
| `TITAN_RISK_PER_TRADE` | `0.005` | 0–0.02 |
| `TITAN_MAX_PORTFOLIO_RISK` | `0.03` | 0–0.10 |
| `TITAN_MAX_CONCURRENT_POSITIONS` | `5` | 1–20 |
| `TITAN_MAX_DAILY_LOSS` | `0.02` | 0–0.10 |
| `TITAN_MAX_WEEKLY_LOSS` | `0.05` | 0–0.20 |
| `TITAN_MAX_DRAWDOWN` | `0.10` | 0–0.30 |
| `TITAN_MAX_LEVERAGE` | `3` | 0–10 |
| `TITAN_MAX_POSITION_FRACTION` | `0.20` | 0–1 |
| `TITAN_MIN_LIQUIDATION_DISTANCE` | `0.15` | 0–1 |
| `TITAN_MIN_SIGNAL_SCORE` | `0.6` | 0–1 |
| `TITAN_MIN_RISK_REWARD` | `1.5` | 0–10 |
| `TITAN_DEFAULT_TAKER_FEE_RATE` | `0.0006` | 0–0.01 |
| `TITAN_PAPER_STARTING_BALANCE` | `10000` | Positive |

These settings constrain research/paper behavior. They never enable live trading.

## Safety invariant

`TITAN_TRADING_ENABLED` defaults to `false`, and settings validation raises an
error if it is set to `true`. This build has no live order-routing path.
