# TITAN Telegram and historical ATL implementation

## What changed in the local build

- Central Telegram templates now produce Persian long/short signals with entry range, only-present TP1–TP3 levels, SL, ratio, model score, issue time, and expiry. Signal/origin fields are read from persisted database values; prices use the actual contract tick size where available.
- Signal outcomes distinguish TP1/2/3, stops, expiry, invalidation, and paper-trade lifecycle events. The delivery row already stores Telegram `message_id`, chat, dedupe key, message type, and payload containing the signal identity. Follow-ups look up that origin row per chat and send Telegram `reply_to_message_id`; duplicate event keys are dropped. Final paper-trade PnL is persisted in `SignalPerformance` and included in final outcome text when the paper engine closes a trade.
- Paper engine stop-first handling on a same-candle TP/SL collision was preserved and exercised. Existing staged TP and break-even-stop rules were not redesigned.
- Added an independent ATL module and persistence: per-contract fingerprinted state, stored daily historical OHLC lows, event rows, pagination cursor, history start, gaps, and one-minute live progress. Contracts are selected by Toobit exchange metadata, live trading status, crypto classification, and perpetual type—not Core/strategy selection.
- ATL bootstrap pages backward through Toobit 1-day candles (500 per request), validates closed OHLC bars, and keeps the daily history beyond the ordinary candle-retention period. Once bootstrapped, live 1-minute bars and recent ticker snapshots are consumed from TITAN's shared market-data store (no second per-contract live feed). Near-floor, unconfirmed breach, and confirmed break notifications have separate deduped event types. A confirmed break requires a valid closed 1-minute candle close below the prior level; a wick-only breach remains provisional.
- Historical state is segregated by a contract fingerprint including symbol, contract sizing/tick, inverse flag, market metadata and dates. A fingerprint change triggers a fresh history stream rather than merging the old one.
- Added migration `e0f6a1b2c3d4`, an ATL alert category that defaults disabled, and the `atl-monitor` worker job. Alert delivery remains disabled unless explicitly enabled in settings.

## Live Toobit checks performed (2026-12-03)

- Direct public exchangeInfo request returned **799** contract rows. Metadata classification found **513 active, trading, crypto perpetual contracts** in the ATL scope; all 513 had valid size metadata in that response. This is a live exchange snapshot, not a count already loaded/deployed into TITAN production.
- Live BTC-SWAP-USDT daily kline pagination returned **1,825 daily rows over four pages**, with earliest returned open time **2021-12-05 00:00 UTC**. The real ATL engine was then run locally against those public responses: it consumed four 500-row pages plus the terminal empty page, persisted the daily bars, and ended `PARTIAL` because Toobit did not supply a listing-start date. A separate live request confirmed one-minute bars and that the contract ticker response uses abbreviated last-price key `c`.
- The exchangeInfo metadata returned no BTC listing-start field (`listed_at` remains unavailable). Thus the API response alone cannot prove that 2021-12-05 is the contract's first-ever trading day. This implementation deliberately marks history `PARTIAL` and says **“پایین‌ترین قیمت در داده‌های موجود”** rather than claiming a definitive ATL unless a contract listing start can be verified and the daily history has no gaps.
- Official Toobit docs specify `/api/v1/exchangeInfo`, `/quote/v1/klines`, and a maximum of 1,000 rows per kline request. The implementation pages backward and treats endpoint exhaustion as “history exhausted,” not proof of complete contract lifetime. Source: https://api-docs.toobit.com/api/usdt-m-market-data

## Validation

- Ruff checks passed for touched source, tests and migration.
- Mypy passed for 78 source files.
- Pytest: **92 passed**.
- Alembic `upgrade head` completed against a fresh SQLite database, including the new ATL tables.
- ATL unit tests cover history bootstrap and persistence, gaps/partial coverage, missing history, API recovery, contract fingerprint reset, wick-only provisional break, confirmed close-below break, and event deduplication.
- Telegram tests cover Persian signal formats, omitted missing TP/score/expiry values, contract tick precision, all outcome types, final PnL presentation, persisted message-ID reply payload, and deduplication.
- The live market-data reads above are real Toobit public API requests. They do not constitute production coverage or a Telegram send test.

## Deployment / safety status

The local implementation is not deployed. A non-interactive SSH attempt to `root@45.146.241.205` was rejected (`Permission denied (publickey,password)`); this workspace has no installed SSH key for that host. I did not use or repeat a password, and did not change the production host. Production safety settings therefore remain as last verified: `FLOOR_ALERTS`, `TRADE_SIGNALS`, and `MARKET_ANOMALIES` disabled; floor and short-term signal engines disabled. The ATL migration/worker must be deployed after key-based access is provisioned, and the ATL notification category should remain disabled until coverage and message review are complete.
