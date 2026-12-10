from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from titan.db.models import Contract, HunterTickStat
from titan.hunter.data.events import TradeTick
from titan.hunter.data.service import (
    HunterDataService,
    get_hunter_service,
    set_hunter_service,
)
from titan.workers.jobs import run_hunter_data_flush


async def _seed_contract(database, symbol: str = "BTC-SWAP-USDT") -> None:
    async with database.session() as session:
        session.add(
            Contract(
                exchange_id=1,
                symbol=symbol,
                internal_symbol=f"{symbol}:USDT",
                contract_type="PERPETUAL",
                trading_status="TRADING",
                base_asset="BTC",
                quote_asset="USDT",
                settle_asset="USDT",
                is_active=True,
                is_crypto=True,
            )
        )
        await session.commit()


def _tick(trade_id: str, ts_ms: int, price: str = "100", qty: str = "1",
          taker_buy: bool = True) -> TradeTick:
    ts = datetime.fromtimestamp(ts_ms / 1000, tz=UTC)
    return TradeTick(
        symbol="BTC-SWAP-USDT",
        trade_id=trade_id,
        ts=ts,
        price=Decimal(price),
        qty=Decimal(qty),
        taker_buy=taker_buy,
        is_replay=False,
        received_at=ts,
    )


@pytest.mark.asyncio
async def test_flow_rows_persist_and_flush_is_idempotent(database, settings) -> None:
    await _seed_contract(database)
    service = HunterDataService(settings)
    symbols = await service.load_symbols(database)
    assert symbols == ["BTC-SWAP-USDT"]

    # current-minute base keeps the forming bucket inside the grace window at flush
    now_ms = int(datetime.now(tz=UTC).timestamp() * 1000)
    base = (now_ms // 60_000) * 60_000
    service._on_trade(_tick("1", base + 1_000, "100", "2", taker_buy=True))
    service._on_trade(_tick("2", base + 2_000, "104", "3", taker_buy=False))
    service._on_trade(_tick("3", base + 61_000, "101"))  # rollover → one row

    result = await service.flush(database)
    assert result["status"] == "OK"
    assert result["inserted"] == 1

    async with database.session() as session:
        count = await session.scalar(select(func.count()).select_from(HunterTickStat))
        row = (await session.scalars(select(HunterTickStat))).one()
    assert count == 1
    assert row.trade_count == 2
    assert row.buy_trades == 1
    assert row.sell_trades == 1
    assert row.source == "hunter-ws"

    # flushing again with an empty queue inserts nothing new
    result2 = await service.flush(database)
    assert result2["inserted"] == 0


@pytest.mark.asyncio
async def test_duplicate_trades_are_deduped(database, settings) -> None:
    await _seed_contract(database)
    service = HunterDataService(settings)
    await service.load_symbols(database)

    now_ms = int(datetime.now(tz=UTC).timestamp() * 1000)
    base = (now_ms // 60_000) * 60_000
    service._on_trade(_tick("7", base + 1_000, "100"))
    service._on_trade(_tick("7", base + 1_500, "100"))  # same id (WS replay)
    service._on_trade(_tick("6", base + 1_800, "100"))  # older id → dropped
    assert service.counters["deduped"] == 2

    service._on_trade(_tick("8", base + 61_000, "100"))  # rollover → row for base
    result = await service.flush(database)
    assert result["inserted"] == 1
    assert result["flow"]["ticks"] == 2  # only the two unique trades reached the flow


@pytest.mark.asyncio
async def test_unmapped_symbols_never_write(database, settings) -> None:
    service = HunterDataService(settings)  # no contracts seeded → no mapping
    service._on_trade(_tick("1", 1_700_000_000_000, "100"))
    result = await service.flush(database)
    assert result["inserted"] == 0
    assert result["counters"]["unmapped"] >= 1


@pytest.mark.asyncio
async def test_flush_job_skips_when_disabled(database, settings) -> None:
    assert settings.hunter_data_enabled is False
    set_hunter_service(HunterDataService(settings))
    try:
        result = await run_hunter_data_flush(database, settings)
        assert result["status"] == "SKIPPED"
    finally:
        set_hunter_service(None)
    assert get_hunter_service() is None
