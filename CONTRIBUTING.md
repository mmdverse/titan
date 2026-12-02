# Contributing to TITAN

## Development setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env
alembic upgrade head
pytest -q
```

## Branch and commit conventions

- Create a focused branch from `main`.
- Keep commits small and use conventional prefixes: `feat:`, `fix:`, `docs:`,
  `refactor:`, `test:`, `chore:`.
- Never commit `.env`, API tokens, database files, exchange credentials, or
  generated market data.
- Update documentation and tests with behavior changes.

## Required checks

```bash
ruff check src tests
ruff format --check src tests
mypy src
pytest -q
```

## Design rules

1. Signal-only: do not add private exchange order/account/withdrawal paths.
2. Closed candles only for detection; no look-ahead or repainting pivots.
3. Floor, short-term, monitoring, and validated-strategy engines stay independent.
4. Shared market data is acquired once and read by all engines.
5. Invalid or stale data blocks signals rather than being silently repaired by invention.
6. Scores must not be presented as calibrated probabilities without evidence.
7. Database changes require an Alembic migration and an upgrade test.

## Pull request checklist

- [ ] Tests added or updated.
- [ ] All quality gates pass.
- [ ] Migration included when models change.
- [ ] API/CLI documentation updated.
- [ ] Risk and data-quality implications documented.
- [ ] No secrets or generated artifacts included.
