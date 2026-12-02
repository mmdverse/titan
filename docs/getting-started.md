# Getting Started

## 1. Prerequisites

- Python 3.12 or newer.
- `pip` and a virtual environment.
- SQLite for local development (included with Python).
- PostgreSQL 17 for production.
- Redis 7 for the reference Compose deployment.
- Outbound HTTPS access to `https://api.toobit.com`.

No exchange API key is required for market data. Do not create or configure a
key with order, account, transfer, or withdrawal permissions.

## 2. Install

```bash
cd titan
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install --upgrade pip
pip install -e '.[dev]'
cp .env.example .env
```

Set at least `TITAN_ADMIN_API_KEY` before exposing the API beyond your machine.

## 3. Create the schema

```bash
alembic upgrade head
```

For a throwaway SQLite database:

```bash
export TITAN_DATABASE_URL='sqlite+aiosqlite:////tmp/titan-dev.db'
alembic upgrade head
```

## 4. Discover the universe

```bash
python -m titan.cli scan --skip-open-interest
```

This calls public Toobit endpoints, stores contract metadata, classifies
crypto versus non-crypto/RWA instruments, and captures the latest ticker
snapshot. Remove `--skip-open-interest` when you also want open-interest
observations for the deep-research universe.

## 5. Backfill a small, bounded dataset

Start with one liquid contract rather than the entire market:

```bash
python -m titan.cli backfill \
  --symbols BTC-SWAP-USDT \
  --timeframes 1m,3m,5m,15m,30m,1h,4h,1d \
  --bars 600
```

Then run the independent engines:

```bash
python -m titan.cli short-term-scan
python -m titan.cli floor-scan --batch-size 5 --after-id 0
python -m titan.cli anomaly-scan
python -m titan.cli market-overview
```

## 6. Start the API

```bash
uvicorn titan.main:app --host 0.0.0.0 --port 8000 --reload
```

- Dashboard: `http://localhost:8000/dashboard`
- Health: `http://localhost:8000/api/v1/health`
- OpenAPI (non-production): `http://localhost:8000/docs`

Authenticated example:

```bash
curl -H "X-API-Key: $TITAN_ADMIN_API_KEY" \
  http://localhost:8000/api/v1/market/monitor/summary
```

## 7. Start scheduled operation

```bash
python -m titan.cli worker
```

The worker discovers the universe, captures tickers, synchronizes shared
candles, rotates floor scans, computes short-term scenarios, monitors market
conditions, runs research jobs, and performs retention. See
[operations](operations.md).

## 8. Verify the installation

```bash
pytest -q
ruff check src tests
ruff format --check src tests
mypy src
```

Expected baseline: 75 tests passing and no lint/type errors.

## First-run checklist

- [ ] `.env` is not committed.
- [ ] Admin key is unique and strong.
- [ ] `alembic upgrade head` succeeds.
- [ ] `scan` discovers contracts and tickers.
- [ ] Backfilled candles pass validation.
- [ ] `/api/v1/health` reports `database: ok`.
- [ ] Worker jobs complete without repeated failures.
- [ ] Telegram remains disabled until credentials and filters are reviewed.
