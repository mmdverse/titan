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


@pytest.mark.asyncio
async def test_pg_stored_window_summary_matches_python_bit_exact_and_repairs_gap():
    url = os.getenv("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    from titan.exchange.toobit.client import INTERVAL_MS
    from titan.exchange.toobit.schemas import Candle
    from titan.modules.market_data.collector import (
        _STORED_WINDOW_SUMMARY_SQL,
        _gap_ranges_from_opens,
        _recent_window_tuples,
        _stored_window_summary_pg,
        store_candles,
        sync_candles,
    )
    from titan.modules.market_data.validation import summarize_stored_window

    db = Database(Settings(environment="test", database_url=url))
    code = f"W{uuid4().hex[:16]}"
    now = datetime(2026, 12, 5, 12, 5, 3, tzinfo=UTC)
    base = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)
    cids: list[int] = []
    ex_id: int | None = None

    def bar(open_t: datetime, vol: str = "10", closed: bool = True) -> Candle:
        return Candle(
            symbol="W0-SWAP-USDT",
            timeframe="1m",
            open_time=open_t,
            close_time=open_t + timedelta(minutes=1),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100.5"),
            volume=Decimal(vol),
            quote_volume=None,
            trade_count=None,
            taker_buy_base_volume=None,
            taker_buy_quote_volume=None,
            is_closed=closed,
        )

    class GapClient:
        async def server_time(self) -> datetime:
            return now

        async def klines(self, symbol, interval, *, start_time=None, end_time=None, limit=1000, **kw):
            return []

    try:
        async with db.session() as session:
            ex = Exchange(code=code, name="win-test", rest_url="https://example.invalid")
            session.add(ex)
            await session.flush()
            ex_id = ex.id
            for sym in ("W0-SWAP-USDT", "W1-SWAP-USDT"):
                c = Contract(
                    exchange_id=ex.id,
                    symbol=sym,
                    internal_symbol=sym.replace("-SWAP-", "/") + ":USDT",
                    base_asset=sym.split("-")[0],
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
                cids.append(c.id)
            # 41 closed bars with a 2-minute gap at minute 10..11, even positive-volume count (40),
            # one extreme-volume bar, plus one still-forming bar at 12:05.
            bars = [
                bar(
                    base + timedelta(minutes=i),
                    vol="25000" if i == 20 else ("0" if i == 30 else "10"),
                )
                for i in range(41)
                if i not in {10, 11}
            ]
            bars.append(bar(base + timedelta(minutes=41), closed=False))
            await store_candles(session, cids[0], bars)

        async with db.session() as session:
            tuples = await _recent_window_tuples(session, cids[0], "1m", limit=2000)
            py_val = summarize_stored_window(tuples, "1m", reference_candles=[], now=now)
            closed_opens = [o for o, ct, _, isc in tuples if isc and ct <= now]
            py_gaps = _gap_ranges_from_opens(closed_opens, "1m")
            pg_val, pg_first_gap, pg_last_closed = await _stored_window_summary_pg(
                session, cids[0], "1m", limit=2000, reference_candles=[], now=now
            )
            assert pg_val.as_dict() == py_val.as_dict()
            assert pg_val.missing_bar_count == 2
            assert pg_val.abnormal_volume_count == 1
            assert pg_val.open_candle_count == 1
            assert pg_first_gap == (py_gaps[0] if py_gaps else None)
            assert pg_last_closed == base + timedelta(minutes=40)

            # Empty contract -> identical EMPTY_DATA result.
            empty_py = summarize_stored_window([], "1m", reference_candles=[], now=now)
            empty_pg, empty_gap, empty_last = await _stored_window_summary_pg(
                session, cids[1], "1m", limit=2000, reference_candles=[], now=now
            )
            assert empty_pg.as_dict() == empty_py.as_dict()
            assert empty_gap is None and empty_last is None

            # Planner must use the (contract_id, timeframe, open_time) index, never Seq Scan.
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            plan_rows = (
                (
                    await session.execute(
                        text("EXPLAIN " + _STORED_WINDOW_SUMMARY_SQL.text),
                        {
                            "cid": cids[0],
                            "tf": "1m",
                            "lim": 2000,
                            "now": now,
                            "expected_ms": INTERVAL_MS["1m"],
                        },
                    )
                )
                .scalars()
                .all()
            )
            plan_text = "\n".join(plan_rows)
            assert "Seq Scan on market_candles" not in plan_text

        # End-to-end gap repair through sync_candles on PG.
        class RepairClient(GapClient):
            async def klines(self, symbol, interval, *, start_time=None, end_time=None, limit=1000, **kw):
                if start_time is None:
                    return []
                ref_now = kw.get("server_now") or now
                s = datetime.fromtimestamp(start_time / 1000, tz=UTC)
                e = datetime.fromtimestamp(end_time / 1000, tz=UTC) if end_time else ref_now
                out = []
                cur = s
                while cur <= e and cur <= ref_now and len(out) < limit:
                    out.append(bar(cur, closed=cur + timedelta(minutes=1) <= ref_now))
                    cur += timedelta(minutes=1)
                return out

        async with db.session() as session:
            contract = await session.get(Contract, cids[0])
            assert contract is not None
            res = await sync_candles(
                session,
                RepairClient(),
                contract,
                "1m",
                target_bars=600,
                now=now,
                repair_gaps=True,  # type: ignore[arg-type]
            )
            assert res["gap_repairs"] == 1
            val = res["validation"]
            assert val.missing_bar_count == 0
            tuples_after = await _recent_window_tuples(session, cids[0], "1m", limit=2000)
            py_after = summarize_stored_window(tuples_after, "1m", reference_candles=[], now=now)
            assert val.as_dict() == py_after.as_dict()
            state = await session.get(CandleSyncState, (cids[0], "1m"))
            assert state is not None
            expected_last_closed = max(o for o, ct, _, isc in tuples_after if isc and ct <= now)
            assert state.last_closed_open_time == expected_last_closed
            assert state.last_closed_open_time >= base + timedelta(minutes=40)

        # Clean steady-state tick (t+1m): fast path must skip full 2,000-row median scan,
        # use an Index Only Scan for counts, and stay bit-identical to Python summary.
        from titan.modules.market_data import collector as col_mod

        now2 = now + timedelta(minutes=1)
        full_calls = {"n": 0}
        orig_full = col_mod._stored_window_summary_pg

        async def spy_full(*args, **kwargs):
            full_calls["n"] += 1
            return await orig_full(*args, **kwargs)

        col_mod._stored_window_summary_pg = spy_full  # type: ignore[assignment]
        try:
            async with db.session() as session:
                await session.execute(text("SET LOCAL enable_seqscan = off"))
                io_plan = "\n".join(
                    (
                        await session.execute(
                            text("EXPLAIN " + col_mod._STORED_WINDOW_COUNTS_IO_SQL.text),
                            {
                                "cid": cids[0],
                                "tf": "1m",
                                "lim": 2000,
                                "last_closed": now2.replace(second=0) - timedelta(minutes=1),
                            },
                        )
                    )
                    .scalars()
                    .all()
                )
                assert "Index Only Scan" in io_plan

            async with db.session() as session:
                # Force clean state: the previous window had 1 extreme-volume bar (WARN).
                # Seed a fresh all-clean contract window first so PASS/100.0 is recorded.
                c2 = await session.get(Contract, cids[1])
                assert c2 is not None
                await store_candles(
                    session,
                    cids[1],
                    [bar(base + timedelta(minutes=i)) for i in range(41)]
                    + [bar(base + timedelta(minutes=41), closed=False)],
                )
                r1 = await sync_candles(
                    session,
                    RepairClient(),
                    c2,
                    "1m",
                    target_bars=600,
                    now=now,
                    repair_gaps=True,  # type: ignore[arg-type]
                )
                assert r1["validation"].status == "PASS"
                assert r1["validation"].score == 100.0
            after_r1 = full_calls["n"]
            assert after_r1 == 1  # initial sync without prior state always runs full summary
            async with db.session() as session:
                c2 = await session.get(Contract, cids[1])
                assert c2 is not None
                r2 = await sync_candles(
                    session,
                    RepairClient(),
                    c2,
                    "1m",
                    target_bars=600,
                    now=now2,
                    repair_gaps=True,  # type: ignore[arg-type]
                )
                assert full_calls["n"] == after_r1, "clean tick must use index-only fast path"
                tuples2 = await _recent_window_tuples(session, cids[1], "1m", limit=2000)
                py2 = summarize_stored_window(tuples2, "1m", reference_candles=[], now=now2)
                got2 = r2["validation"].as_dict()
                got2["issues"] = []
                assert got2 == py2.as_dict()

            # Next tick (t+2m) injects a 5,000x volume spike -> fast path must bail out to full
            # summary and detect ABNORMAL_VOLUME exactly like the Python reference.
            now3 = now + timedelta(minutes=2)

            class SpikeClient(GapClient):
                async def klines(self, symbol, interval, *, start_time=None, end_time=None, limit=1000, **kw):
                    s = datetime.fromtimestamp(start_time / 1000, tz=UTC) if start_time else now2
                    out = []
                    cur = s
                    while cur <= now3:
                        vol = "50000" if cur == now2.replace(second=0) else "10"
                        out.append(bar(cur, vol=vol, closed=cur + timedelta(minutes=1) <= now3))
                        cur += timedelta(minutes=1)
                    return out

            async with db.session() as session:
                c2 = await session.get(Contract, cids[1])
                assert c2 is not None
                r3 = await sync_candles(
                    session,
                    SpikeClient(),
                    c2,
                    "1m",
                    target_bars=600,
                    now=now3,
                    repair_gaps=True,  # type: ignore[arg-type]
                )
                assert full_calls["n"] == after_r1 + 1, "volume spike must fall back to full median scan"
                tuples3 = await _recent_window_tuples(session, cids[1], "1m", limit=2000)
                py3 = summarize_stored_window(tuples3, "1m", reference_candles=[], now=now3)
                assert r3["validation"].as_dict() == py3.as_dict()
                assert r3["validation"].abnormal_volume_count == 1
        finally:
            col_mod._stored_window_summary_pg = orig_full  # type: ignore[assignment]
    finally:
        async with db.session() as session:
            if cids:
                await session.execute(delete(MarketCandle).where(MarketCandle.contract_id.in_(cids)))
                await session.execute(
                    delete(DataQualityReport).where(DataQualityReport.contract_id.in_(cids))
                )
                await session.execute(delete(CandleSyncState).where(CandleSyncState.contract_id.in_(cids)))
                await session.execute(delete(Contract).where(Contract.id.in_(cids)))
            if ex_id is not None:
                await session.execute(delete(Exchange).where(Exchange.id == ex_id))
        await db.dispose()
