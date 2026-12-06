# ADR 0002: Shared market data with independent engines

- Status: Historical; shared data decision remains relevant, but structural floor discovery was retired in `b998be7` and replaced in current monitoring scope by independent historical ATL. See [current architecture](../architecture.md).
- Date: 2026-12-02

## Context

Short-term signals, floor discovery, and market monitoring need overlapping
candles. Independent downloads would multiply rate-limit usage and create
inconsistent versions of the same market history. At the same time, coupling
their decisions to the deep-research Core universe would miss most of the market.

## Decision

Acquire and validate candles once into `market_candles`. Keep decision logic,
settings, lifecycles, and notifications independent. Floor discovery rotates
through every eligible crypto perpetual and never depends on Core/Watchlist
membership.

## Consequences

- Lower API usage and consistent inputs.
- A data-quality issue can affect multiple engines, so validation and freshness
  checks are mandatory.
- Full-market acquisition requires bounded batches, rotation, and operational monitoring.
- Engines can evolve without changing the acquisition contract.
