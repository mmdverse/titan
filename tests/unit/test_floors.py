import numpy as np
import pandas as pd
import pytest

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


@pytest.mark.asyncio
async def test_floor_api_retired_but_shared_monitor_and_atl_remain(api_client, database) -> None:
    assert (await api_client.get("/api/v1/floors/settings")).status_code == 404
    assert (await api_client.get("/api/v1/floors/presets")).status_code == 404
    response = await api_client.get("/api/v1/market/monitor/summary")
    assert response.status_code == 200
    assert "crypto_contracts_monitored" in response.json()
    response = await api_client.get("/api/v1/notifications/settings")
    assert response.status_code == 200
    assert set(response.json()["categories"]) == {
        "TRADE_SIGNALS",
        "MARKET_ANOMALIES",
        "ATL_ALERTS",
        "DAILY_REPORT",
    }
    assert (
        await api_client.put("/api/v1/notifications/settings/FLOOR_ALERTS", json={"enabled": True})
    ).status_code == 404
