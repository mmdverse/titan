# API Reference

Base URL: `http://localhost:8000/api/v1`

## Authentication

Only `/health` is public. Operational endpoints require one of:

```http
X-API-Key: <TITAN_ADMIN_API_KEY>
```

or:

```http
Authorization: Bearer <TITAN_ADMIN_API_KEY>
```

Responses include `X-Request-ID` and `X-Process-Time-Ms`. The development
rate limiter allows 120 requests/minute/IP; production multi-process deployments
should enforce limits at Redis or the edge.

## Common conventions

- Timestamps are ISO 8601, normally UTC.
- Decimal values may be serialized as strings to preserve precision.
- Paginated endpoints accept `page` and `page_size` and return `total`.
- Manual scan endpoints can be long-running; prefer worker schedules in production.
- `POST` scan endpoints trigger real public-data work and should be protected accordingly.

## System

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Public health, database status, mode |
| GET | `/system/status` | Universe, signals, strategies, last job, recent errors |
| GET | `/system/jobs?limit=50` | Recent job runs |

## Universe and market data

| Method | Path | Purpose |
|---|---|---|
| GET | `/universe` | Discovered contracts and classification |
| GET | `/top50` | Deep-research top assets |
| GET | `/watchlist` | Deep-research watchlist |
| GET | `/assets` | Asset intelligence list |
| GET | `/assets/{symbol}` | Asset detail |
| GET | `/candles/{symbol}` | Stored candles |
| POST | `/universe/scan` | Discover universe and capture snapshot |
| POST | `/candles/sync` | Synchronize requested candles |
| GET | `/intelligence/{symbol}` | Multi-timeframe intelligence |

## Short-term engine

| Method | Path | Purpose |
|---|---|---|
| GET | `/short-term/settings` | Read engine settings |
| PUT | `/short-term/settings` | Update enabled, score, R:R, timeframes, cooldown, liquidity filters |
| GET | `/short-term/signals` | Filter by symbol, direction, timeframe, status, setup, score; `active_only=true` |
| GET | `/short-term/signals/{signal_id}` | Signal detail |
| POST | `/short-term/scan` | Run lifecycle update and a market scan; optional `timeframes` body |
| GET | `/short-term/summary` | Counts by status/direction and engine settings |

Example settings update:

```bash
curl -X PUT -H "X-API-Key: $TITAN_ADMIN_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"min_score":72,"timeframes":["5m","15m","1h"],"cooldown_minutes":45}' \
  http://localhost:8000/api/v1/short-term/settings
```

## Floor engine

| Method | Path | Purpose |
|---|---|---|
| GET | `/floors/presets` | SENSITIVE, BALANCED, STRICT presets |
| GET | `/floors/settings` | Active floor profile and filters |
| PUT | `/floors/settings` | Update custom floor settings |
| POST | `/floors/settings/preset/{name}` | Apply a preset |
| GET | `/floors/levels` | Active floor levels and score components |
| GET | `/floors/alerts` | Alerts with stage/status/timeframe filters |
| GET | `/floors/alerts/{alert_id}` | Alert detail |
| POST | `/floors/alerts/{alert_id}/close` | Close an alert manually |
| POST | `/floors/scan` | Scan a rotating batch; optional timeframes and batch size |
| POST | `/market/shared-sync` | Acquire shared candles for all engines |
| GET | `/floors/evaluations` | Historical evaluation runs |
| POST | `/floors/evaluate/{symbol}` | Evaluate one symbol causally |
| GET | `/market/monitor` | Combined market-monitor view |
| GET | `/market/monitor/summary` | Full-market coverage summary |
| GET | `/market/anomalies` | Per-contract anomalies |
| GET | `/notifications/settings` | Category notification settings |
| PUT | `/notifications/settings/{category}` | Update category delivery/filter settings |

Alert stages: `APPROACHING`, `TOUCHED`, `PROBABLE_FLOOR`,
`CONFIRMED_REVERSAL`, `BROKEN`.

## Market monitoring

| Method | Path | Purpose |
|---|---|---|
| GET | `/market/overview` | Latest breadth snapshot |
| GET | `/market/overview/history?limit=100` | Historical breadth snapshots |
| GET | `/market/conditions?condition_type=...` | Market-wide conditions |
| POST | `/market/overview/capture` | Capture a snapshot now |

## Research, strategies, and paper

| Method | Path | Purpose |
|---|---|---|
| GET | `/strategies` | Strategy definitions |
| GET | `/strategies/assignments` | Promoted assignments |
| GET | `/signals` | Validated strategy signals |
| GET | `/backtests` | Backtest runs |
| GET | `/validation` | Validation results |
| GET | `/paper/account` | Paper account state |
| GET | `/paper/trades` | Simulated trades |
| GET | `/risk/snapshot` | Portfolio risk snapshot |
| GET | `/dashboard` | Dashboard payload |

## Error behavior

| Status | Meaning |
|---|---|
| 401 | Missing or invalid admin credential |
| 404 | Requested entity not found |
| 422 | Invalid query/body/settings |
| 429 | Development rate limit exceeded |
| 500 | Unexpected server error; inspect structured logs and `job_runs` |

Production disables `/docs`; use this reference or a generated OpenAPI artifact
from a non-production environment.
