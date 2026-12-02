from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from titan.db.models import Contract, DataQualityReport, MarketCandle, MarketTicker
from titan.domain.enums import AssetTier
from titan.exchange.toobit.schemas import OrderBook
from titan.modules.assets.scoring import (
    AssetEvaluation,
    ScoringWeights,
    evaluate_assets,
    select_tiers,
)


class FakeClient:
    metrics = {"last_latency_ms": 1.0}

    async def order_book(self, symbol: str, limit: int = 20) -> OrderBook:
        return OrderBook(
            symbol=symbol,
            exchange_time=datetime(2026, 1, 1, tzinfo=UTC),
            bids=((Decimal("99.99"), Decimal("1000")),),
            asks=((Decimal("100.01"), Decimal("1000")),),
        )


def make_contract(symbol: str, tier: str = "UNIVERSE") -> Contract:
    return Contract(
        exchange_id=1,
        symbol=symbol,
        internal_symbol=symbol.replace("-SWAP-USDT", "/USDT:USDT"),
        base_asset=symbol.split("-")[0],
        quote_asset="USDT",
        settle_asset="USDT",
        contract_type="PERPETUAL",
        trading_status="TRADING",
        is_active=True,
        tier=tier,
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.01"),
        min_quantity=Decimal("0.01"),
        contract_size=Decimal("1"),
        metadata_json={"symbol": symbol},
    )


def test_weights_must_equal_100() -> None:
    with pytest.raises(ValidationError, match="sum to 100"):
        ScoringWeights(liquidity=30)


@pytest.mark.asyncio
async def test_asset_score_uses_real_liquidity_volume_history_and_quality(database) -> None:
    observed = datetime(2026, 1, 20, tzinfo=UTC)
    async with database.session() as session:
        session.add_all([make_contract("GOOD-SWAP-USDT"), make_contract("THIN-SWAP-USDT")])
        await session.flush()
        contracts = (await session.scalars(select_contract())).all()
        for contract in contracts:
            good = contract.symbol.startswith("GOOD")
            session.add(
                MarketTicker(
                    contract_id=contract.id,
                    observed_at=observed,
                    last_price=Decimal("100"),
                    high_24h=Decimal("105"),
                    low_24h=Decimal("95"),
                    quote_volume_24h=Decimal("10000000" if good else "1000"),
                    bid_quantity=Decimal("1000"),
                    ask_quantity=Decimal("1000"),
                    bid_price=Decimal("99"),
                    ask_price=Decimal("101"),
                    spread_bps=Decimal("2"),
                    open_interest=Decimal("100000" if good else "10"),
                    funding_rate=Decimal("0.0001"),
                    quality_flags=[],
                    is_stale=False,
                )
            )
            session.add(
                DataQualityReport(
                    contract_id=contract.id,
                    timeframe="1h",
                    observed_at=observed,
                    score=Decimal("100" if good else "50"),
                    status="PASS" if good else "FAIL",
                    checks={},
                )
            )
            for hour in range(250):
                session.add(
                    MarketCandle(
                        contract_id=contract.id,
                        timeframe="1h",
                        open_time=observed - timedelta(hours=250 - hour),
                        close_time=observed - timedelta(hours=249 - hour),
                        open=Decimal("100"),
                        high=Decimal("101"),
                        low=Decimal("99"),
                        close=Decimal("100"),
                        volume=Decimal("100"),
                        quote_volume=Decimal("100000" if good else "10"),
                        is_closed=True,
                        quality_flags=[],
                    )
                )
        await session.flush()
        evaluations = await evaluate_assets(session, FakeClient(), observed_at=observed)
        by_symbol = {row.contract.symbol: row for row in evaluations}
        assert by_symbol["GOOD-SWAP-USDT"].score > by_symbol["THIN-SWAP-USDT"].score
        assert by_symbol["GOOD-SWAP-USDT"].eligible
        assert not by_symbol["THIN-SWAP-USDT"].eligible
        assert "INSUFFICIENT_VOLUME" in by_symbol["THIN-SWAP-USDT"].failures


def select_contract():
    from sqlalchemy import select

    return select(Contract)


@pytest.mark.asyncio
async def test_core_is_not_filled_with_weak_assets(database) -> None:
    observed = datetime(2026, 1, 20, tzinfo=UTC)
    async with database.session() as session:
        contracts = [make_contract(f"ASSET{i}-SWAP-USDT") for i in range(60)]
        session.add_all(contracts)
        await session.flush()
        evaluations = []
        for index, contract in enumerate(contracts):
            eligible = index < 38
            evaluations.append(
                AssetEvaluation(
                    contract=contract,
                    score=80 - index / 10 if eligible else 20,
                    components={},
                    eligible=eligible,
                    failures=[] if eligible else ["INSUFFICIENT_VOLUME"],
                    quote_volume=1_000_000 if eligible else 1,
                    spread_bps=2,
                    depth_notional=100_000,
                    daily_range_percent=5,
                    history_bars=500,
                    data_quality=100,
                    funding_rate=0.0001,
                    open_interest_notional=100_000,
                    opportunity_reasons=[],
                )
            )
        result = await select_tiers(session, evaluations, observed_at=observed, max_core=50)
        assert result["core"] == 38
        assert len(result["core_symbols"]) == 38
        assert all(contract.tier != AssetTier.CORE for contract in contracts[38:])
