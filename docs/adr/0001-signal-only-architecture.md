# ADR 0001: Signal-only architecture

- Status: Accepted
- Date: 2026-12-02

## Context

TITAN performs market research and generates alerts. Live order routing would
increase financial, security, and operational risk and is not required for the
research mission.

## Decision

The system will not implement exchange order placement, account access,
transfers, withdrawals, or private trading WebSockets. Configuration rejects
`TITAN_TRADING_ENABLED=true`. Paper trading is the only execution simulator.

## Consequences

- Public market-data credentials are sufficient; no trading permissions are needed.
- Strategy and alert outputs cannot directly cause financial loss through the app.
- Any future execution proposal requires a new ADR, threat model, and explicit approval.
