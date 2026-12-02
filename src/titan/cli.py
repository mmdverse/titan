import argparse
import asyncio
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from titan.core.config import Settings, get_settings
from titan.core.logging import configure_logging
from titan.db.models import Contract, MarketTicker
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient
from titan.modules.intelligence.features import (
    analyze_contract_intelligence,
    analyze_core_intelligence,
)
from titan.modules.market_data.collector import sync_candles
from titan.modules.market_data.derivatives import sync_funding_for_symbols
from titan.modules.paper.engine import run_paper_cycle
from titan.modules.research.backtest import BacktestConfig
from titan.modules.research.service import run_strategy_research
from titan.modules.strategy_engine.engine import run_strategy_scan
from titan.workers.jobs import (
    apply_retention,
    capture_snapshot,
    discover_universe,
    run_anomaly_monitor,
    run_floor_evaluation,
    run_floor_monitor,
    run_market_overview,
    run_short_term_signals,
    score_assets,
    sync_core_candles,
)
from titan.workers.locks import JobLockManager, run_tracked_job


def _print(value: Any) -> None:
    print(json.dumps(value, indent=2, default=str))


async def _top_liquid_symbols(database: Database, limit: int) -> list[str]:
    async with database.session() as session:
        latest_times = (
            select(
                MarketTicker.contract_id.label("contract_id"),
                func.max(MarketTicker.observed_at).label("observed_at"),
            )
            .group_by(MarketTicker.contract_id)
            .subquery()
        )
        latest = (
            select(MarketTicker)
            .join(
                latest_times,
                (MarketTicker.contract_id == latest_times.c.contract_id)
                & (MarketTicker.observed_at == latest_times.c.observed_at),
            )
            .subquery()
        )
        rows = await session.execute(
            select(Contract.symbol)
            .join(latest, latest.c.contract_id == Contract.id)
            .where(
                Contract.is_active.is_(True),
                Contract.is_crypto.is_(True),
                Contract.quote_asset == "USDT",
            )
            .order_by(latest.c.quote_volume_24h.desc().nullslast(), Contract.symbol)
            .limit(limit)
        )
        return [row[0] for row in rows]


async def command_scan(settings: Settings, include_oi: bool) -> dict[str, Any]:
    database = Database(settings)
    locks = JobLockManager(database)
    try:
        async with ToobitPublicClient(settings) as client:
            universe = await run_tracked_job(
                database,
                locks,
                "manual-universe-scan",
                lambda: discover_universe(database, client),
                ttl_seconds=1800,
            )
            snapshot = await run_tracked_job(
                database,
                locks,
                "manual-market-snapshot",
                lambda: capture_snapshot(database, client, include_open_interest=include_oi),
                ttl_seconds=1800,
            )
            return {"universe": universe, "snapshot": snapshot}
    finally:
        await database.dispose()


async def command_score(settings: Settings) -> dict[str, Any]:
    database = Database(settings)
    locks = JobLockManager(database)
    try:
        async with ToobitPublicClient(settings) as client:
            return await run_tracked_job(
                database,
                locks,
                "manual-asset-scoring",
                lambda: score_assets(database, client),
                ttl_seconds=1800,
            )
    finally:
        await database.dispose()


async def command_backfill(
    settings: Settings,
    *,
    symbols: list[str],
    timeframes: list[str],
    bars: int,
) -> dict[str, Any]:
    database = Database(settings)
    try:
        async with ToobitPublicClient(settings) as client:
            now = await client.server_time()
            reports: list[dict[str, Any]] = []
            for symbol in symbols:
                async with database.session() as session:
                    contract = await session.scalar(select(Contract).where(Contract.symbol == symbol))
                    if contract is None:
                        reports.append({"symbol": symbol, "status": "NOT_FOUND"})
                        continue
                    for timeframe in timeframes:
                        result = await sync_candles(
                            session, client, contract, timeframe, target_bars=bars, now=now
                        )
                        validation = result["validation"]
                        reports.append(
                            {
                                "symbol": symbol,
                                "timeframe": timeframe,
                                "status": validation.status,
                                "score": validation.score,
                                "valid": validation.valid_count,
                                "missing": validation.missing_bar_count,
                                "inserted": result["inserted"],
                                "updated": result["updated"],
                            }
                        )
            return {"reports": reports}
    finally:
        await database.dispose()


async def command_bootstrap(
    settings: Settings, *, top: int, bars: int, timeframes: list[str]
) -> dict[str, Any]:
    """Resolve the initial quality-universe chicken/egg without lowering hard filters.

    A broad liquid candidate set receives 1h history first. Asset Quality scoring then decides
    whether Core is empty, small, or full; weak assets are never added just to reach 50.
    """
    database = Database(settings)
    try:
        async with ToobitPublicClient(settings) as client:
            now = await client.server_time()
            symbols = await _top_liquid_symbols(database, top)
            if not symbols:
                return {"status": "FAILED", "reason": "No ticker data; run scan first"}
            reports: list[dict[str, Any]] = []
            for symbol in symbols:
                async with database.session() as session:
                    contract = await session.scalar(select(Contract).where(Contract.symbol == symbol))
                    if contract is None:
                        continue
                    result = await sync_candles(session, client, contract, "1h", target_bars=bars, now=now)
                    validation = result["validation"]
                    reports.append({"symbol": symbol, "status": validation.status, "score": validation.score})
            scoring = await score_assets(database, client)
            core_sync = await sync_core_candles(
                database,
                client,
                settings,
                timeframes=tuple(timeframes),
                target_bars=bars,
            )
            return {
                "candidate_history": reports,
                "scoring": {
                    key: value
                    for key, value in scoring.items()
                    if key not in {"top", "changes", "core_symbols", "watchlist_symbols"}
                },
                "core_symbols": scoring.get("core_symbols", []),
                "watchlist_symbols": scoring.get("watchlist_symbols", []),
                "core_sync": core_sync,
            }
    finally:
        await database.dispose()


async def command_research(
    settings: Settings,
    *,
    symbols: list[str],
    timeframes: list[str],
    strategies: list[str] | None,
    bars: int,
) -> dict[str, Any]:
    database = Database(settings)
    try:
        async with ToobitPublicClient(settings) as client:
            return await run_strategy_research(
                database,
                client,
                symbols=symbols,
                timeframes=tuple(timeframes),
                strategy_names=strategies,
                bars=bars,
                config=BacktestConfig(),
            )
    finally:
        await database.dispose()


async def command_strategy_scan(
    settings: Settings, *, symbols: list[str] | None, timeframe: str | None, stage: str | None
) -> dict[str, Any]:
    database = Database(settings)
    try:
        return await run_strategy_scan(database, settings, symbols=symbols, timeframe=timeframe, stage=stage)
    finally:
        await database.dispose()


async def command_paper(settings: Settings, *, symbols: list[str] | None) -> dict[str, Any]:
    database = Database(settings)
    try:
        return await run_paper_cycle(database, settings, symbols=symbols)
    finally:
        await database.dispose()


async def command_funding(settings: Settings, *, symbols: list[str]) -> dict[str, Any]:
    database = Database(settings)
    try:
        async with ToobitPublicClient(settings) as client:
            async with database.session() as session:
                return {"funding": await sync_funding_for_symbols(session, client, symbols)}
    finally:
        await database.dispose()


async def command_intelligence(
    settings: Settings, *, symbols: list[str] | None, timeframes: list[str]
) -> dict[str, Any]:
    database = Database(settings)
    try:
        async with database.session() as session:
            if not symbols:
                return await analyze_core_intelligence(session, timeframes=tuple(timeframes))
            reports = []
            for symbol in symbols:
                contract = await session.scalar(select(Contract).where(Contract.symbol == symbol))
                if contract is None:
                    reports.append({"symbol": symbol, "status": "NOT_FOUND"})
                    continue
                reports.append(
                    await analyze_contract_intelligence(session, contract, timeframes=tuple(timeframes))
                )
            return {"contracts": len(reports), "reports": reports}
    finally:
        await database.dispose()


async def command_universe_report(settings: Settings) -> dict[str, Any]:
    database = Database(settings)
    try:
        async with database.session() as session:
            rows = await session.execute(
                select(Contract.asset_class, Contract.is_crypto, Contract.tier, func.count())
                .group_by(Contract.asset_class, Contract.is_crypto, Contract.tier)
                .order_by(Contract.asset_class, Contract.tier)
            )
            return {
                "classification": [
                    {"asset_class": asset_class, "is_crypto": is_crypto, "tier": tier, "count": count}
                    for asset_class, is_crypto, tier, count in rows
                ],
                "rule": "Metadata/category/RWA flags and base-asset reference data; never symbol popularity.",
            }
    finally:
        await database.dispose()


async def command_shared_sync(settings: Settings, *, timeframes: list[str], bars: int) -> dict[str, Any]:
    from titan.modules.floors.service import sync_shared_market_candles

    database = Database(settings)
    try:
        async with ToobitPublicClient(settings) as client:
            now = await client.server_time()
            result = await sync_shared_market_candles(
                database,
                client,
                settings,
                timeframes=tuple(timeframes),
                target_bars=bars,
                now=now,
            )
            return {key: value for key, value in result.items() if key != "reports"}
    finally:
        await database.dispose()


async def command_floor_scan(
    settings: Settings, *, timeframes: list[str], batch_size: int, after_id: int
) -> dict[str, Any]:
    database = Database(settings)
    try:
        return await run_floor_monitor(
            database,
            settings,
            batch_size=batch_size,
            timeframes=tuple(timeframes),
            after_id=after_id,
        )
    finally:
        await database.dispose()


async def command_floor_evaluation(
    settings: Settings, *, symbol: str, timeframe: str, preset: str, bars: int, horizon: int
) -> dict[str, Any]:
    from titan.modules.floors.config import get_preset
    from titan.modules.floors.evaluation import evaluate_and_persist
    from titan.modules.floors.service import load_validated_frame

    database = Database(settings)
    try:
        async with database.session() as session:
            contract = await session.scalar(select(Contract).where(Contract.symbol == symbol.upper()))
            if contract is None:
                return {"status": "NOT_FOUND", "symbol": symbol}
            now = datetime.now(tz=UTC)
            frame, health = await load_validated_frame(
                session,
                contract,
                timeframe,
                now=now,
                limit=max(bars, 500),
                min_bars=120,
            )
            if frame is None:
                return {"status": "INSUFFICIENT_DATA", "health": health}
            row = await evaluate_and_persist(
                session,
                contract,
                frame,
                timeframe,
                horizon_bars=horizon,
                evaluation_bars=bars,
                preset=get_preset(preset),
                now=now,
            )
            return {"id": row.id, "symbol": row.symbol, "metrics": row.metrics}
    finally:
        await database.dispose()


async def command_short_term_scan(settings: Settings, *, timeframes: list[str] | None) -> dict[str, Any]:
    database = Database(settings)
    try:
        return await run_short_term_signals(
            database, settings, timeframes=tuple(timeframes) if timeframes else None
        )
    finally:
        await database.dispose()


async def command_market_overview(settings: Settings) -> dict[str, Any]:
    database = Database(settings)
    try:
        return await run_market_overview(database, settings)
    finally:
        await database.dispose()


async def command_anomaly_scan(settings: Settings) -> dict[str, Any]:
    database = Database(settings)
    try:
        return await run_anomaly_monitor(database, settings)
    finally:
        await database.dispose()


async def command_scheduled_evaluation(settings: Settings) -> dict[str, Any]:
    database = Database(settings)
    try:
        return await run_floor_evaluation(database)
    finally:
        await database.dispose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="titan", description="TITAN signal-only market intelligence")
    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="Discover the real universe and capture a public snapshot")
    scan.add_argument("--skip-open-interest", action="store_true")

    sub.add_parser("score", help="Score assets and select Core/Watchlist")

    backfill = sub.add_parser("backfill", help="Backfill explicit symbols/timeframes")
    backfill.add_argument("--symbols", required=True, help="Comma-separated exchange symbols")
    backfill.add_argument("--timeframes", default="1h", help="Comma-separated timeframes")
    backfill.add_argument("--bars", type=int, default=1500)

    bootstrap = sub.add_parser("bootstrap", help="Build initial quality universe from real history")
    bootstrap.add_argument("--top", type=int, default=120)
    bootstrap.add_argument("--bars", type=int, default=1500)
    bootstrap.add_argument("--timeframes", default="1m,5m,15m,1h,4h,1d")

    intelligence = sub.add_parser("intelligence", help="Compute multi-timeframe regimes")
    intelligence.add_argument("--symbols", default="", help="Optional comma-separated symbols")
    intelligence.add_argument("--timeframes", default="15m,1h,4h,1d")

    research = sub.add_parser("research", help="Run chronological strategy research")
    research.add_argument("--symbols", required=True, help="Comma-separated exchange symbols")
    research.add_argument("--timeframes", default="1m,3m,5m,15m,30m,1h,4h,1d")
    research.add_argument("--strategies", default="", help="Optional comma-separated strategy names")
    research.add_argument("--bars", type=int, default=1500)

    strategy_scan = sub.add_parser("strategy-scan", help="Generate signals from promoted assignments")
    strategy_scan.add_argument("--symbols", default="")
    strategy_scan.add_argument("--timeframe", default=None)
    strategy_scan.add_argument("--stage", default=None)

    paper = sub.add_parser("paper", help="Run one paper-trading cycle")
    paper.add_argument("--symbols", default="")

    funding = sub.add_parser("funding", help="Sync actual funding history")
    funding.add_argument("--symbols", required=True)

    universe_report = sub.add_parser("universe-report", help="Report metadata-based asset classes")
    universe_report.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    shared_sync = sub.add_parser(
        "shared-sync", help="Acquire every eligible crypto candle once for all engines"
    )
    shared_sync.add_argument("--timeframes", default="1m,3m,5m,15m,30m,1h,4h,1d")
    shared_sync.add_argument("--bars", type=int, default=600)

    floor_scan = sub.add_parser("floor-scan", help="Scan a rotating full-market floor batch")
    floor_scan.add_argument("--timeframes", default="1m,3m,5m,15m,30m,1h,4h,1d")
    floor_scan.add_argument("--batch-size", type=int, default=100)
    floor_scan.add_argument("--after-id", type=int, default=0)

    floor_eval = sub.add_parser("floor-evaluate", help="Replay causal floor alerts historically")
    floor_eval.add_argument("--symbol", required=True)
    floor_eval.add_argument("--timeframe", default="1h")
    floor_eval.add_argument("--preset", default="BALANCED")
    floor_eval.add_argument("--bars", type=int, default=180)
    floor_eval.add_argument("--horizon", type=int, default=12)

    short_term = sub.add_parser("short-term-scan", help="Generate independent short-term futures scenarios")
    short_term.add_argument("--timeframes", default="")
    sub.add_parser("anomaly-scan", help="Detect abnormal crypto-market conditions")
    sub.add_parser("market-overview", help="Capture market breadth and market-wide conditions")
    sub.add_parser("scheduled-floor-evaluation", help="Run one rotating evaluation batch")
    sub.add_parser("retention", help="Apply configured market-data retention")
    sub.add_parser("worker", help="Run the scheduled worker")
    sub.add_parser("bot", help="Run only the Telegram control plane (long polling)")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    settings = get_settings()
    configure_logging(settings.log_level, json_output=settings.environment == "production")
    if args.command == "scan":
        result = asyncio.run(command_scan(settings, include_oi=not args.skip_open_interest))
    elif args.command == "score":
        result = asyncio.run(command_score(settings))
    elif args.command == "backfill":
        result = asyncio.run(
            command_backfill(
                settings,
                symbols=[item.strip().upper() for item in args.symbols.split(",") if item.strip()],
                timeframes=[item.strip() for item in args.timeframes.split(",") if item.strip()],
                bars=args.bars,
            )
        )
    elif args.command == "bootstrap":
        result = asyncio.run(
            command_bootstrap(
                settings,
                top=args.top,
                bars=args.bars,
                timeframes=[item.strip() for item in args.timeframes.split(",") if item.strip()],
            )
        )
    elif args.command == "intelligence":
        result = asyncio.run(
            command_intelligence(
                settings,
                symbols=[item.strip().upper() for item in args.symbols.split(",") if item.strip()] or None,
                timeframes=[item.strip() for item in args.timeframes.split(",") if item.strip()],
            )
        )
    elif args.command == "research":
        result = asyncio.run(
            command_research(
                settings,
                symbols=[item.strip().upper() for item in args.symbols.split(",") if item.strip()],
                timeframes=[item.strip() for item in args.timeframes.split(",") if item.strip()],
                strategies=[item.strip() for item in args.strategies.split(",") if item.strip()] or None,
                bars=args.bars,
            )
        )
    elif args.command == "strategy-scan":
        result = asyncio.run(
            command_strategy_scan(
                settings,
                symbols=[item.strip().upper() for item in args.symbols.split(",") if item.strip()] or None,
                timeframe=args.timeframe,
                stage=args.stage,
            )
        )
    elif args.command == "paper":
        result = asyncio.run(
            command_paper(
                settings,
                symbols=[item.strip().upper() for item in args.symbols.split(",") if item.strip()] or None,
            )
        )
    elif args.command == "funding":
        result = asyncio.run(
            command_funding(
                settings,
                symbols=[item.strip().upper() for item in args.symbols.split(",") if item.strip()],
            )
        )
    elif args.command == "universe-report":
        result = asyncio.run(command_universe_report(settings))
    elif args.command == "shared-sync":
        result = asyncio.run(
            command_shared_sync(
                settings,
                timeframes=[item.strip() for item in args.timeframes.split(",") if item.strip()],
                bars=args.bars,
            )
        )
    elif args.command == "floor-scan":
        result = asyncio.run(
            command_floor_scan(
                settings,
                timeframes=[item.strip() for item in args.timeframes.split(",") if item.strip()],
                batch_size=args.batch_size,
                after_id=args.after_id,
            )
        )
    elif args.command == "floor-evaluate":
        result = asyncio.run(
            command_floor_evaluation(
                settings,
                symbol=args.symbol,
                timeframe=args.timeframe,
                preset=args.preset,
                bars=args.bars,
                horizon=args.horizon,
            )
        )
    elif args.command == "short-term-scan":
        result = asyncio.run(
            command_short_term_scan(
                settings,
                timeframes=[item.strip() for item in args.timeframes.split(",") if item.strip()] or None,
            )
        )
    elif args.command == "anomaly-scan":
        result = asyncio.run(command_anomaly_scan(settings))
    elif args.command == "market-overview":
        result = asyncio.run(command_market_overview(settings))
    elif args.command == "scheduled-floor-evaluation":
        result = asyncio.run(command_scheduled_evaluation(settings))
    elif args.command == "retention":
        database = Database(settings)
        result = asyncio.run(apply_retention(database))
        asyncio.run(database.dispose())
    elif args.command == "worker":
        from titan.workers.runner import main as worker_main

        worker_main()
        return
    elif args.command == "bot":
        from titan.modules.notifications.bot import TelegramCommandBot

        async def run_bot() -> None:
            database = Database(settings)
            locks = JobLockManager(database)
            try:
                async with ToobitPublicClient(settings) as client:
                    await TelegramCommandBot(settings, database, client, locks).run()
            finally:
                await database.dispose()

        asyncio.run(run_bot())
        return
    else:
        raise ValueError(f"unsupported command: {args.command}")
    _print(result)


if __name__ == "__main__":
    main()
