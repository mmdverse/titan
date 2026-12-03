from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import func, select

from titan.db.models import (
    Contract,
    Exchange,
    FloorAlert,
    FloorAlertEvent,
    FloorLevel,
    MarketCandle,
)
from titan.modules.floors.config import PRESETS, get_floor_settings, settings_as_dict
from titan.modules.floors.engine import decide_stage, detect_floor_candidates
from titan.modules.floors.evaluation import evaluate_floor_history
from titan.modules.floors.service import apply_floor_preset, scan_contract_floors
from titan.modules.universe.classification import classify_asset


def test_asset_classification_uses_metadata_not_symbol_name() -> None:
    btc = classify_asset({"isRwa": False, "categories": ["PoW"], "underlying": "BTC"}, "BTC")
    silver = classify_asset({"isRwa": True, "rwaType": "STOCK", "categories": ["TradFi"]}, "XAG")
    euro = classify_asset({"isRwa": True, "categories": ["TradFi", "Forex"]}, "EUR")
    index = classify_asset({"isRwa": True, "rwaType": "STOCK", "categories": []}, "HK50")
    obscure = classify_asset({"isRwa": False, "categories": []}, "OBSCURE")
    assert btc.is_crypto and btc.asset_class == "CRYPTO"
    assert not silver.is_crypto and silver.asset_class == "METAL"
    assert not euro.is_crypto and euro.asset_class == "FOREX"
    assert not index.is_crypto and index.asset_class == "INDEX"
    assert obscure.is_crypto


def _frame(rows: int = 300) -> pd.DataFrame:
    index = pd.date_range("2026-01-01", periods=rows, freq="h", tz="UTC")
    base = 110 + np.sin(np.arange(rows) / 5) * 3
    close = base.copy()
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) + 1.5
    low = np.minimum(open_, close) - 1.5
    for position in range(80, rows, 15):
        low[position] = 100
        open_[position] = 101
        close[position] = 104
        high[position] = 106
    low[-1] = 100.2
    open_[-1] = 103
    close[-1] = 108
    high[-1] = 109
    volume = np.full(rows, 1000.0)
    volume[-1] = 2200
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=index
    )


def test_floor_scores_are_explainable_and_swing_confirmation_is_causal() -> None:
    frame = _frame()
    candidates = detect_floor_candidates(frame, "1h")
    assert candidates
    for candidate in candidates:
        assert 0 <= candidate.score <= 100
        assert candidate.confirmed_at <= frame.index[-1].to_pydatetime() + timedelta(hours=1)
        assert set(candidate.components) == {
            "touches",
            "reaction",
            "volume",
            "momentum",
            "structure",
            "confluence",
            "recency",
            "data_quality",
        }
        assert candidate.score == pytest.approx(
            sum(float(item["points"]) for item in candidate.components.values())
        )
    swings = [item for item in candidates if item.floor_type == "SWING_LOW"]
    assert all(item.confirmed_at > item.origin_time for item in swings)


def test_detection_does_not_change_past_confirmation_when_future_is_appended() -> None:
    frame = _frame()
    baseline = detect_floor_candidates(frame.iloc[:250], "1h")
    extended = detect_floor_candidates(frame.iloc[:270], "1h")
    baseline_keys = {
        (item.floor_type, item.origin_time, item.price_low): item.confirmed_at for item in baseline
    }
    extended_keys = {
        (item.floor_type, item.origin_time, item.price_low): item.confirmed_at for item in extended
    }
    common = set(baseline_keys) & set(extended_keys)
    assert common
    assert all(baseline_keys[key] == extended_keys[key] for key in common)


def test_stage_distinguishes_break_from_reversal() -> None:
    frame = _frame()
    candidate = next(
        item for item in detect_floor_candidates(frame, "1h") if item.floor_type == "ROLLING_FLOOR"
    )
    decision = decide_stage(
        frame,
        price_low=candidate.price_low,
        price_high=candidate.price_high,
        max_distance_percent=5,
    )
    assert decision is not None
    assert decision.stage in {"TOUCHED", "PROBABLE_FLOOR", "CONFIRMED_REVERSAL"}
    broken = frame.copy()
    broken.iloc[-1, broken.columns.get_loc("close")] = candidate.price_low * 0.95
    broken.iloc[-1, broken.columns.get_loc("low")] = candidate.price_low * 0.94
    broken.iloc[-1, broken.columns.get_loc("open")] = candidate.price_low * 0.97
    broken_decision = decide_stage(
        broken,
        price_low=candidate.price_low,
        price_high=candidate.price_high,
        max_distance_percent=5,
    )
    assert broken_decision is not None and broken_decision.stage == "BROKEN"


def test_historical_evaluation_separates_stages_without_using_future_for_detection() -> None:
    result = evaluate_floor_history(_frame(360), "1h", horizon_bars=6, evaluation_bars=120, step=6)
    assert result["method"].startswith("truncated-prefix")
    assert set(result["by_stage"]) <= {
        "APPROACHING",
        "TOUCHED",
        "PROBABLE_FLOOR",
        "CONFIRMED_REVERSAL",
        "BROKEN",
    }
    assert "limitations" in result


@pytest.mark.asyncio
async def test_floor_scan_persists_levels_and_lifecycle_deduplicates(database) -> None:
    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
    frame = _frame(300)
    async with database.session() as session:
        exchange = Exchange(
            code="toobit",
            name="Toobit",
            rest_url="https://api.toobit.com",
            websocket_url="wss://stream.toobit.com/quote/ws/v1",
            is_active=True,
        )
        session.add(exchange)
        await session.flush()
        contract = Contract(
            exchange_id=exchange.id,
            symbol="TEST-SWAP-USDT",
            internal_symbol="TEST/USDT:USDT",
            base_asset="TEST",
            quote_asset="USDT",
            settle_asset="USDT",
            contract_type="PERPETUAL",
            trading_status="TRADING",
            is_active=True,
            tier="UNIVERSE",
            tick_size=Decimal("0.01"),
            step_size=Decimal("0.01"),
            min_quantity=Decimal("0.01"),
            contract_size=Decimal("0.01"),
            asset_class="CRYPTO",
            is_crypto=True,
            metadata_json={"isRwa": False, "categories": ["DeFi"]},
        )
        session.add(contract)
        await session.flush()
        for position, row in frame.iterrows():
            open_time = now - timedelta(hours=len(frame) - frame.index.get_loc(position))
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="1h",
                    open_time=open_time,
                    close_time=open_time + timedelta(hours=1),
                    open=Decimal(str(row["open"])),
                    high=Decimal(str(row["high"])),
                    low=Decimal(str(row["low"])),
                    close=Decimal(str(row["close"])),
                    volume=Decimal(str(row["volume"])),
                    quote_volume=Decimal("100000"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )
        await session.flush()
        settings_row = await get_floor_settings(session)
        assert settings_row is not None
        preset = PRESETS["SENSITIVE"]
        settings_row = await apply_floor_preset(session, preset)
        settings_row.min_score = 0
        settings_row.min_confirmations = 1
        await session.flush()
        first = await scan_contract_floors(session, contract, settings_row, now=now, timeframes=("1h",))
        assert first["levels"]["created"] > 0
        assert first["alerts"] > 0
        alert_count = await session.scalar(select(func.count()).select_from(FloorAlert))
        event_count = await session.scalar(select(func.count()).select_from(FloorAlertEvent))
        second = await scan_contract_floors(session, contract, settings_row, now=now, timeframes=("1h",))
        assert second["alerts"] > 0
        assert await session.scalar(select(func.count()).select_from(FloorAlert)) == alert_count
        assert await session.scalar(select(func.count()).select_from(FloorAlertEvent)) == event_count
        levels = (await session.scalars(select(FloorLevel))).all()
        assert levels and all(0 <= float(level.strength_score) <= 100 for level in levels)
        assert settings_as_dict(settings_row)["profile"] == "SENSITIVE"


@pytest.mark.asyncio
async def test_floor_api_settings_and_monitor_are_available(api_client, database) -> None:
    response = await api_client.get("/api/v1/floors/settings")
    assert response.status_code == 200
    assert response.json()["profile"] == "BALANCED"
    response = await api_client.get("/api/v1/floors/presets")
    assert response.status_code == 200
    assert set(response.json()["presets"]) == {"SENSITIVE", "BALANCED", "STRICT"}
    response = await api_client.put("/api/v1/floors/settings", json={"profile": "SENSITIVE", "min_score": 42})
    assert response.status_code == 200
    assert response.json()["profile"] == "CUSTOM"
    assert response.json()["min_score"] == 42
    response = await api_client.get("/api/v1/market/monitor/summary")
    assert response.status_code == 200
    assert "crypto_contracts_monitored" in response.json()
    response = await api_client.get("/api/v1/notifications/settings")
    assert response.status_code == 200
    assert set(response.json()["categories"]) == {
        "TRADE_SIGNALS",
        "FLOOR_ALERTS",
        "MARKET_ANOMALIES",
        "ATL_ALERTS",
    }
