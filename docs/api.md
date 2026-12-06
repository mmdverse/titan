# API Reference

Base URL: `http://localhost:8000/api/v1`

## Authentication

The `/api/v1/health` route is public. Operational API endpoints require one of:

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

The HTML pages `/` and `/dashboard` are also served without API authentication; do not expose the API/web profile without explicit approval and appropriate protections.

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
| GET | `/market/universe` | Discovered contracts and classification |
| GET | `/market/top50` | Deep-research top assets |
| GET | `/market/watchlist` | Deep-research watchlist |
| GET | `/market/assets` | Asset intelligence list |
| GET | `/market/assets/{symbol}` | Asset detail |
| GET | `/market/candles/{symbol}` | Stored candles |
| POST | `/market/universe/scan` | Discover universe and capture snapshot |
| POST | `/market/candles/sync` | Synchronize requested candles |
| GET | `/market/intelligence/{symbol}` | Multi-timeframe intelligence |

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

## Shared monitoring and notification settings

The former `/floors/*` routes are retired. These routes remain:

| Method | Path | Purpose |
|---|---|---|
| POST | `/market/shared-sync` | Acquire shared market data |
| GET | `/market/monitor` | Combined monitoring view |
| GET | `/market/monitor/summary` | Monitoring summary |
| GET | `/market/anomalies` | Per-contract anomalies |
| GET | `/notifications/settings` | Category settings |
| PUT | `/notifications/settings/{category}` | Change category settings |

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
