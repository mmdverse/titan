# Architecture

Code baseline `67d3dd1`, reviewed 2026-12-06. See [dated production status](CURRENT_STATUS_FA.md); do not infer live health from a document.

```text
Toobit public REST → universe + shared collector → PostgreSQL
  ├─ short-term scenarios/selection/lifecycle ─┐
  ├─ full eligible-universe historical ATL ───┤→ notification delivery → Telegram
  ├─ market anomalies and overview ───────────┘
  └─ intelligence → research/backtest/validation → assignments → strategy signals/paper
```

`market_candles` is shared. ATL bootstraps its separate daily historical low records, then monitors shared 1m candles and tickers. Its eligible universe is not bounded by Core/Watchlist. Former `modules/floors` and its endpoints were retired in `b998be7`; retained schema and old reports are historical, not an active engine.

`TitanWorker` schedules jobs with APScheduler, job tracking and cross-process locks. PostgreSQL uses a dedicated session advisory lock for job leases; same-job overlap is guarded, but there is no global CPU isolation for different jobs. The Telegram polling bot runs in a dedicated thread/event loop with a separate database pool. Redis supplies a shared rate limiter when configured; see client fallback behavior before relying on it during outages. WebSocket support exists, but live all-market trade streaming, end-to-end replay, bounded backpressure and separate live/analytics/notifier roles are not established as deployed capabilities.

PostgreSQL is required in production; SQLite is for local development/tests. Compose defines worker, PostgreSQL and Redis; API is optional profile `web`. Historical data is subject to the implemented retention policy, not indefinite retention; see [data model](data-model.md). No order router or live execution is implemented.

## Signal selection and research boundary

Short-term BEST selects up to three combined-direction candidates only after window closure; notification dispatch and retries remain scheduled and not a proven event-driven delivery guarantee. Dedup and durable records do not eliminate ambiguous Telegram acknowledgements. `research/experimental/brooks.py` is isolated from the operational registry. The active backtest model and known causality, funding and execution gaps are documented in [research methodology](research-methodology.md).
