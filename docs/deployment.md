# Deployment

This is a procedure, not authorization. Push and production deployment require separate explicit owner approvals. Do not enable notifications, expose API, change production configuration or restart services without authorization.

## Reference topology

Compose starts PostgreSQL 17, Redis 7 and the worker; API is in the optional `web` profile and binds the host's loopback port. The worker runs scheduled jobs and, if configured, a Telegram long-polling thread. Redis is configured without AOF/RDB persistence and uses `allkeys-lru`; it stores ephemeral limiter state. Worker healthcheck tests event-loop heartbeat, not end-to-end data freshness or notification delivery. PostgreSQL has persistent storage and a healthcheck. See `docker-compose.yml` for actual settings.

Image uses Python 3.12 and a non-root user. Dependencies use version ranges, not a fully pinned lockfile; a fresh build can resolve differently. Production settings require PostgreSQL and a non-default admin key even when API is not exposed. Never place credentials in Git or logs. `.env.example` contains examples only.

## Controlled change

1. Confirm authorization, target host identity using a separately verified SSH host key, actual deployed code/image, configuration and migration state; never disable host-key validation.
2. Capture a current, verified backup and identify an isolated restore target. Record active state and a rollback plan, including schema compatibility and potential data loss; do not assume a code-only rollback handles migrations.
3. Test changes and migrations on an isolated representative environment. Build an identifiable image and preserve the previous rollback image.
4. Apply the approved migration and deployment using a planned maintenance window. Do not expose API or alter notification categories as an incidental action.
5. Check worker health, job results, ingestion freshness, ATL coverage, delivery/outbox, database, resource pressure and logs. A container marked healthy alone is insufficient. Report findings and any rollback explicitly.

Historical production evidence is in [DEPLOYMENT_LOG.md](../DEPLOYMENT_LOG.md); it is not a live status. See [ROLLBACK_GUIDE.md](../ROLLBACK_GUIDE.md) before recovery. Retention is active in code and may delete older data on schedule; see [data-model.md](data-model.md).
