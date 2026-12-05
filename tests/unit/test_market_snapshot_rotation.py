from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select

from titan.core.config import Settings
from titan.db.models import Contract, MarketTicker, OpenInterestHistory
from titan.modules.universe.market_snapshot import (
    _ContractRef,
    capture_market_snapshot,
    select_open_interest_batch,
)

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


def test_oi_rotation_covers_full_market_and_prioritizes_missing() -> None:
    contracts = [_ContractRef(id=i, symbol=f"C{i}-SWAP-USDT", index_key="") for i in range(1, 8)]
    latest = {c.id: (Decimal("10"), NOW - timedelta(minutes=1)) for c in contracts if c.id not in {3, 6}}
    seen: set[int] = set()
    for minute in range(5):
        at = NOW + timedelta(minutes=minute)
        batch = select_open_interest_batch(
            contracts,
            observed_at=at,
            latest_oi=latest,
            batch_size=2,
            stale_after_seconds=900,
        )
        assert len(batch) <= 2
        seen.update(c.id for c in batch)
        if minute == 0:
            # Missing-OI contracts 3 and 6 must be prioritized immediately.
            assert {c.id for c in batch} == {3, 6}
        # Simulate persisting the fetched batch (as capture_market_snapshot does).
        for c in batch:
            latest[c.id] = (Decimal("10"), at)
    assert seen == {c.id for c in contracts}


class _FakeSnapshotClient:
    def __init__(self, session, settings: Settings):
        self.session = session
        self.settings = settings
        self.metrics: dict[str, Any] = {"last_latency_ms": 1.0}
        self.oi_calls: list[str] = []
        self.tx_open_during_http: list[bool] = []
        self.fail_oi_for: set[str] = set()

    def _record_tx(self) -> None:
        self.tx_open_during_http.append(self.session.in_transaction())

    async def server_time(self) -> datetime:
        self._record_tx()
        return NOW

    async def tickers(self) -> list[dict[str, Any]]:
        self._record_tx()
        ts = int(NOW.timestamp() * 1000)
        return [
            {"s": f"C{i}-SWAP-USDT", "c": "100", "o": "99", "pc": "1", "qv": "5000000", "t": ts}
            for i in range(1, 6)
        ]

    async def book_tickers(self) -> list[dict[str, Any]]:
        self._record_tx()
        return [
            {"s": f"C{i}-SWAP-USDT", "b": "99.9", "a": "100.1", "t": int(NOW.timestamp() * 1000)}
            for i in range(1, 6)
        ]

    async def mark_prices(self) -> list[dict[str, Any]]:
        self._record_tx()
        ts = int(NOW.timestamp() * 1000)
        return [{"symbolId": f"C{i}-SWAP-USDT", "price": "100", "time": ts} for i in range(1, 6)]

    async def funding_rates(self) -> list[dict[str, Any]]:
        self._record_tx()
        return [{"symbol": f"C{i}-SWAP-USDT", "rate": "0.0001"} for i in range(1, 6)]

    async def index_prices(self) -> dict[str, Any]:
        self._record_tx()
        return {"index": {}}

    async def open_interest(self, symbol: str) -> list[dict[str, Any]]:
        self._record_tx()
        self.oi_calls.append(symbol)
        if symbol in self.fail_oi_for:
            raise RuntimeError("simulated OI failure")
        return [{"symbol": symbol, "size": "250"}]


@pytest.mark.asyncio
async def test_snapshot_releases_db_tx_before_http_and_carries_forward_oi(database, settings) -> None:
    settings = settings.model_copy(update={"open_interest_batch_size": 2, "open_interest_stale_seconds": 600})
    async with database.session() as session:
        for i in range(1, 6):
            session.add(
                Contract(
                    exchange_id=1,
                    symbol=f"C{i}-SWAP-USDT",
                    internal_symbol=f"C{i}/USDT:USDT",
                    base_asset=f"C{i}",
                    quote_asset="USDT",
                    settle_asset="USDT",
                    contract_type="PERPETUAL",
                    trading_status="TRADING",
                    is_active=True,
                    is_crypto=True,
                    tier="UNIVERSE",
                    metadata_json={},
                )
            )
        await session.flush()
        ids = (await session.scalars(select(Contract.id).order_by(Contract.id))).all()
        # Pre-existing OI for contracts 3, 4, 5 (1 and 2 have none -> prioritized first).
        for cid in ids[2:]:
            session.add(
                OpenInterestHistory(
                    contract_id=cid,
                    observed_at=NOW - timedelta(minutes=2),
                    open_interest=Decimal("111"),
                )
            )

        fake = _FakeSnapshotClient(session, settings)
        result = await capture_market_snapshot(session, fake, observed_at=NOW)  # type: ignore[arg-type]

        # Every HTTP call must run with NO open DB transaction.
        assert fake.tx_open_during_http
        assert not any(fake.tx_open_during_http)
        assert result["snapshots"] == 5
        assert result["open_interest_fetched"] == 2
        assert set(fake.oi_calls) == {"C1-SWAP-USDT", "C2-SWAP-USDT"}

        tickers = {row.contract_id: row for row in (await session.scalars(select(MarketTicker))).all()}
        assert tickers[ids[0]].open_interest == Decimal("250")
        assert tickers[ids[1]].open_interest == Decimal("250")
        for cid in ids[2:]:
            # Carried forward: scoring's require_open_interest hard filter must not flap.
            assert tickers[cid].open_interest == Decimal("111")
            assert "MISSING_OPEN_INTEREST" not in tickers[cid].quality_flags
            assert "STALE_OPEN_INTEREST" not in tickers[cid].quality_flags

        # OI history only appended for freshly fetched contracts (2 + 3 pre-existing = 5 rows).
        assert await session.scalar(select(func.count()).select_from(OpenInterestHistory)) == 5


@pytest.mark.asyncio
async def test_snapshot_flags_stale_oi_when_prioritized_fetch_fails(database, settings) -> None:
    settings = settings.model_copy(update={"open_interest_batch_size": 1, "open_interest_stale_seconds": 600})
    async with database.session() as session:
        session.add(
            Contract(
                exchange_id=1,
                symbol="OLD-SWAP-USDT",
                internal_symbol="OLD/USDT:USDT",
                base_asset="OLD",
                quote_asset="USDT",
                settle_asset="USDT",
                contract_type="PERPETUAL",
                trading_status="TRADING",
                is_active=True,
                is_crypto=True,
                tier="UNIVERSE",
                metadata_json={},
            )
        )
        await session.flush()
        cid = await session.scalar(select(Contract.id))
        assert cid is not None
        session.add(
            OpenInterestHistory(
                contract_id=cid,
                observed_at=NOW - timedelta(minutes=30),
                open_interest=Decimal("500"),
            )
        )
        fake = _FakeSnapshotClient(session, settings)
        fake.fail_oi_for.add("OLD-SWAP-USDT")

        result = await capture_market_snapshot(session, fake, observed_at=NOW)  # type: ignore[arg-type]
        assert result["open_interest_errors"] == 1
        ticker = await session.scalar(select(MarketTicker))
        assert ticker is not None
        assert ticker.open_interest == Decimal("500")
        assert "STALE_OPEN_INTEREST" in ticker.quality_flags
        assert "MISSING_OPEN_INTEREST" not in ticker.quality_flags
