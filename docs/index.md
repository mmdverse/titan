# TITAN Documentation

This directory is the authoritative technical documentation for TITAN. The
[README](../README.md) is the product entry point; these pages describe behavior,
operations, and extension points in depth.

## Reading paths

### New operator

1. [Getting started](getting-started.md)
2. [Configuration](configuration.md)
3. [Operations](operations.md)
4. [Deployment](deployment.md)
5. [Security](security.md)

### Integrator

1. [API reference](api.md)
2. [Data model](data-model.md)
3. [Engine behavior](engines.md)

### Researcher or contributor

1. [Research methodology](research-methodology.md)
2. [Architecture](architecture.md)
3. [Development guide](development.md)
4. [Executed reports](reports/)

## System map

```text
Toobit public data
       |
       v
Universe + snapshot + candle collector
       |
       v
Validation / normalization / shared market store
       |
       +--------------------+---------------------+-------------------+
       |                    |                     |                   |
       v                    v                     v                   v
Short-term engine    Floor engine        Market monitoring     Research pipeline
       |                    |                     |                   |
       +--------------------+---------------------+                   v
                            |                                  Validation / promotion
                            v                                         |
                     Notification router                    Strategy signals + paper
                            |
                            v
                         Telegram
```

## Non-negotiable invariants

- Detection uses closed candles only.
- Historical replay uses truncated prefixes; future bars are reserved for outcomes.
- The three monitoring engines are independent of strategy promotion.
- Floor monitoring is not restricted to Core, Watchlist, or a fixed Top-N.
- Non-crypto/RWA instruments do not enter crypto monitoring.
- Invalid/stale data blocks or is explicitly excluded from calculations.
- There is no live order-routing implementation.

## Current verified baseline

- Python 3.12+
- 75 automated tests
- Ruff lint/format clean
- Mypy clean
- Alembic head: `919792e09556`
- Live public-data smoke test on 2026-12-02: 797 raw Toobit contracts,
  514 monitorable crypto perpetuals, 283 excluded non-crypto/RWA instruments.

The smoke test used a temporary database and a bounded batch; it was not a
full-market soak test. See the [expanded-engine report](reports/2026-12-02-expanded-engines.md).
