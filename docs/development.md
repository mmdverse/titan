# Development Guide

## Project layout

```text
src/titan/
  api/             FastAPI routers and dependencies
  core/            Settings and logging
  db/              SQLAlchemy base, models, sessions
  domain/          Enums and domain values
  exchange/toobit/ Public REST client and schemas
  modules/
    assets/        Asset scoring
    atl/           Historical ATL bootstrap and monitoring
    intelligence/  Indicators, MTF context, regimes
    market_data/   Collection, validation, derivatives, WebSocket
    monitoring/    Anomalies and market overview
    notifications/ Telegram formatting, filtering, delivery
    paper/         Paper execution
    research/      Backtesting, validation, research service
    risk/          Risk constraints and snapshots
    short_term/    Short-term engine and service
    strategies/    Strategy definitions/implementations
    strategy_engine/ Promoted signal generation
    universe/      Discovery, classification, snapshots
  workers/         Jobs, locks, scheduler
  cli.py           Operational command line
  main.py          FastAPI application
migrations/        Alembic revisions
tests/             Unit and integration tests
docs/              Technical documentation
```

The structural floor engine was retired; legacy floor tables and historical reports remain.

## Local workflow

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env  # isolated local environment only
# Confirm the target is an isolated local database before running migrations.
alembic upgrade head
pytest -q
```

Use `make test`, `make lint`, `make format`, `make typecheck`, `make migrate`,
`make api`, and `make worker` as shortcuts.

## Testing strategy

`TITAN_TEST_PG_URL` and `TITAN_TEST_REDIS_URL` must refer exclusively to disposable services; some tests delete records. A skipped test is not a pass. Never provide a production URL.


- **Unit tests:** indicators, validation, universe classification, ATL,
  short-term setups, lifecycle, monitoring, risk, and backtesting.
- **Integration tests:** API routes, strategy engine, paper trading, and mocked
  Toobit client behavior.
- **Fixtures:** temporary isolated databases; never depend on `data/titan.db`.
- **Network:** tests should not require live Toobit access unless explicitly marked.
- **Regression tests:** every production bug should gain a focused test.

Run:

```bash
pytest -q
pytest tests/unit -q
pytest tests/integration -q
pytest --cov=src/titan --cov-report=term-missing
```

## Code quality

```bash
ruff check src tests
ruff format src tests
mypy src
```

- Line length: 110.
- Ruff rules: E, F, I, B, UP, ASYNC.
- Mypy uses the Pydantic plugin.
- Keep engine logic separate from API, persistence, and notification formatting.

## Database changes

1. Modify SQLAlchemy models.
2. Generate a revision:

   ```bash
   alembic revision --autogenerate -m "describe change"
   ```

3. Review the generated SQL/operations manually.
4. Test `alembic upgrade head` on an empty database and on a copy of prior data.
5. Add model/service tests and update [data-model.md](data-model.md).

Never edit a migration already applied in a shared environment.

## Adding an API endpoint

1. Add the route to the appropriate router.
2. Use Pydantic models and explicit bounds for inputs.
3. Keep operational routes under the protected router.
4. Return stable JSON with explicit timestamps and pagination.
5. Add integration tests for success, validation, and authentication.
6. Update [api.md](api.md).

## Adding an engine rule

- Use closed candles only.
- Add a test proving future bars do not change the same historical decision.
- Expose reasons/components rather than only a score.
- Handle missing/stale data explicitly.
- Keep notifications separate from detection.
- Document thresholds and lifecycle semantics.

## Git hygiene

- Do not commit `.env`, tokens, database files, raw data, caches, or `.venv`.
- Keep generated reports intentional and review them before committing.
- Use focused branches and conventional commit messages.
- Run all quality gates before pushing.

## Release checklist

- [ ] Tests, Ruff, and Mypy pass.
- [ ] Migrations upgrade from the previous release.
- [ ] README and relevant docs are current.
- [ ] CHANGELOG is updated.
- [ ] No secrets or local data are staged.
- [ ] Container builds and health check passes.
- [ ] Backup/rollback plan exists for the target environment.
