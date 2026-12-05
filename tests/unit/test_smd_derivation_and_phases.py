from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from titan.db.models import Contract, MarketCandle
from titan.exchange.toobit.client import INTERVAL_MS
from titan.exchange.toobit.schemas import Candle
from titan.modules.market_data.shared import sync_shared_market_candles
from titan.workers.runner import TitanWorker

NOW = datetime(2026, 12, 5, 12, 5, 3, tzinfo=UTC)  # 3s after a 1m AND 5m close


def _mk_bar(symbol: str, tf: str, open_t: datetime, i: int) -> Candle:
    o = Decimal(100 + i)
    return Candle(
        symbol=symbol,
        timeframe=tf,
        open_time=open_t,
        close_time=open_t + timedelta(milliseconds=INTERVAL_MS[tf]),
        open=o,
        high=o + Decimal("2.5"),
        low=o - Decimal("1.5"),
        close=o + Decimal("0.75"),
        volume=Decimal(10 + i),
        quote_volume=None,
        trade_count=None,
        taker_buy_base_volume=None,
        taker_buy_quote_volume=None,
        is_closed=open_t + timedelta(milliseconds=INTERVAL_MS[tf]) <= NOW,
    )


class MultiTfClient:
    def __init__(self, *, omit_1m: set[datetime] | None = None):
        self.calls: list[str] = []
        self.omit_1m = omit_1m or set()

    async def server_time(self) -> datetime:
        return NOW

    async def klines(self, symbol, interval, *, start_time=None, end_time=None, limit=1000, **kw):
        self.calls.append(interval)
        start = (
            datetime.fromtimestamp(start_time / 1000, tz=UTC)
            if start_time is not None
            else NOW - timedelta(milliseconds=INTERVAL_MS[interval] * min(limit, 10))
        )
        step = timedelta(milliseconds=INTERVAL_MS[interval])
        aligned = datetime.fromtimestamp(
            int(start.timestamp() * 1000) // INTERVAL_MS[interval] * INTERVAL_MS[interval] / 1000,
            tz=UTC,
        )
        rows = []
        cur = aligned
        while cur <= NOW and len(rows) < limit:
            i = int((cur - datetime(2026, 12, 5, 11, 0, tzinfo=UTC)) / timedelta(minutes=1))
            if not (interval == "1m" and cur in self.omit_1m):
                rows.append(_mk_bar(symbol, interval, cur, i))
            cur += step
        return rows


async def _seed_contract_and_history(database, symbol: str, *, drop_1m_open: datetime | None = None):
    async with database.session() as session:
        from tests.unit.test_expanded_engines import _contract
        from titan.modules.market_data.collector import store_candles

        contract = await _contract(session, symbol=symbol)
        base = datetime(2026, 12, 5, 11, 40, tzinfo=UTC)
        bars_1m = [
            _mk_bar(symbol, "1m", base + timedelta(minutes=i), i)
            for i in range(25)
            if base + timedelta(minutes=i) != drop_1m_open
        ]
        await store_candles(session, contract.id, bars_1m)
        # Pre-existing 3m/5m history (as after bootstrap backfill) up to 12:00.
        bars_3m = [
            _mk_bar(symbol, "3m", datetime(2026, 12, 5, 11, 30, tzinfo=UTC) + timedelta(minutes=3 * i), 3 * i)
            for i in range(10)
        ]
        bars_5m = [
            _mk_bar(symbol, "5m", datetime(2026, 12, 5, 11, 20, tzinfo=UTC) + timedelta(minutes=5 * i), 5 * i)
            for i in range(8)
        ]
        await store_candles(session, contract.id, bars_3m)
        await store_candles(session, contract.id, bars_5m)


@pytest.mark.asyncio
async def test_smd_derives_3m_and_5m_from_fresh_1m_without_extra_http(database, settings):
    symbol = "DERIVE-OK-SWAP-USDT"
    await _seed_contract_and_history(database, symbol)
    client = MultiTfClient()
    result = await sync_shared_market_candles(
        database,
        client,
        settings,
        timeframes=("1m", "3m", "5m"),
        target_bars=600,
        now=NOW,  # type: ignore[arg-type]
    )
    assert result["failed"] == 0
    assert result["http_saved"] == 2
    # Only 1m used exchange HTTP; 3m and 5m came from exact local 1m aggregation.
    assert client.calls == ["1m"]
    async with database.session() as session:
        contract_id = await session.scalar(select(Contract.id).where(Contract.symbol == symbol))
        assert contract_id is not None
        rows_1m = (
            await session.scalars(
                select(MarketCandle)
                .where(
                    MarketCandle.contract_id == contract_id,
                    MarketCandle.timeframe == "1m",
                    MarketCandle.is_closed.is_(True),
                    MarketCandle.open_time >= datetime(2026, 12, 5, 12, 0, tzinfo=UTC),
                )
                .order_by(MarketCandle.open_time)
            )
        ).all()
        assert [r.open_time.replace(tzinfo=UTC).minute for r in rows_1m] == [0, 1, 2, 3, 4]
        bar_5m = await session.scalar(
            select(MarketCandle).where(
                MarketCandle.contract_id == contract_id,
                MarketCandle.timeframe == "5m",
                MarketCandle.open_time == datetime(2026, 12, 5, 12, 0, tzinfo=UTC),
            )
        )
        assert bar_5m is not None and bar_5m.is_closed
        assert bar_5m.open == rows_1m[0].open
        assert bar_5m.close == rows_1m[-1].close
        assert bar_5m.high == max(r.high for r in rows_1m)
        assert bar_5m.low == min(r.low for r in rows_1m)
        assert bar_5m.volume == sum((r.volume for r in rows_1m), Decimal(0))


@pytest.mark.asyncio
async def test_smd_falls_back_to_http_when_1m_missing_newest_bucket_bar(database, settings):
    symbol = "DERIVE-GAP-SWAP-USDT"
    # Drop 12:04 1m bar -> 12:00-12:05 5m bucket is incomplete; 1m HTTP still omits it.
    await _seed_contract_and_history(database, symbol, drop_1m_open=datetime(2026, 12, 5, 12, 4, tzinfo=UTC))
    client = MultiTfClient(omit_1m={datetime(2026, 12, 5, 12, 4, tzinfo=UTC)})
    result = await sync_shared_market_candles(
        database,
        client,
        settings,
        timeframes=("1m", "5m"),
        target_bars=600,
        now=NOW,  # type: ignore[arg-type]
    )
    assert result["failed"] == 0
    assert result["http_saved"] == 0
    assert set(client.calls) == {"1m", "5m"}


@pytest.mark.asyncio
async def test_smd_flag_off_uses_exchange_http(database, settings):
    symbol = "DERIVE-OFF-SWAP-USDT"
    await _seed_contract_and_history(database, symbol)
    cfg = settings.model_copy(update={"market_data_derive_from_1m": False})
    client = MultiTfClient()
    result = await sync_shared_market_candles(
        database,
        client,
        cfg,
        timeframes=("1m", "3m"),
        target_bars=600,
        now=NOW,  # type: ignore[arg-type]
    )
    assert result["http_saved"] == 0
    assert set(client.calls) == {"1m", "3m"}


def test_worker_wall_clock_phases_keep_smd_at_02_and_isolate_heavy_jobs(settings):
    worker = TitanWorker(settings)
    try:
        worker.configure()
        jobs = {job.id: job for job in worker.scheduler.get_jobs()}
        smd = jobs["shared-market-data"].trigger
        assert type(smd).__name__ == "CronTrigger"
        smd_fields = {f.name: str(f) for f in smd.fields}
        assert smd_fields["second"] == "2"

        # core-intelligence (~92s CPU on 1 vCPU) must start after m=3 SMD+snapshot finish
        # and never preempt m=0..3 SMD runs mid-flight (period stays 5m).
        ci = jobs["core-intelligence"].trigger
        assert type(ci).__name__ == "CronTrigger"
        ci_fields = {f.name: str(f) for f in ci.fields}
        assert ci_fields["minute"] == "3-59/5"
        assert int(ci_fields["second"]) >= 35
        # m=3 :40 + 95s = 315s (m=5 :12): only m=4 SMD shares meaningful CPU.
        assert int(ci_fields["second"]) + 95 <= 315

        # Every job that runs at most once per minute must never fire at :02 with SMD.
        smd_collisions = []
        for name, job in jobs.items():
            if name == "shared-market-data" or type(job.trigger).__name__ != "CronTrigger":
                continue
            fields = {f.name: str(f) for f in job.trigger.fields}
            seconds = [int(x) for x in fields["second"].split(",")]
            if 2 in seconds:
                smd_collisions.append(name)
        assert smd_collisions == []

        st = {f.name: str(f) for f in jobs["short-term-signals"].trigger.fields}
        assert st["minute"] == "*/2" and st["second"] == "26"
    finally:
        import asyncio

        asyncio.run(worker.client.close())
        asyncio.run(worker.database.dispose())


def test_custom_interval_override_falls_back_to_interval_trigger(settings):
    cfg = settings.model_copy(update={"market_data_sync_interval_seconds": 90})
    worker = TitanWorker(cfg)
    try:
        worker.configure()
        job = next(j for j in worker.scheduler.get_jobs() if j.id == "shared-market-data")
        assert type(job.trigger).__name__ == "IntervalTrigger"
        assert job.trigger.interval == timedelta(seconds=90)
    finally:
        import asyncio

        asyncio.run(worker.client.close())
        asyncio.run(worker.database.dispose())


@pytest.mark.asyncio
async def test_sync_shared_isolates_single_contract_flush_failure(database, settings, monkeypatch):
    from sqlalchemy.exc import OperationalError

    import titan.modules.market_data.shared as shared_mod

    await _seed_contract_and_history(database, "ISO-OK-SWAP-USDT")
    await _seed_contract_and_history(database, "ISO-BAD-SWAP-USDT")
    real_sync = shared_mod.sync_candles

    async def flaky_sync(session, client, contract, timeframe, **kw):
        if contract.symbol == "ISO-BAD-SWAP-USDT":
            raise OperationalError(
                "UPDATE contracts", {}, Exception("canceling statement due to lock timeout")
            )
        return await real_sync(session, client, contract, timeframe, **kw)

    monkeypatch.setattr(shared_mod, "sync_candles", flaky_sync)
    result = await sync_shared_market_candles(
        database,
        MultiTfClient(),
        settings,
        timeframes=("1m",),
        target_bars=600,
        now=NOW,  # type: ignore[arg-type]
    )
    assert result["failed"] == 1
    assert result["errors"][0]["symbol"] == "ISO-BAD-SWAP-USDT"
    ok = [r for r in result["reports"] if r["symbol"] == "ISO-OK-SWAP-USDT"]
    assert len(ok) == 1 and ok[0]["status"] in {"PASS", "WARN"}


@pytest.mark.asyncio
async def test_contract_dq_score_skips_sub_point_jitter_but_tracks_risk_gate(database):
    from titan.db.models import CandleSyncState
    from titan.modules.market_data.collector import sync_candles
    from titan.modules.market_data.validation import CandleValidationResult

    symbol = "DQJITTER-SWAP-USDT"
    async with database.session() as session:
        from tests.unit.test_expanded_engines import _contract

        contract = await _contract(session, symbol=symbol)
        contract.data_quality_score = Decimal("99.5")
        session.add(
            CandleSyncState(
                contract_id=contract.id,
                timeframe="1m",
                last_status="WARN",
                quality_score=Decimal("99.5"),
                last_reported_at=NOW,
            )
        )
        cid = contract.id

    class QuietClient:
        async def server_time(self):
            return NOW

        async def klines(self, *a, **kw):
            return []

    async def run_with_score(score: float):
        import titan.modules.market_data.collector as col

        orig = col._recent_window_tuples
        val = CandleValidationResult(
            timeframe="1m",
            input_count=2000,
            valid_count=1990,
            duplicate_count=0,
            out_of_order_count=0,
            invalid_ohlc_count=0,
            missing_bar_count=0,
            open_candle_count=10,
            misaligned_count=0,
            abnormal_volume_count=int(round((100.0 - score) * 2)),
            score=score,
            status="WARN",
            issues=[],
            candles=[],
        )

        async with database.session() as session:
            c = await session.get(Contract, cid)
            assert c is not None
            orig_sum = col.summarize_stored_window
            col.summarize_stored_window = lambda *a, **k: val  # type: ignore[assignment]
            try:
                await sync_candles(
                    session, QuietClient(), c, "1m", target_bars=600, now=NOW, repair_gaps=True
                )  # type: ignore[arg-type]
            finally:
                col.summarize_stored_window = orig_sum  # type: ignore[assignment]
                _ = orig

    # 99.5 -> 99.0 (both WARN, both >=95): sub-1.0 jitter must NOT dirty contracts.
    await run_with_score(99.0)
    async with database.session() as session:
        c = await session.get(Contract, cid)
        assert c is not None and c.data_quality_score == Decimal("99.5")

    # 99.5 -> 94.0 (both WARN, crosses <95 risk gate): MUST update immediately.
    await run_with_score(94.0)
    async with database.session() as session:
        c = await session.get(Contract, cid)
        assert c is not None and c.data_quality_score == Decimal("94.0")
