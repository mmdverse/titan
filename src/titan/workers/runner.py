import asyncio
import signal
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from titan.core.config import Settings, get_settings
from titan.core.logging import configure_logging, get_logger
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient
from titan.workers.jobs import (
    apply_retention,
    capture_snapshot,
    discover_universe,
    retry_telegram_notifications,
    run_anomaly_monitor,
    run_atl_monitor,
    run_core_intelligence,
    run_fast_short_term_lifecycle,
    run_market_overview,
    run_paper_trading,
    run_short_term_signals,
    run_strategy_signals,
    score_assets,
    sync_core_funding,
    sync_shared_market_data,
)
from titan.workers.locks import JobLockManager, run_tracked_job


class TitanWorker:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.database = Database(settings)
        self.client = ToobitPublicClient(settings)
        self.locks = JobLockManager(self.database)
        self.scheduler = AsyncIOScheduler(timezone="UTC")
        self.log = get_logger("worker")
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._running_jobs: set[asyncio.Task[Any]] = set()
        self._stopping = False

    def _add(self, name: str, function: Any, seconds: int, ttl: int) -> None:
        self.scheduler.add_job(
            self._run,
            "interval",
            seconds=seconds,
            args=[name, function, ttl],
            id=name,
            name=name,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=max(30, seconds // 2),
            replace_existing=True,
        )

    async def _run(self, name: str, function: Any, ttl: int) -> None:
        if self._stopping:
            return
        task = asyncio.current_task()
        if task is not None:
            self._running_jobs.add(task)
        try:
            await run_tracked_job(self.database, self.locks, name, lambda: function(), ttl_seconds=ttl)
        finally:
            if task is not None:
                self._running_jobs.discard(task)

    async def _cancel_running_jobs(self) -> None:
        # Await cancellation so tracked_job releases its PostgreSQL lease before
        # disposing the connection pool or letting the container exit.
        self._stopping = True
        tasks = list(self._running_jobs | self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def configure(self) -> None:
        self._add(
            "universe-discovery",
            lambda: discover_universe(self.database, self.client),
            self.settings.universe_scan_interval_seconds,
            1800,
        )
        self._add(
            "market-snapshot",
            lambda: capture_snapshot(self.database, self.client),
            self.settings.market_snapshot_interval_seconds,
            max(120, self.settings.market_snapshot_interval_seconds * 2),
        )
        self._add(
            "shared-market-data",
            lambda: sync_shared_market_data(self.database, self.client, self.settings),
            self.settings.market_data_sync_interval_seconds,
            1800,
        )
        self._add(
            "atl-monitor",
            lambda: run_atl_monitor(self.database, self.client, self.settings, batch_size=15),
            60,
            180,
        )
        self._add(
            "market-anomalies",
            lambda: run_anomaly_monitor(self.database, self.settings),
            self.settings.market_anomaly_interval_seconds,
            300,
        )
        self._add(
            "market-overview",
            lambda: run_market_overview(self.database, self.settings),
            self.settings.market_overview_interval_seconds,
            max(300, self.settings.market_overview_interval_seconds * 2),
        )
        self._add(
            "short-term-signals",
            lambda: run_short_term_signals(self.database, self.settings),
            self.settings.short_term_scan_interval_seconds,
            max(300, self.settings.short_term_scan_interval_seconds * 2),
        )
        from titan.modules.notifications.lifecycle_outbox import dispatch_pending_lifecycle_events
        from titan.modules.short_term.selection import dispatch_selected

        self._add(
            "short-term-live-lifecycle",
            lambda: run_fast_short_term_lifecycle(self.database, self.settings, self.client),
            15,
            300,
        )
        self._add(
            "short-term-outcomes",
            lambda: dispatch_pending_lifecycle_events(self.database, self.settings, limit=10),
            10,
            180,
        )
        self._add(
            "short-term-selection",
            lambda: dispatch_selected(self.database, self.settings, client=self.client),
            30,
            300,
        )
        self._add(
            "asset-scoring",
            lambda: score_assets(self.database, self.client),
            self.settings.core_analysis_interval_seconds,
            1800,
        )
        self._add(
            "core-intelligence",
            lambda: run_core_intelligence(self.database),
            self.settings.core_analysis_interval_seconds,
            600,
        )
        self._add(
            "strategy-signals",
            lambda: run_strategy_signals(self.database, self.settings),
            self.settings.core_analysis_interval_seconds,
            600,
        )
        self._add(
            "paper-trading",
            lambda: run_paper_trading(self.database, self.settings),
            60,
            120,
        )
        self._add(
            "funding-sync",
            lambda: sync_core_funding(self.database, self.client),
            28_800,
            3600,
        )
        # Batched lookback-safe retention every 6h keeps dead-tuple/WAL churn small and bounded.
        self._add("retention", lambda: apply_retention(self.database), 21_600, 3600)
        self._add(
            "telegram-notification-retries",
            lambda: retry_telegram_notifications(self.database, self.settings, client=self.client),
            60,
            180,
        )

    async def _bootstrap(self) -> None:
        """Populate an empty deployment immediately instead of waiting for interval jobs."""
        steps = (
            ("universe-discovery", lambda: discover_universe(self.database, self.client)),
            ("market-snapshot", lambda: capture_snapshot(self.database, self.client)),
            (
                "shared-market-data",
                lambda: sync_shared_market_data(self.database, self.client, self.settings),
            ),
            ("market-overview", lambda: run_market_overview(self.database, self.settings)),
        )
        for name, function in steps:
            try:
                await run_tracked_job(self.database, self.locks, name, function, ttl_seconds=1800)
            except Exception as exc:
                self.log.error("bootstrap_step_failed", step=name, error=str(exc))

    def _start_background(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _heartbeat_loop(self) -> None:
        """Touch an event-loop liveness file (tmpfs) so Docker detects a wedged loop."""
        import os
        from pathlib import Path

        path = Path(os.environ.get("TITAN_WORKER_HEARTBEAT_FILE", "/tmp/titan-worker.heartbeat"))
        while not self._stopping:
            try:
                await asyncio.to_thread(path.touch)
            except OSError:
                pass
            await asyncio.sleep(15)

    async def run(self) -> None:
        self.configure()
        self.scheduler.start()
        self._start_background(self._heartbeat_loop())
        if self.settings.telegram_enabled and self.settings.telegram_polling_enabled:
            import threading

            def _run_telegram_bot() -> None:
                async def _runner() -> None:
                    from titan.db.session import Database
                    from titan.exchange.toobit.client import ToobitPublicClient
                    from titan.modules.notifications.bot import TelegramCommandBot
                    from titan.workers.locks import JobLockManager

                    bot_db = Database(
                        self.settings,
                        pool_size=self.settings.telegram_db_pool_size,
                        max_overflow=self.settings.telegram_db_max_overflow,
                        application_name="titan-telegram-bot",
                    )
                    bot_client = ToobitPublicClient(self.settings)
                    bot_locks = JobLockManager(bot_db)
                    try:
                        await TelegramCommandBot(self.settings, bot_db, bot_client, bot_locks).run()
                    finally:
                        await bot_client.close()
                        await bot_db.dispose()

                asyncio.run(_runner())

            thread = threading.Thread(target=_run_telegram_bot, name="telegram-bot", daemon=True)
            thread.start()
            self.log.info("telegram_control_plane_enabled", mode="long-polling-dedicated-thread")
        self._start_background(self._bootstrap())
        self.log.info("worker_started", jobs=[job.id for job in self.scheduler.get_jobs()])
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass
        try:
            await stop.wait()
        finally:
            self._stopping = True
            self.scheduler.pause()
            await self._cancel_running_jobs()
            self.scheduler.shutdown(wait=False)
            await self.client.close()
            await self.database.dispose()
            self.log.info("worker_stopped")


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json_output=settings.environment == "production")
    asyncio.run(TitanWorker(settings).run())


if __name__ == "__main__":
    main()
