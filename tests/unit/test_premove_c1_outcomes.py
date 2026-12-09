from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tests.unit.test_expanded_engines import _contract
from titan.db.models import MarketCandle, PremoveShadowSignal
from titan.modules.premove.c1_shadow import backfill_c1_outcomes

T = datetime(2026, 1, 1, tzinfo=UTC)


def candle(contract_id, day, close="98"):
    opened = T + timedelta(days=day)
    return MarketCandle(
        contract_id=contract_id,
        timeframe="1d",
        open_time=opened,
        close_time=opened + timedelta(days=1),
        open=Decimal("100"),
        high=Decimal("102"),
        low=Decimal("95"),
        close=Decimal(close),
        volume=Decimal("100"),
        is_closed=True,
        source="test",
    )


async def setup_row(session):
    contract = await _contract(session, symbol="TEST-SWAP-USDT")
    row = PremoveShadowSignal(
        dedupe_key="test",
        contract_id=contract.id,
        signal_time=T,
        timeframe="1d",
        direction="SHORT",
        thresholds_version="test",
        features={},
    )
    session.add(row)
    await session.flush()
    return contract, row


@pytest.mark.asyncio
async def test_progressive_backfill_and_idempotence(database):
    async with database.session() as session:
        contract, row = await setup_row(session)
        session.add(candle(contract.id, 1))
        await session.flush()
        await backfill_c1_outcomes(session)
        assert row.ret_1d == pytest.approx(Decimal("-.02"))
        assert row.ret_2d is None and row.ret_5d is None
        session.add_all([candle(contract.id, i) for i in (2, 3, 4, 5)])
        await session.flush()
        result = await backfill_c1_outcomes(session)
        assert result["filled"] == 1
        assert row.ret_2d == pytest.approx(Decimal("-.02"))
        assert row.ret_3d == pytest.approx(Decimal("-.02"))
        assert row.ret_5d == pytest.approx(Decimal("-.02"))
        assert (await backfill_c1_outcomes(session))["filled"] == 0


@pytest.mark.asyncio
async def test_missing_day_never_shifts_horizons(database):
    async with database.session() as session:
        contract, row = await setup_row(session)
        session.add_all([candle(contract.id, i) for i in (1, 3, 4, 5)])
        await session.flush()
        await backfill_c1_outcomes(session)
        assert row.ret_1d is not None and row.ret_2d is None and row.ret_3d is None
        session.add(candle(contract.id, 2))
        await session.flush()
        await backfill_c1_outcomes(session)
        assert row.ret_2d is not None and row.ret_5d is not None


@pytest.mark.asyncio
async def test_mismatched_existing_entry_not_mixed(database):
    async with database.session() as session:
        contract, row = await setup_row(session)
        row.entry_open = Decimal("110")
        session.add(candle(contract.id, 1))
        await session.flush()
        assert (await backfill_c1_outcomes(session))["filled"] == 0
        assert row.ret_1d is None


@pytest.mark.asyncio
async def test_postgres_progressive_backfill():
    """Only use a disposable PostgreSQL database, never production."""
    import os

    from titan.core.config import Settings
    from titan.db.base import Base
    from titan.db.session import Database

    url = os.getenv("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    db = Database(Settings(environment="test", database_url=url))
    try:
        async with db.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await test_progressive_backfill_and_idempotence(db)
    finally:
        await db.dispose()
