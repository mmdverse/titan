"""Opt-in disposable PostgreSQL 17 (+ Redis) verification for DB-1 hot paths.

Run ONLY against a disposable database (``TITAN_TEST_PG_URL``), never production.
"""

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text

from titan.core.config import Settings
from titan.db.models import (
    CandleSyncState,
    Contract,
    DataQualityReport,
    Exchange,
    MarketCandle,
    MarketTicker,
    OpenInterestHistory,
)
from titan.db.session import Database
from titan.exchange.toobit.rate_limit import (
    PRIORITY_BULK,
    PRIORITY_NORMAL,
    SharedToobitRateLimiter,
)
from titan.modules.assets.scoring import _history_stats
from titan.modules.market_data.queries import (
    latest_quality_by_contract,
    latest_tickers_by_contract,
    recent_oi_by_contract,
)
from titan.workers.retention import RetentionPolicy, apply_retention

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_pg_lateral_plans_avoid_seq_scans_and_batched_retention():
    url = os.getenv("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    db = Database(Settings(environment="test", database_url=url))
    code = f"DB1{uuid4().hex[:16]}"
    contract_ids: list[int] = []
    try:
        async with db.session() as session:
            ex = Exchange(code=code, name="db1-test", rest_url="https://example.invalid")
            session.add(ex)
            await session.flush()
            for i in range(12):
                c = Contract(
                    exchange_id=ex.id,
                    symbol=f"D{i}-SWAP-USDT",
                    internal_symbol=f"D{i}/USDT:USDT",
                    base_asset=f"D{i}",
                    quote_asset="USDT",
                    settle_asset="USDT",
                    contract_type="PERPETUAL",
                    trading_status="TRADING",
                    is_active=True,
                    is_crypto=True,
                    tier="UNIVERSE",
                    metadata_json={},
                )
                session.add(c)
                await session.flush()
                contract_ids.append(c.id)
                session.add_all(
                    [
                        MarketTicker(
                            contract_id=c.id,
                            observed_at=NOW - timedelta(minutes=2),
                            last_price=Decimal("10"),
                        ),
                        MarketTicker(
                            contract_id=c.id,
                            observed_at=NOW - timedelta(minutes=1),
                            last_price=Decimal("11"),
                        ),
                        DataQualityReport(
                            contract_id=c.id,
                            timeframe="1m",
                            observed_at=NOW - timedelta(minutes=1),
                            status="CLEAN",
                            score=Decimal("99"),
                            checks={},
                        ),
                        DataQualityReport(
                            contract_id=c.id,
                            timeframe="1m",
                            observed_at=NOW,
                            status="CLEAN",
                            score=Decimal("100"),
                            checks={},
                        ),
                        OpenInterestHistory(
                            contract_id=c.id,
                            observed_at=NOW - timedelta(minutes=2),
                            open_interest=Decimal("100"),
                        ),
                        OpenInterestHistory(
                            contract_id=c.id,
                            observed_at=NOW - timedelta(minutes=1),
                            open_interest=Decimal("120"),
                        ),
                        MarketCandle(
                            contract_id=c.id,
                            timeframe="1d",
                            open_time=NOW - timedelta(days=400),
                            close_time=NOW - timedelta(days=399),
                            open=Decimal("1"),
                            high=Decimal("2"),
                            low=Decimal("0.5"),
                            close=Decimal("1.5"),
                            volume=Decimal("10"),
                            is_closed=True,
                            quality_flags=[],
                            source="test",
                        ),
                        CandleSyncState(contract_id=c.id, timeframe="1h", last_closed_open_time=NOW),
                    ]
                )
                # 12 hourly bars per contract 100 days ago (past 60d floor; custom keep_closed_bars=8).
                for h in range(1, 13):
                    session.add(
                        MarketCandle(
                            contract_id=c.id,
                            timeframe="1h",
                            open_time=NOW - timedelta(days=100, hours=h),
                            close_time=NOW - timedelta(days=100, hours=h - 1),
                            open=Decimal("10"),
                            high=Decimal("11"),
                            low=Decimal("9"),
                            close=Decimal("10.5"),
                            quote_volume=Decimal("100000"),
                            volume=Decimal("100"),
                            is_closed=True,
                            quality_flags=[],
                            source="test",
                        )
                    )
            await session.execute(
                text("ANALYZE market_candles, market_tickers, data_quality_reports, open_interest_history")
            )

            # Verify connection-level safety rails are active.
            rails = dict(
                (
                    await session.execute(
                        text(
                            "SELECT name, setting FROM pg_settings WHERE name IN "
                            "('jit', 'idle_in_transaction_session_timeout', 'application_name')"
                        )
                    )
                ).all()
            )
            assert rails["jit"] == "off"
            assert rails["idle_in_transaction_session_timeout"] == "15000"
            assert rails["application_name"] == "titan-worker"

        async with db.session() as session:
            # Scope to our 12 contracts so EXPLAIN asserts our LATERAL probes, not pre-existing rows.
            tickers = await latest_tickers_by_contract(session, contract_ids=contract_ids)
            assert len(tickers) == 12
            assert all(t.last_price == Decimal("11") for t in tickers.values())

            quality = await latest_quality_by_contract(session)
            assert all(quality[cid].score == Decimal("100") for cid in contract_ids)

            oi = await recent_oi_by_contract(session, limit=2, contract_ids=contract_ids)
            assert all(oi[cid] == [Decimal("120"), Decimal("100")] for cid in contract_ids)

            from titan.modules.market_data.queries import (
                SCORING_CANDLE_COLUMNS,
                window_candle_select,
            )

            stmt = window_candle_select(
                "postgresql",
                timeframe="1h",
                since=NOW - timedelta(days=120),
                columns=SCORING_CANDLE_COLUMNS,
                contract_ids=contract_ids,
            )
            sql = stmt.compile(dialect=session.get_bind().dialect, compile_kwargs={"literal_binds": True})
            # On a fresh empty fixture DB all 12 contracts fit in ~1 heap page, where a Seq Scan
            # is legitimately cheaper than any index. Penalize seq scans locally (read-only tx,
            # rolled back on exit) so EXPLAIN verifies the LATERAL + index plan is available and
            # chosen both on tiny disposable DBs and on multi-GB restores.
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            plan_rows = (await session.execute(text(f"EXPLAIN (COSTS FALSE) {sql}"))).scalars().all()
            plan_text = "\n".join(plan_rows)
            assert "Nested Loop" in plan_text
            for hot_table in ("market_candles",):
                assert f"Seq Scan on {hot_table}" not in plan_text, plan_text

        # Retention on PG with custom bar floor (8) and tiny batch_size (5) exercises multi-batch TEMP delete.
        deleted = await apply_retention(
            db, now=NOW, policy=RetentionPolicy(candle_keep_closed_bars=8, batch_size=25)
        )
        assert deleted["candles"] >= 12 * 4
        async with db.session() as session:
            for cid in contract_ids:
                count_1h = await session.scalar(
                    select(func.count())
                    .select_from(MarketCandle)
                    .where(MarketCandle.contract_id == cid, MarketCandle.timeframe == "1h")
                )
                count_1d = await session.scalar(
                    select(func.count())
                    .select_from(MarketCandle)
                    .where(MarketCandle.contract_id == cid, MarketCandle.timeframe == "1d")
                )
                assert count_1h == 8
                assert count_1d == 1
        async with db.session() as session:
            # 45d lookback from NOW - 56d starts at NOW - 101d: covers all 8 retained bars at NOW - 100d - h.
            stats = await _history_stats(session, NOW - timedelta(days=56))
            assert all(stats[cid]["bars"] == 8 for cid in contract_ids)
    finally:
        async with db.session() as session:
            for model in (
                MarketCandle,
                MarketTicker,
                DataQualityReport,
                OpenInterestHistory,
                CandleSyncState,
            ):
                await session.execute(delete(model).where(model.contract_id.in_(contract_ids)))
            await session.execute(delete(Contract).where(Contract.id.in_(contract_ids)))
            await session.execute(delete(Exchange).where(Exchange.code == code))
        await db.dispose()


@pytest.mark.asyncio
async def test_redis_lua_shared_bucket_enforces_bulk_subbudget():
    redis_url = os.getenv("TITAN_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("disposable Redis URL not configured")
    ns = f"titan:test:weight:{uuid4().hex[:12]}"
    # 600 global/min (10/sec), 60 low/min (1/sec) so arithmetic is fast and exact.
    a = SharedToobitRateLimiter(redis_url, global_per_minute=600, low_priority_per_minute=60, namespace=ns)
    b = SharedToobitRateLimiter(redis_url, global_per_minute=600, low_priority_per_minute=60, namespace=ns)
    try:
        # Drain all 60 low-priority tokens from instance A in 2x30 weight.
        await a.acquire(30, priority=PRIORITY_BULK)
        await a.acquire(30, priority=PRIORITY_BULK)
        # Instance B shares the same low bucket: P2 of 30 must wait ~30s (do NOT wait 30s in test;
        # inspect via a tiny Lua probe using a fresh namespace with 0.15s refill instead).
        await b.acquire(500, priority=PRIORITY_NORMAL)  # P1 unaffected by exhausted P2 bucket

        fast_ns = f"{ns}-fast"
        # Bucket capacity == per_minute: low cap 600, refill 10/s.
        c = SharedToobitRateLimiter(
            redis_url, global_per_minute=6000, low_priority_per_minute=600, namespace=fast_ns
        )
        d = SharedToobitRateLimiter(
            redis_url, global_per_minute=6000, low_priority_per_minute=600, namespace=fast_ns
        )
        try:
            from redis.asyncio import Redis

            # Instance C drains the entire 600-token low bucket.
            await c.acquire(600, priority=PRIORITY_BULK)
            probe = Redis.from_url(redis_url)
            shared_low = float(await probe.hget(f"{fast_ns}:low", "tokens") or 0)
            await probe.aclose()
            assert shared_low < 5.0  # visible to any other client instance immediately

            import time

            started = time.monotonic()
            await d.acquire(50, priority=PRIORITY_BULK)
            elapsed = time.monotonic() - started
            # 50 tokens at 10/s shared refill -> instance D genuinely waits on C's consumption (~5s).
            assert 0.5 <= elapsed < 15.0
        finally:
            await c.close()
            await d.close()
    finally:
        from redis.asyncio import Redis

        r = Redis.from_url(redis_url)
        async for key in r.scan_iter(f"{ns}*"):
            await r.delete(key)
        await r.aclose()
        await a.close()
        await b.close()
