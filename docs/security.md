# Security

## Threat model and scope

TITAN handles public market data, operational credentials, and proprietary
research logic. The primary risks are credential leakage, unauthorized manual
job execution, data exhaustion, accidental exposure of the admin API, and
misinterpretation of analytical output as financial advice.

## Signal-only boundary

- No live order, account, transfer, withdrawal, or private WebSocket implementation.
- `TITAN_TRADING_ENABLED=true` is rejected by configuration validation.
- Research and paper execution are the only execution-like paths.
- Public market-data access does not require exchange trading permissions.

## Authentication and authorization

- All operational API routes require `X-API-Key` or bearer credentials.
- `/api/v1/health` is public; the HTML pages `/` and `/dashboard` are also served without API authentication. Do not expose the web service without explicit approval and appropriate network protection.
- Use a unique high-entropy admin key per environment.
- Rotate keys after staff changes, suspected exposure, or accidental logging.
- Restrict network access even with authentication enabled.

## Secret management

- `.env`, `.env.*` (except `.env.example`), `secrets/`, databases, and logs are Git-ignored.
- Prefer a platform secret manager over long-lived files in production.
- Never place credentials in command lines captured by shared logs, screenshots,
  issue trackers, or chat.
- Redact `Authorization`, `X-API-Key`, Telegram tokens, and database URLs at the proxy.
- If a token is exposed, revoke/rotate it immediately; deleting a Git commit is not enough.

## Application controls

- Pydantic validation constrains settings and request bodies.
- SQLAlchemy expressions are parameterized.
- Security headers include `X-Content-Type-Options`, `X-Frame-Options`, and
  `Referrer-Policy`.
- Production requires PostgreSQL and a strong admin key.
- CORS origins are explicit and should be narrowed to real clients.
- The development rate limiter is per-process and is not a complete DDoS defense.

## Data integrity

- Closed-candle validation blocks malformed or stale inputs.
- Shared acquisition avoids inconsistent private copies across engines.
- Causal research should be tested against look-ahead and future-bar leakage.
- Database uniqueness constraints protect candle and alert identities.
- Per-contract savepoints isolate failures without inventing missing data.

## Dependency and container hygiene

- Pin compatible ranges in `pyproject.toml` and rebuild regularly for patches.
- Run dependency and image scanning in CI/CD.
- Use the non-root container user supplied by the Dockerfile.
- Keep PostgreSQL and Redis on private networks with authentication.
- Back up PostgreSQL and test restore procedures.

## Financial-safety disclosures

- Short-term scores are uncalibrated.
- An ATL observation or breach is not a guaranteed reversal.
- Alerts can be delayed, missing, duplicated across state changes, or affected by
  exchange/data outages.
- OHLC data cannot reveal intrabar event ordering.
- Operators must independently validate suitability and risk before any action.

## Incident response

1. Disable external access or rotate the admin key.
2. Stop the worker if erroneous notifications or data writes continue.
3. Preserve logs, job runs, and database evidence.
4. Revoke exposed Telegram/GitHub/exchange credentials at their providers.
5. Restore from a known-good backup if integrity is uncertain.
6. Document root cause and add a regression test before re-enabling service.
