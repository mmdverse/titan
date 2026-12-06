# TITAN Telegram Alert Quality Audit — 2026-12-02

> **Historical report:** Findings and implementation status refer to the date and revision described below; current behavior may differ. See [current handbook](../PROJECT_HANDBOOK_FA.md).

## Safety status

- Outbound notification categories remain disabled in the production database.
- The short-term signal engine and floor engine remain paused.
- The worker and Telegram command bot remain up; read-only/admin commands do not send market alerts.
- No notification or engine was re-enabled during this audit.
- The landing page, Nginx, and the existing public web ports were not changed.

## Why the earlier message flood happened

1. Alert delivery was enabled against a historical database containing tens of thousands of old floor-alert records. A scan produced hundreds of alert candidates in one run.
2. Alerts were produced for individual floor-level rows/timeframes rather than one consolidated event per symbol/price zone. Several nearby levels could therefore announce the same market move separately.
3. Floor lifecycle detection includes `BROKEN` as a stage. A break is not a support/reversal alert, and must not be sent as a floor opportunity.
4. Telegram rate limits were hit during burst delivery. Previously failed messages were also eligible for retry. Retry records have now been capped so old failures do not replay indefinitely.
5. The previous historical evaluator reports a 100% future-break rate for rows already labeled `BROKEN`; this is a tautological classification, not evidence of performance. Do not use that metric to justify enabling alerts.

## Bounded historical replay

Ran the existing causal truncated-prefix evaluator over six highest-volume stored perpetuals, on 1h and 4h candles, using 180 evaluation bars, 12-bar outcome horizon, every sixth bar, and the `STRICT` candidate preset. This is a diagnostic sample, not a publishable backtest: it does not include fees/slippage, a fixed portfolio/risk model, independent train/test periods, or reconstructed multi-timeframe confluence.

Illustrative `CONFIRMED_REVERSAL` subset results:

| Market / timeframe | Samples | Reversal rate | Mean return at 12 bars |
|---|---:|---:|---:|
| BTC-SWAP-USDT · 1h | 8 | 37.5% | -0.63% |
| BTC-SWAP-USDT · 4h | 4 | 50.0% | -1.03% |
| ETH-SWAP-USDT · 1h | 6 | 16.7% | -1.42% |
| ETH-SWAP-USDT · 4h | 7 | 42.9% | -3.60% |
| SOL-SWAP-USDT · 1h | 6 | 0.0% | -2.27% |
| XRP-SWAP-USDT · 1h | 6 | 0.0% | -1.69% |
| XRP-SWAP-USDT · 4h | 7 | 14.3% | -6.13% |

These small samples show that even the code's strongest “confirmed” label is not a reliable reversal claim. The `reversed` metric itself currently means positive horizon-close return **and** at least 1% favorable excursion; it is not a stop/target execution win rate.

## Next engineering gates (before any alert is turned back on)

1. Fix the evaluator semantics: exclude `BROKEN` from long-side floor/reversal scoring; use executable, non-overlapping entry/stop/target outcomes with conservative stop-first handling and fees/slippage; report denominators and confidence intervals.
2. Consolidate overlapping levels into one candidate per symbol/zone and timeframe cluster; send at most one message on a transition into a validated event, with cooldown and durable dedupe.
3. Restrict production floor notifications to an explicit small allowlist of higher timeframes and confirmed events; never use `APPROACHING`, `TOUCHED`, or `BROKEN` as actionable floor alerts by default.
4. Require a larger, liquid-market walk-forward sample and minimum performance/coverage thresholds; if it fails, keep it as informational only or do not send it.
5. Canary with one event at a time and a strict daily outbound-message ceiling. Preserve the current paused production state until the user explicitly approves reactivation.

## Current verification

The automated test suite passed (75 tests), Ruff passed, and mypy reported no issues for the code snapshot used in the preceding fixes. Historical replay findings above are exploratory and do **not** validate the engine for trading or public alerts.
