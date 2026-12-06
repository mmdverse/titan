# Deployment

This is a procedure, not a grant of authority. Follow the owner’s current authorization; never activate experimental notifications or live trading, or expose the API incidentally.

## Reference topology

Compose starts PostgreSQL 17, Redis 7 and the worker; API is in the optional `web` profile and binds the host's loopback port. The worker runs scheduled jobs and, if configured, a Telegram long-polling thread. Redis is configured without AOF/RDB persistence and uses `allkeys-lru`; it stores ephemeral limiter state. Worker healthcheck tests event-loop heartbeat, not end-to-end data freshness or notification delivery. PostgreSQL has persistent storage and a healthcheck. See `docker-compose.yml` for actual settings.

Image uses Python 3.12 and a non-root user. Dependencies use version ranges, not a fully pinned lockfile; a fresh build can resolve differently. Production settings require PostgreSQL and a non-default admin key even when API is not exposed. Never place credentials in Git or logs. `.env.example` contains examples only.

## Controlled change

1. Confirm authorization, target host identity using a separately verified SSH host key, actual deployed code/image, configuration and migration state; never disable host-key validation.
2. Record the current image, source, configuration and rollback plan. An ordinary reversible code change does not require a fresh full DB backup. For destructive migrations, deletion/conversion or changes that cannot be reversed via Git, inspect available disk and suitable backups, then create one needed backup and check integrity/catalog. A catalog check is not proof of a full restore; do not assume code rollback handles schema changes.
3. Test changes and migrations on an isolated representative environment. Build an identifiable image and preserve the previous rollback image.
4. Apply the approved migration and deployment using a planned maintenance window. Do not expose API or alter notification categories as an incidental action.
5. Check worker health, job results, ingestion freshness, ATL coverage, delivery/outbox, database, resource pressure and logs. A container marked healthy alone is insufficient. Report findings and any rollback explicitly.

Historical production evidence is in [DEPLOYMENT_LOG.md](../DEPLOYMENT_LOG.md); it is not a live status. See [ROLLBACK_GUIDE.md](../ROLLBACK_GUIDE.md) before recovery. Retention is active in code and may delete older data on schedule; see [data-model.md](data-model.md).
