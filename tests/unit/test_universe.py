from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from titan.db.models import Contract
from titan.modules.universe.service import parse_contract, sync_universe


def raw_contract(symbol: str, **overrides) -> dict:
    base = symbol.split("-")[0]
    value = {
        "symbol": symbol,
        "status": "TRADING",
        "quoteAsset": "USDT",
        "marginToken": "USDT",
        "inverse": False,
        "underlying": base,
        "indexToken": f"{base}USDT",
        "contractMultiplier": "0.01",
        "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": "0.01", "minPrice": "0.01", "maxPrice": "100000"},
            {"filterType": "LOT_SIZE", "minQty": "0.01", "maxQty": "1000", "stepSize": "0.01"},
            {"filterType": "MIN_NOTIONAL", "minNotional": "0"},
        ],
        "riskLimits": [{"maxLeverage": "50"}],
    }
    value.update(overrides)
    return value


def test_contract_parser_uses_exchange_metadata_not_symbol_popularity() -> None:
    spec = parse_contract(raw_contract("OBSCURE123-SWAP-USDT"))
    assert spec.internal_symbol == "OBSCURE123/USDT:USDT"
    assert spec.is_usdt_perpetual
    assert spec.metadata_valid
    assert spec.tick_size == Decimal("0.01")
    assert spec.max_leverage == Decimal("50")


@pytest.mark.asyncio
async def test_universe_sync_discovers_new_and_deactivates_missing(database) -> None:
    observed = datetime(2026, 1, 1, tzinfo=UTC)
    async with database.session() as session:
        first = await sync_universe(
            session,
            {
                "contracts": [
                    raw_contract("AAA-SWAP-USDT"),
                    raw_contract("BBB-SWAP-USDT"),
                    raw_contract("OLD-SWAP-USDT", status="OFFLINE"),
                ]
            },
            observed_at=observed,
        )
        assert first.discovered == 3
        assert first.eligible_usdt_perpetual == 2
        assert first.created == 3

    async with database.session() as session:
        second = await sync_universe(
            session,
            {"contracts": [raw_contract("AAA-SWAP-USDT"), raw_contract("NEW-SWAP-USDT")]},
            observed_at=observed,
        )
        assert second.created == 1
        assert second.deactivated == 1
        total = await session.scalar(select(func.count()).select_from(Contract))
        assert total == 4
        old = await session.scalar(select(Contract).where(Contract.symbol == "OLD-SWAP-USDT"))
        assert old is not None and not old.is_active
        assert old.tier == "EXCLUDED"

    async with database.session() as session:
        await sync_universe(
            session,
            {"contracts": [raw_contract("OLD-SWAP-USDT"), raw_contract("AAA-SWAP-USDT")]},
            observed_at=observed,
        )
        relisted = await session.scalar(select(Contract).where(Contract.symbol == "OLD-SWAP-USDT"))
        assert relisted is not None and relisted.is_active
        assert relisted.metadata_json["_atl_generation"] == 1
