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
    run_daily_results_report,
    run_day_hunt_signals,
    run_fast_short_term_lifecycle,
    run_hunter_data_flush,
    run_hunter_premove_scan,
    run_hunter_trigger_status,
    run_market_anomaly_digest,
    run_market_overview,
    run_paper_trading,
    run_premove_c1_shadow,
    run_short_term_outcomes,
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

    def _add(
        self,
        name: str,
        function: Any,
        seconds: int,
        ttl: int,
        *,
        cron_second: str | None = None,
        cron_minute: str = "*",
        cron_hour: str = "*",
        default_seconds: int | None = None,
    ) -> None:
        """Register a job with deterministic wall-clock phase separation.

        Interval-only triggers anchored at container boot pile every 10s/15s/30s/60s/120s/300s
        job onto the exact same second (e.g. ``:23.50``), starving 1m ingestion on 1 vCPU.
        Wall-clock cron phases keep ``shared-market-data`` at ``:02`` (right after the 1m close)
        and spread CPU-heavy analytics across quiet seconds. Custom non-default intervals keep
        their configured period via the interval trigger.
        """
        use_cron = cron_second is not None and (default_seconds is None or seconds == default_seconds)
        trigger_kwargs: dict[str, Any] = (
            {"hour": cron_hour, "minute": cron_minute, "second": cron_second}
            if use_cron
            else {"seconds": seconds}
        )
        self.scheduler.add_job(
            self._run,
            "cron" if use_cron else "interval",
            **trigger_kwargs,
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
            cron_second="18",
            default_seconds=60,
        )
        self._add(
            "shared-market-data",
            lambda: sync_shared_market_data(self.database, self.client, self.settings),
            self.settings.market_data_sync_interval_seconds,
            max(180, self.settings.market_data_sync_interval_seconds * 3),
            cron_second="2",
            default_seconds=60,
        )
        self._add(
            "atl-monitor",
            lambda: run_atl_monitor(self.database, self.client, self.settings),
            60,
            180,
            cron_second="34",
            default_seconds=60,
        )
        self._add(
            "market-anomalies",
            lambda: run_anomaly_monitor(self.database, self.settings),
            self.settings.market_anomaly_interval_seconds,
            300,
            cron_second="30",
            default_seconds=60,
        )
        self._add(
            "market-anomalies-digest",
            lambda: run_market_anomaly_digest(self.database, self.settings),
            86400,
            900,
            cron_minute="0",
            cron_hour="5",
            cron_second="30",
            default_seconds=86400,
        )
        self._add(
            "daily-results-report",
            lambda: run_daily_results_report(self.database, self.settings),
            86400,
            900,
            cron_minute="30",
            cron_hour="4",
            cron_second="0",
            default_seconds=86400,
        )
        self._add(
            "premove-c1-shadow",
            lambda: run_premove_c1_shadow(self.database, self.settings),
            86400,
            900,
            cron_minute="40",
            cron_hour="0",
            cron_second="20",
            default_seconds=86400,
        )
        self._add(
            "hunter-data-flush",
            lambda: run_hunter_data_flush(self.database, self.settings),
            60,
            180,
            cron_second="12",
            default_seconds=60,
        )
        self._add(
            "hunter-premove-scan",
            lambda: run_hunter_premove_scan(self.database, self.settings),
            60,
            240,
            cron_second="24",
            default_seconds=60,
        )
        self._add(
            "hunter-trigger-status",
            lambda: run_hunter_trigger_status(self.database, self.settings),
            300,
            60,
            cron_second="36",
            default_seconds=300,
        )
        self._add(
            "market-overview",
            lambda: run_market_overview(self.database, self.settings),
            self.settings.market_overview_interval_seconds,
            max(300, self.settings.market_overview_interval_seconds * 2),
            cron_minute="2-59/5",
            cron_second="32",
            default_seconds=300,
        )
        self._add(
            "short-term-signals",
            lambda: run_short_term_signals(self.database, self.settings),
            self.settings.short_term_scan_interval_seconds,
            max(300, self.settings.short_term_scan_interval_seconds * 2),
            cron_minute="*/2",
            cron_second="26",
            default_seconds=120,
        )
        self._add(
            "day-hunt-signals",
            lambda: run_day_hunt_signals(self.database, self.settings),
            self.settings.day_hunt_scan_interval_seconds,
            max(600, self.settings.day_hunt_scan_interval_seconds * 2),
            cron_minute="19",
            cron_second="41",
            default_seconds=3600,
        )
        self._add(
            "short-term-live-lifecycle",
            lambda: run_fast_short_term_lifecycle(self.database, self.settings, self.client),
            15,
            300,
            cron_second="7,22,37,52",
            default_seconds=15,
        )
        self._add(
            "short-term-outcomes",
            lambda: run_short_term_outcomes(self.database, self.settings),
            10,
            180,
            cron_second="5,15,25,35,45,55",
            default_seconds=10,
        )
        self._add(
            "asset-scoring",
            lambda: score_assets(self.database, self.client),
            self.settings.core_analysis_interval_seconds,
            max(600, self.settings.core_analysis_interval_seconds * 2),
            cron_minute="*/5",
            cron_second="48",
            default_seconds=300,
        )
        self._add(
            "core-intelligence",
            lambda: run_core_intelligence(self.database),
            self.settings.core_analysis_interval_seconds,
            600,
            # ~92s CPU-bound job: :16 preempted SMD :02 mid-flight and also collided with the
            # next :02. At m=3 :40 -> ~m=5 :12, SMD on minutes 0,1,2,3 runs completely free of it,
            # it finishes 36s before asset-scoring (m=0 :48), and strategy-signals (m=1 :24)
            # consumes fresher features (~72s old vs ~216s).
            cron_minute="3-59/5",
            cron_second="40",
            default_seconds=300,
        )
        self._add(
            "strategy-signals",
            lambda: run_strategy_signals(self.database, self.settings),
            self.settings.core_analysis_interval_seconds,
            600,
            cron_minute="1-59/5",
            cron_second="24",
            default_seconds=300,
        )
        self._add(
            "paper-trading",
            lambda: run_paper_trading(self.database, self.settings),
            60,
            120,
            cron_second="44",
            default_seconds=60,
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
            cron_second="8",
            default_seconds=60,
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
                await run_tracked_job(self.database, self.locks, name, function, ttl_seconds=600)
            except Exception as exc:
                self.log.error("bootstrap_step_failed", step=name, error=str(exc))

    def _start_background(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _run_hunter_data_plane(self) -> None:
        """Host the live Hunter data plane (WS ingest) with restart-on-failure."""
        from titan.hunter.data.service import HunterDataService, set_hunter_service

        service = HunterDataService(self.settings)
        set_hunter_service(service)
        while not self._stopping:
            try:
                await service.run(self.database)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.error("hunter_data_plane_failed", error=str(exc))
            if self._stopping:
                break
            await asyncio.sleep(5)
        set_hunter_service(None)

    async def _run_hunter_trigger_service(self) -> None:
        """Host the shadow entry-trigger service with restart-on-failure."""
        from titan.hunter.trigger.service import HunterTriggerService

        service = HunterTriggerService(self.settings)
        while not self._stopping:
            try:
                await service.run(self.database)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.error("hunter_trigger_service_failed", error=str(exc))
            if self._stopping:
                break
            await asyncio.sleep(5)

    async def _run_atl_live_watcher(self) -> None:
        """Host the instant ATL new-low watcher (tick-driven, restart-on-failure)."""
        from titan.modules.atl.live import ATLiveWatcher

        service = ATLiveWatcher(self.settings)
        while not self._stopping:
            try:
                await service.run(self.database)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.error("atl_live_watcher_failed", error=str(exc))
            if self._stopping:
                break
            await asyncio.sleep(5)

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
                        await bot_locks.aclose()
                        await bot_client.close()
                        await bot_db.dispose()

                asyncio.run(_runner())

            thread = threading.Thread(target=_run_telegram_bot, name="telegram-bot", daemon=True)
            thread.start()
            self.log.info("telegram_control_plane_enabled", mode="long-polling-dedicated-thread")
        self._start_background(self._bootstrap())
        if self.settings.hunter_data_enabled:
            self._start_background(self._run_hunter_data_plane())
            self._start_background(self._run_atl_live_watcher())
        if self.settings.hunter_trigger_enabled:
            self._start_background(self._run_hunter_trigger_service())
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
            await self.locks.aclose()
            await self.client.close()
            await self.database.dispose()
            self.log.info("worker_stopped")


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json_output=settings.environment == "production")
    asyncio.run(TitanWorker(settings).run())


if __name__ == "__main__":
    main()
