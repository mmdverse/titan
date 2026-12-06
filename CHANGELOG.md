# Changelog

> **Historical / point-in-time:** This document includes dated observations and plans, not verified current production state or current code behavior. For current code documentation see [project handbook](docs/PROJECT_HANDBOOK_FA.md).

All notable changes to TITAN are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
semantic versioning once releases are tagged.

## [Unreleased] — فهرست تاریخی ۲ دسامبر

این بخش snapshot تاریخی است؛ عبارت کف ساختاری و شمارهٔ migration در آن وضعیت فعلی نیست. تغییرات جاری در [گزارش پیشرفت](IMPLEMENTATION_PROGRESS.md) و [وضعیت نسخه](docs/CURRENT_STATUS_FA.md) آمده‌اند.

### Added

- Independent short-term futures scenario engine and lifecycle tracking.
- Full-market crypto floor discovery, confluence clustering, alerts, and causal replay.
- General market monitoring: breadth snapshots, market conditions, and anomaly detection.
- Shared candle acquisition for all engines.
- API, CLI, worker schedules, notification categories, and operational documentation.
- Alembic migrations through `919792e09556`.
- Professional documentation set and repository hygiene files.

### Fixed

- Short-term market scans now tolerate stale/illiquid ticker skips.
- Short-term entries require actual candle overlap with the entry zone.
- Broken/expired floor identities can be reactivated without unique-key failures.
- Floor clusters require common overlap instead of transitive pairwise chaining.
- Quiet floor alerts retain validity without repeated notifications.
- Stale candles and old tickers are excluded from anomaly/breadth calculations.
- Per-contract failures are isolated with savepoints during market scans.

## [0.1.0] — 2026-12-02

### Added

- Toobit universe discovery, metadata classification, and public market snapshots.
- Validated candle storage, derivation, gap repair, and retention.
- Asset scoring, multi-timeframe intelligence, and regime detection.
- Causal strategies, event-driven backtesting, chronological research, and validation.
- Risk management, paper trading, signal lifecycle, and Telegram delivery.
- FastAPI dashboard, protected operational endpoints, and worker scheduling.
