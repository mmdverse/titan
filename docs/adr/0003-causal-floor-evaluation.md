# ADR 0003: Causal floor detection and replay

- Status: Historical/superseded for the retired structural floor engine (`b998be7`); its detector and replay commands are no longer present. This is not a description of the current ATL engine.
- Date: 2026-12-02

## Context

Floor and pivot analysis is especially vulnerable to look-ahead bias: a pivot is
only knowable after right-side confirmation, and historical plots often backdate
it to its origin.

## Decision

Emit swing pivots only on confirmation bars. Preserve origin and confirmation as
separate timestamps. Historical evaluation must call the production detector on
truncated prefixes and reserve future bars exclusively for outcome measurement.

## Consequences

- Historical results are more realistic and auditable.
- A detected floor can appear later than its visual origin.
- Replay does not reconstruct historical cross-timeframe cluster membership.
- Intrabar outcome ordering remains uncertain and is handled conservatively.
