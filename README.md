# TITAN — Autonomous Futures Intelligence

TITAN is a **signal-only** market-intelligence and research platform for Toobit USDT-margined perpetual futures. It discovers the exchange universe, validates public market data, runs three independent monitoring engines, researches causal strategies, and simulates execution with paper trading.

> **Risk notice:** TITAN does not provide financial advice, does not guarantee any floor or profit, and does not implement live order placement, account access, or withdrawals. Backtests and paper results are evidence to inspect—not promises of future performance.

## Capabilities

| Engine | Scope | Output |
|---|---|---|
| Short-term futures scenarios | Liquid crypto perpetuals, 1m–4h | Explainable LONG/SHORT setups with entry zone, stop, TP1–TP3, score, and lifecycle |
| Full-market floor discovery | Every eligible crypto perpetual, independent of Core/Watchlist | Causal floor levels, multi-timeframe confluence, lifecycle stages, and alerts |
| General market monitoring | Market-wide and per-contract | Breadth, market conditions, abnormal moves, volume/funding/OI/spread anomalies |
| Strategy research and paper trading | Promoted strategy assignments only | Event-driven backtests, chronological validation, signal lifecycle, and simulated trades |

Non-crypto and RWA instruments are classified from exchange metadata and excluded from crypto monitoring. A floor alert is an analytical observation, **not a definitive buy signal**.

## Architecture at a glance

```mermaid
flowchart LR
    T[Toobit public REST/WebSocket] --> C[Collector and validator]
    C --> DB[(Shared market store)]
    DB --> S[Short-term engine]
    DB --> F[Full-market floor engine]
    DB --> M[Market monitoring]
    DB --> R[Research and backtesting]
    R --> V[Chronological validation]
    V --> P[Promoted assignments]
    P --> PS[Validated strategy signals]
    P --> PT[Paper trading]
    S --> N[Notification router]
    F --> N
    M --> N
    PS --> N
    N --> TG[Telegram]
    DB --> API[FastAPI]
    API --> D[Dashboard/API clients]
```

All engines read the same validated candles from `market_candles`; they do not maintain private data downloads. Floor monitoring rotates through the full eligible universe rather than stopping at a Top-50 list.

## Quick start

### Prerequisites

- Python 3.12+
- A shell with `make` (optional, but convenient)
- PostgreSQL 17 and Redis 7 for the reference production stack

### Local development

```bash
cd titan
python -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env

# Create the schema
alembic upgrade head

# Discover the real universe and capture a public market snapshot
python -m titan.cli scan

# Start the API and dashboard
uvicorn titan.main:app --host 0.0.0.0 --port 8000 --reload
```

Open `http://localhost:8000/dashboard` or `http://localhost:8000/docs`. Protected endpoints require `X-API-Key: <TITAN_ADMIN_API_KEY>` or `Authorization: Bearer <key>`.

Run the worker in a second terminal:

```bash
python -m titan.cli worker
```

### Docker Compose

```bash
cp .env.example .env
# Set a strong TITAN_ADMIN_API_KEY and POSTGRES_PASSWORD before shared deployment.
docker compose up --build
```

The API listens on port `8000`. The Compose stack starts PostgreSQL, Redis, the API, and the worker.

## Independent engine commands

```bash
# Acquire shared closed candles for all engines
python -m titan.cli shared-sync --timeframes 1m,3m,5m,15m,30m,1h,4h,1d --bars 600

# Full-market floor rotation (batch size is not a universe ceiling)
python -m titan.cli floor-scan --batch-size 100 --after-id 0

# Independent short-term scenarios
python -m titan.cli short-term-scan

# General market monitoring
python -m titan.cli anomaly-scan
python -m titan.cli market-overview

# Causal historical floor replay
python -m titan.cli floor-evaluate --symbol BTC-SWAP-USDT --timeframe 1h --bars 600
```

See the [CLI reference](docs/operations.md#cli-reference) for the complete command list.

## API overview

| Area | Base paths |
|---|---|
| System | `/api/v1/health`, `/api/v1/system/status`, `/api/v1/system/jobs` |
| Market and universe | `/api/v1/universe`, `/api/v1/assets`, `/api/v1/candles/{symbol}`, `/api/v1/intelligence/{symbol}` |
| Short-term engine | `/api/v1/short-term/settings`, `/api/v1/short-term/signals`, `/api/v1/short-term/summary` |
| Floor engine | `/api/v1/floors/levels`, `/api/v1/floors/alerts`, `/api/v1/floors/settings`, `/api/v1/floors/evaluations` |
| Market monitoring | `/api/v1/market/monitor`, `/api/v1/market/anomalies`, `/api/v1/market/overview`, `/api/v1/market/conditions` |
| Research and paper | `/api/v1/strategies`, `/api/v1/backtests`, `/api/v1/validation`, `/api/v1/signals`, `/api/v1/paper/*` |
| Notifications | `/api/v1/notifications/settings` |

Full request/response notes are in [docs/api.md](docs/api.md). OpenAPI is available at `/docs` outside production.

## Documentation

- [Project handbook and cross-session handover (Persian)](docs/PROJECT_HANDBOOK_FA.md)
- [Documentation index](docs/index.md)
- [Getting started](docs/getting-started.md)
- [Architecture](docs/architecture.md)
- [Engine behavior](docs/engines.md)
- [Configuration reference](docs/configuration.md)
- [API reference](docs/api.md)
- [Data model](docs/data-model.md)
- [Operations and CLI](docs/operations.md)
- [Deployment](docs/deployment.md)
- [Security](docs/security.md)
- [Research methodology and limitations](docs/research-methodology.md)
- [Development guide](docs/development.md)
- [Architecture decision records](docs/adr/)
- [Executed reports](docs/reports/)

## Quality gates

```bash
pytest -q
ruff check src tests
ruff format --check src tests
mypy src
```

Last workspace verification (after the resource-audit edits): **100 tests passing**, Ruff clean, Mypy clean, and Alembic head `f4a2c7d91e30`. Tests use isolated temporary databases; production data is not required. Re-run the quality gates after any subsequent code or migration change.

## Safety boundaries

- Public Toobit market-data endpoints only.
- No exchange order, account, withdrawal, transfer, or private WebSocket implementation.
- `TITAN_TRADING_ENABLED` cannot be enabled in this build.
- Stale or invalid candles block signal generation.
- Floor and short-term scores are uncalibrated analytical scores, not probabilities.
- Secrets are environment-only and must never be committed.

## License

Proprietary. See [LICENSE](LICENSE).
