# TITAN Documentation

This directory is the authoritative technical documentation for TITAN. The
[README](../README.md) is the product entry point; these pages describe behavior,
operations, and extension points in depth.

## Session handover / project map

- [جامع پروژه و راهنمای تحویل TITAN (فارسی)](PROJECT_HANDBOOK_FA.md) — start here when continuing work in a new session. It records scope, architecture, safety rules, current worktree, unresolved risks, test commands, and deployment limitations.
- [Executed reports](reports/) — evidence and reports for completed research/operations. These do not override the live source code or current `git status`.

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

## Current workspace verification

- Python 3.12+
- 100 automated tests passed after the resource-audit code changes (documentation edits do not affect tests)
- Ruff lint clean
- Mypy clean
- Current workspace Alembic head: `f4a2c7d91e30` (new duplicate-index migration is **not deployed**)
- These are local workspace checks, not production measurements or a production migration.
- Live public-data smoke test on 2026-12-02: 797 raw Toobit contracts,
  514 monitorable crypto perpetuals, 283 excluded non-crypto/RWA instruments.

The smoke test used a temporary database and a bounded batch; it was not a
full-market soak test. See the [expanded-engine report](reports/2026-12-02-expanded-engines.md).
