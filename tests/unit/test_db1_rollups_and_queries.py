from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from titan.db.models import (
    AssetRanking,
    AssetRotationHistory,
    AssetScore,
    CandleSyncState,
    Contract,
    DataQualityReport,
    JobRun,
    MarketTicker,
    OpenInterestHistory,
    RuntimeState,
    SystemEvent,
    TimeframeSyncState,
)
from titan.domain.enums import AssetTier
from titan.modules.assets.scoring import (
    AssetEvaluation,
    persist_asset_scores,
    select_tiers,
)
from titan.modules.market_data.queries import (
    latest_core_rotation_entries,
    latest_quality_by_contract,
    latest_tickers_by_contract,
    recent_oi_by_contract,
)
from titan.workers.jobs import (
    _cursor,
    _missing_timeframes,
    _overdue_market_timeframes,
    _save_cursor,
)

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


async def _contract(session, idx: int) -> Contract:
    row = Contract(
        exchange_id=1,
        symbol=f"T{idx}-SWAP-USDT",
        internal_symbol=f"T{idx}/USDT:USDT",
        base_asset=f"T{idx}",
        quote_asset="USDT",
        settle_asset="USDT",
        contract_type="PERPETUAL",
        trading_status="TRADING",
        is_active=True,
        is_crypto=True,
        tier=AssetTier.UNIVERSE,
        metadata_json={},
    )
    session.add(row)
    await session.flush()
    return row


def _eval(
    contract: Contract,
    score: float = 75.0,
    eligible: bool = True,
    failures: list[str] | None = None,
) -> AssetEvaluation:
    return AssetEvaluation(
        contract=contract,
        score=score,
        components={"volume": 50.0},
        eligible=eligible,
        failures=failures or [],
        quote_volume=5_000_000.0,
        spread_bps=2.0,
        depth_notional=100_000.0,
        daily_range_percent=5.0,
        history_bars=500,
        data_quality=99.0,
        funding_rate=0.0001,
        open_interest_notional=1_000_000.0,
        opportunity_score=0.8,
        opportunity_reasons=["test"],
    )


@pytest.mark.asyncio
async def test_score_rollup_always_updates_contract_and_writes_on_change_or_hour(database) -> None:
    async with database.session() as session:
        c = await _contract(session, 1)
        # Hourly anchor: writes first row.
        await persist_asset_scores(session, [_eval(c, 70.0)], NOW)
        assert await session.scalar(select(func.count()).select_from(AssetScore)) == 1

        # 5 minutes later, same eligibility/failures: Contract.asset_score updates, AssetScore rolls up.
        await persist_asset_scores(session, [_eval(c, 82.5)], NOW + timedelta(minutes=5))
        assert float(c.asset_score) == pytest.approx(82.5)
        assert await session.scalar(select(func.count()).select_from(AssetScore)) == 1

        # 10 minutes later, hard-filter failure appears: must persist immediately (state change).
        await persist_asset_scores(
            session,
            [_eval(c, 40.0, eligible=False, failures=["STALE_OR_MISSING_TICKER"])],
            NOW + timedelta(minutes=10),
        )
        assert await session.scalar(select(func.count()).select_from(AssetScore)) == 2

        # 15 minutes later, unchanged failure state: rolled up.
        await persist_asset_scores(
            session,
            [_eval(c, 41.0, eligible=False, failures=["STALE_OR_MISSING_TICKER"])],
            NOW + timedelta(minutes=15),
        )
        assert await session.scalar(select(func.count()).select_from(AssetScore)) == 2

        # Next hourly anchor (13:00): always persists an hourly snapshot.
        await persist_asset_scores(
            session,
            [_eval(c, 41.5, eligible=False, failures=["STALE_OR_MISSING_TICKER"])],
            NOW + timedelta(hours=1),
        )
        assert await session.scalar(select(func.count()).select_from(AssetScore)) == 3


@pytest.mark.asyncio
async def test_core_rotation_lookup_matches_full_scan_and_ranking_rollup(database) -> None:
    async with database.session() as session:
        c1 = await _contract(session, 1)
        c2 = await _contract(session, 2)
        for contract, when in (
            (c1, NOW - timedelta(hours=10)),
            (c1, NOW - timedelta(hours=2)),
            (c2, NOW - timedelta(hours=5)),
        ):
            session.add(
                AssetRotationHistory(
                    contract_id=contract.id,
                    observed_at=when,
                    from_tier=AssetTier.UNIVERSE,
                    to_tier=AssetTier.CORE,
                    reason="promoted",
                )
            )
        # Distractor: demotion AFTER the last promotion must not count as core entry.
        session.add(
            AssetRotationHistory(
                contract_id=c2.id,
                observed_at=NOW - timedelta(hours=1),
                from_tier=AssetTier.CORE,
                to_tier=AssetTier.UNIVERSE,
                reason="demoted",
            )
        )
        await session.flush()
        entries = await latest_core_rotation_entries(session)
        aware = {cid: (ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts) for cid, ts in entries.items()}
        assert aware[c1.id] == NOW - timedelta(hours=2)
        assert aware[c2.id] == NOW - timedelta(hours=5)

        # First select_tiers at 12:05 (non-anchor): no prior ranking rows -> writes both.
        await select_tiers(session, [_eval(c1, 90), _eval(c2, 80)], observed_at=NOW + timedelta(minutes=5))
        assert await session.scalar(select(func.count()).select_from(AssetRanking)) == 2
        # Same tiers/ranks at 12:10: rolled up, but Contract.tier/rank still updated.
        await select_tiers(session, [_eval(c1, 91), _eval(c2, 79)], observed_at=NOW + timedelta(minutes=10))
        assert await session.scalar(select(func.count()).select_from(AssetRanking)) == 2
        # At 13:00 hourly anchor: writes both again.
        await select_tiers(session, [_eval(c1, 92), _eval(c2, 78)], observed_at=NOW + timedelta(hours=1))
        assert await session.scalar(select(func.count()).select_from(AssetRanking)) == 4


@pytest.mark.asyncio
async def test_latest_queries_match_naive_semantics(database) -> None:
    async with database.session() as session:
        c1 = await _contract(session, 1)
        c2 = await _contract(session, 2)
        inactive = await _contract(session, 3)
        inactive.is_active = False
        for c in (c1, c2, inactive):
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
                        contract_id=c.id, observed_at=NOW - timedelta(minutes=2), open_interest=Decimal("100")
                    ),
                    OpenInterestHistory(
                        contract_id=c.id, observed_at=NOW - timedelta(minutes=1), open_interest=Decimal("120")
                    ),
                ]
            )
        await session.flush()

        tickers = await latest_tickers_by_contract(session)
        assert set(tickers) == {c1.id, c2.id}  # inactive excluded on default scope
        assert tickers[c1.id].last_price == Decimal("11")

        quality = await latest_quality_by_contract(session)
        assert quality[c2.id].score == Decimal("100")

        oi = await recent_oi_by_contract(session, limit=2)
        assert oi[c1.id] == [Decimal("120"), Decimal("100")]


@pytest.mark.asyncio
async def test_sync_state_due_overdue_and_runtime_cursors(database) -> None:
    tfs = ("1m", "5m", "15m")
    async with database.session() as session:
        c1 = await _contract(session, 1)
        c2 = await _contract(session, 2)
        # Only c1 has 1m state -> 1m is still missing for c2; 5m has both -> covered.
        session.add_all(
            [
                CandleSyncState(contract_id=c1.id, timeframe="1m", last_closed_open_time=NOW),
                CandleSyncState(contract_id=c1.id, timeframe="5m", last_closed_open_time=NOW),
                CandleSyncState(contract_id=c2.id, timeframe="5m", last_closed_open_time=NOW),
            ]
        )
    missing = await _missing_timeframes(database, tfs)
    assert missing == ("1m", "15m")

    # Legacy JobRun seed: 1m clean 10m ago (overdue), 5m clean just now (not overdue), 15m unknown (overdue).
    async with database.session() as session:
        session.add_all(
            [
                JobRun(
                    job_name="shared-market-data",
                    started_at=NOW - timedelta(minutes=10),
                    finished_at=NOW - timedelta(minutes=9),
                    status="SUCCESS",
                    details={
                        "result": {
                            "timeframes": ["1m"],
                            "failed": 0,
                            "observed_at": (NOW - timedelta(minutes=10)).isoformat(),
                        }
                    },
                ),
                JobRun(
                    job_name="shared-market-data",
                    started_at=NOW,
                    finished_at=NOW,
                    status="SUCCESS",
                    details={
                        "result": {
                            "timeframes": ["5m"],
                            "failed": 0,
                            "observed_at": NOW.isoformat(),
                        }
                    },
                ),
            ]
        )
    overdue = await _overdue_market_timeframes(database, tfs, NOW)
    assert set(overdue) == {"1m", "15m"}

    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(TimeframeSyncState)) == 3

    # Rotation cursor: legacy SystemEvent fallback once, then RuntimeState in-place updates.
    async with database.session() as session:
        session.add(
            SystemEvent(
                level="INFO",
                component="atl-monitor",
                event_type="ROTATION_CURSOR",
                message="legacy",
                details={"next_after_id": 42},
            )
        )
    assert await _cursor(database, "atl-monitor") == 42
    await _save_cursor(database, "atl-monitor", 99)
    await _save_cursor(database, "atl-monitor", 120)
    assert await _cursor(database, "atl-monitor") == 120
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(RuntimeState)) == 1
