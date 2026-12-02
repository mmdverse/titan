# Security Policy

## Supported deployment model

TITAN is designed as a private, signal-only service. Do not expose it directly to
the public internet without a TLS reverse proxy, strong admin credentials,
network restrictions, and centralized rate limiting.

## Reporting a vulnerability

Report security issues privately to the repository owner. Do not open a public
issue containing exploit details, credentials, tokens, or user data.

## Secret handling

- Store secrets only in `.env` or a secret manager.
- Never commit `.env`, exchange keys, Telegram tokens, GitHub tokens, or database dumps.
- Rotate any credential that appears in logs, shell history, screenshots, or chat.
- Use a unique `TITAN_ADMIN_API_KEY` in every shared environment.
- The application does not need exchange trading or withdrawal permissions.

## Production hardening

- Set `TITAN_ENVIRONMENT=production`; this requires PostgreSQL and a strong admin key.
- Terminate TLS at a trusted reverse proxy and restrict CORS origins.
- Replace the in-process rate limiter with Redis/edge limiting for multi-process deployments.
- Disable public `/docs` (the application does this automatically in production).
- Back up PostgreSQL, test restores, and monitor worker failures and stale data.
- Review dependencies and container images regularly.

See [docs/security.md](docs/security.md) and [docs/deployment.md](docs/deployment.md).
