from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from titan.db.models import Contract, HunterPremoveWatch, HunterTickStat, MarketCandle, OpenInterestHistory
from titan.hunter.premove.features import ContextStats, compute_context_features
from titan.hunter.premove.rules import evaluate_direction, resolve_outcome
from titan.hunter.premove.scanner import run_premove_scan
from titan.workers.jobs import run_hunter_premove_scan

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


# ------------------------------------------------------------------ features


def _stats() -> ContextStats:
    return ContextStats(
        base_vol_mean=100.0, high_window=110.0, low_window=80.0,
        close_now=105.0, close_12_back=100.0, close_48_back=98.0,
    )


def test_context_features_computation() -> None:
    feats = compute_context_features([200.0] * 12, _stats(), price=108.0)
    assert feats["vol_ratio"] == pytest.approx(2.0)
    assert feats["spike_bars"] == 12.0
    assert feats["trend_12bar_pct"] == pytest.approx(8.0)
    assert feats["trend_48bar_pct"] == pytest.approx((108 / 98 - 1) * 100)
    assert feats["dist_low_24h_pct"] == pytest.approx(35.0)
    assert "live_vol_ratio_1m" not in feats

    live = compute_context_features([100.0], _stats(), live_vol_ratio_1m=3.5)
    assert live["vol_ratio"] == pytest.approx(1.0)
    assert live["live_vol_ratio_1m"] == pytest.approx(3.5)


def test_context_features_missing_history_and_guards() -> None:
    stats = ContextStats(100.0, 110.0, 80.0, 105.0, 0.0, 0.0)
    feats = compute_context_features([], stats)
    assert "trend_12bar_pct" not in feats and "trend_48bar_pct" not in feats
    with pytest.raises(ValueError):
        compute_context_features([1.0], ContextStats(0.0, 1.0, 1.0, 1.0, 1.0, 1.0))


# ---------------------------------------------------------------------- rules


def test_volume_alone_is_not_qualified() -> None:
    assess = evaluate_direction("up", {"vol_ratio": 3.0, "spike_bars": 5.0})
    assert assess.signs == {
        "vol_expansion": True, "trend_continuation": False,
        "extension": False, "oi_buildup": False,
    }
    assert assess.readiness == pytest.approx(0.4)
    assert not assess.qualified


def test_qualified_up_needs_corroboration() -> None:
    assess = evaluate_direction(
        "up",
        {"vol_ratio": 2.0, "spike_bars": 3.0, "trend_48bar_pct": 2.0, "dist_low_24h_pct": 30.0},
    )
    assert assess.qualified
    assert assess.readiness == pytest.approx(0.8)  # vol(2) + trend + extension = 4/5


def test_down_rules_include_weakness_and_blowoff() -> None:
    weak = evaluate_direction("down", {"trend_12bar_pct": -1.0})
    assert weak.signs["trend_continuation"] and not weak.qualified
    blowoff = evaluate_direction("down", {"vol_ratio": 2.0, "trend_48bar_pct": 38.0})
    assert blowoff.signs["trend_continuation"]
    assert blowoff.qualified  # vol(2) + trend(1) = 0.6


def test_oi_buildup_threshold() -> None:
    on = evaluate_direction("up", {}, oi_delta_1h_pct=5.0)
    off = evaluate_direction("up", {}, oi_delta_1h_pct=4.9)
    assert on.signs["oi_buildup"] and not off.signs["oi_buildup"]
    with pytest.raises(ValueError):
        evaluate_direction("sideways", {})


def test_resolve_outcome_direction_aware() -> None:
    bars = [(106.0, 99.0, 105.0), (112.0, 104.0, 110.0)]  # high/low/close
    status, fav, adv = resolve_outcome(100.0, "up", bars)
    assert status == "RESOLVED_WIN" and fav == pytest.approx(12.0) and adv == pytest.approx(1.0)
    status, fav, adv = resolve_outcome(100.0, "down", bars)
    assert status == "RESOLVED_LOSS" and adv == pytest.approx(12.0)
    status, _, _ = resolve_outcome(100.0, "up", [(102.0, 98.0, 101.0)])
    assert status == "RESOLVED_EXPIRED"
    with pytest.raises(ValueError):
        resolve_outcome(0.0, "up", [])
    with pytest.raises(ValueError):
        resolve_outcome(100.0, "flat", [])


# ------------------------------------------------------------------- scanner


async def _seed_market(database) -> None:
    async with database.session() as session:
        session.add(
            Contract(
                exchange_id=1, symbol="AAA-SWAP-USDT", internal_symbol="AAA-SWAP-USDT:USDT",
                contract_type="PERPETUAL", trading_status="TRADING",
                base_asset="AAA", quote_asset="USDT", settle_asset="USDT",
                is_active=True, is_crypto=True,
            )
        )
        await session.flush()
        cid = 1
        # closed 5m series: 60 bars, last 12 with 3x volume and an up leg
        for i in range(60):
            t = NOW - timedelta(minutes=5 * (60 - i))
            up_leg = i >= 48
            close = 100.0 + (i - 48) * 1.0 if up_leg else 100.0
            vol = 300.0 if i >= 48 else 100.0
            session.add(MarketCandle(
                contract_id=cid, timeframe="5m", open_time=t, close_time=t + timedelta(minutes=5),
                open=Decimal(str(close)), high=Decimal(str(close + 1)),
                low=Decimal(str(close - 30 if i == 48 else close - 1)), close=Decimal(str(close)),
                volume=Decimal(str(vol)), is_closed=True,
            ))
        for tf, mins in (("15m", 15), ("1h", 60)):
            for i in range(60):
                t = NOW - timedelta(minutes=mins * (60 - i))
                vol = 300.0 if i >= 48 else 100.0
                session.add(MarketCandle(
                    contract_id=cid, timeframe=tf, open_time=t, close_time=t + timedelta(minutes=mins),
                    open=Decimal("100"), high=Decimal("110"), low=Decimal("80"),
                    close=Decimal("105"), volume=Decimal(str(vol)), is_closed=True,
                ))
        # 1m flow buckets: 60 minutes of heavy volume, latest close = fresh price
        for i in range(60):
            t = NOW - timedelta(minutes=60 - i)
            session.add(HunterTickStat(
                contract_id=cid, bucket_time=t, trade_count=50,
                base_volume=Decimal("30"), open=Decimal("100"), high=Decimal("110"),
                low=Decimal("80"), close=Decimal("108" if i == 59 else "105"),
            ))
        session.add(OpenInterestHistory(
            contract_id=cid, observed_at=NOW - timedelta(minutes=70), open_interest=Decimal("1000"),
        ))
        session.add(OpenInterestHistory(
            contract_id=cid, observed_at=NOW - timedelta(minutes=1), open_interest=Decimal("1080"),
        ))
        await session.commit()


@pytest.mark.asyncio
async def test_scan_creates_resolves_and_dedupes_episodes(database) -> None:
    await _seed_market(database)
    result = await run_premove_scan(database, settings=None, now=NOW)  # type: ignore[arg-type]
    assert result["status"] == "OK"
    assert result["contexts_evaluated"] >= 1
    assert result["new_predicted"] >= 1

    async with database.session() as session:
        rows = (await session.scalars(select(HunterPremoveWatch))).all()
        up5 = [r for r in rows if r.direction == "up" and r.timeframe == "5m"]
        assert up5, "expected an up/5m episode"
        row = up5[0]
        assert row.status == "PREDICTED"
        assert row.signs["vol_expansion"] and row.signs["extension"] and row.signs["oi_buildup"]
        assert row.predicted_price == Decimal("108")  # fresh flow price
        assert row.horizon_hours == Decimal("2")
        total = len(rows)

    # second scan must not duplicate active episodes
    await run_premove_scan(database, settings=None, now=NOW + timedelta(minutes=1))  # type: ignore[arg-type]
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(HunterPremoveWatch)) == total

    # move +6% after prediction inside the 2h horizon → WIN on resolution
    async with database.session() as session:
        for i in range(3):
            t = NOW + timedelta(minutes=5 * (i + 1))
            session.add(MarketCandle(
                contract_id=1, timeframe="5m", open_time=t, close_time=t + timedelta(minutes=5),
                open=Decimal("108"), high=Decimal("115"), low=Decimal("107"), close=Decimal("114"),
                volume=Decimal("300"), is_closed=True,
            ))
        await session.commit()
    result2 = await run_premove_scan(database, settings=None, now=NOW + timedelta(hours=3))  # type: ignore[arg-type]
    assert result2["resolved"]["RESOLVED_WIN"] >= 1
    async with database.session() as session:
        row = (await session.scalars(
            select(HunterPremoveWatch).where(HunterPremoveWatch.timeframe == "5m",
                                            HunterPremoveWatch.direction == "up")
        )).first()
        assert row is not None and row.status == "RESOLVED_WIN"
        assert row.favorable_pct is not None and float(row.favorable_pct) >= 5.0


@pytest.mark.asyncio
async def test_premove_job_skips_when_disabled(database, settings) -> None:
    assert settings.hunter_premove_enabled is False
    result = await run_hunter_premove_scan(database, settings)
    assert result["status"] == "SKIPPED"
