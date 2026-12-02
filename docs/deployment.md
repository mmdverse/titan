# Deployment

## Reference topology

```text
Internet/clients
      |
   TLS reverse proxy (nginx, Caddy, cloud LB)
      |
  TITAN API  ---- PostgreSQL 17
      |             |
      +---------- Redis 7
                    |
               TITAN worker
```

The API and worker are separate processes. Only the API should be exposed, and
only through a TLS-terminating proxy.

## Docker Compose quick deployment

```bash
cp .env.example .env
# Edit .env:
#   TITAN_ENVIRONMENT=production
#   TITAN_ADMIN_API_KEY=<long random secret>
#   POSTGRES_PASSWORD=<long random secret>
#   TITAN_TELEGRAM_* if required

docker compose up --build -d
docker compose ps
docker compose logs -f api worker
```

Compose supplies:

- PostgreSQL 17 with a persistent volume and health check.
- Redis 7 with append-only persistence.
- API with a container health check.
- Worker using the same image and database.

The image runs as UID 10001 and does not include tests, docs, `.env`, or local
market data because of `.dockerignore`.

## Production environment requirements

When `TITAN_ENVIRONMENT=production`:

- `TITAN_DATABASE_URL` must start with `postgresql+`.
- `TITAN_ADMIN_API_KEY` must not be empty or the development placeholder.
- OpenAPI `/docs` is disabled by the application.
- Logs are emitted as JSON.

Also configure:

- `TITAN_CORS_ORIGINS` with exact HTTPS origins.
- A strong `POSTGRES_PASSWORD` used by both Compose and the database URL.
- Telegram credentials only if delivery is required.
- Host firewall rules that expose only the reverse proxy.

## Database migration

Run migrations as a controlled deployment step before starting new application
code:

```bash
# Local/venv
alembic upgrade head

# Container example
docker compose run --rm api python -m alembic upgrade head
```

Back up PostgreSQL before migrating. Do not use `create_all` as a production
substitute for Alembic.

## Reverse proxy requirements

- TLS 1.2+ and automatic certificate renewal.
- Request body limits appropriate for small JSON payloads.
- Proxy read timeout long enough for manual scan endpoints, or disable those
  endpoints at the edge and rely on the worker.
- Security headers and access logs with secrets/query tokens redacted.
- IP allowlists or VPN/SSO for administrative access where possible.
- Redis/edge rate limiting for multi-process deployments.

## Scaling notes

- The API can scale horizontally if it shares PostgreSQL and uses external rate limiting.
- The worker uses database locks; extra workers provide failover, not duplicate execution.
- Keep `toobit_max_concurrency` and request budgets within exchange limits.
- Full-market 1-minute acquisition is the dominant load. Scale database I/O and
  network capacity before increasing universe/batch sizes.
- Prefer bounded batches and rotation over one very large request.

## Health and observability

- Public liveness/readiness: `GET /api/v1/health`.
- Authenticated status: `GET /api/v1/system/status`.
- Job history: `GET /api/v1/system/jobs`.
- Container health check uses the public health endpoint.
- Alert on repeated failed jobs, stale candles/tickers, disk pressure, and
  notification failures.

## Upgrade procedure

1. Read `CHANGELOG.md` and migration notes.
2. Back up PostgreSQL and verify the backup is restorable.
3. Pull/build the new image.
4. Run `alembic upgrade head`.
5. Restart API and worker.
6. Verify health, job runs, data freshness, and a bounded manual scan.
7. Roll back application code only with a database-compatible plan; do not
   blindly downgrade migrations containing new data.

## Production smoke test

```bash
curl -fsS https://titan.example.com/api/v1/health
curl -fsS -H "X-API-Key: $TITAN_ADMIN_API_KEY" \
  https://titan.example.com/api/v1/market/monitor/summary
curl -fsS -H "X-API-Key: $TITAN_ADMIN_API_KEY" \
  https://titan.example.com/api/v1/system/jobs?limit=10
```
