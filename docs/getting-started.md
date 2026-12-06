# Getting started safely

For local development use Python 3.12+ and an isolated database. PostgreSQL 17 and Redis 7 are used by the reference production stack; SQLite is suitable for many local tests. Never use production credentials for a local test.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
pytest -q
ruff check src tests
mypy src
alembic heads
python -m titan.cli --help
```

PostgreSQL/Redis tests may skip unless disposable service URLs are configured; a skipped test is not a pass. `alembic upgrade head` writes to the configured database: only use it after verifying an isolated target and reviewing the migration. CLI commands such as `scan`, `shared-sync`, `retention`, `worker` and `bot` can contact external services, mutate data or send messages depending on configuration. Do not execute against production or enable Telegram without permission. `.env.example` is a template; never commit real secrets.

The API/dashboard are optional and must not be exposed in production without explicit approval. The old `floor-scan` and `floor-evaluate` commands no longer exist. See [operations](operations.md), [engines](engines.md) and [data model](data-model.md).
