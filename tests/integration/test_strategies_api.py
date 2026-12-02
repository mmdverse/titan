import pytest


@pytest.mark.asyncio
async def test_strategy_catalog_and_dashboard_are_available(api_client) -> None:
    strategies = await api_client.get("/api/v1/strategies")
    assert strategies.status_code == 200
    body = strategies.json()
    assert {item["name"] for item in body["catalog"]} >= {
        "trend_pullback",
        "donchian_breakout",
        "rsi_mean_reversion",
        "camac_public_adapter",
    }

    dashboard = await api_client.get("/api/v1/dashboard")
    assert dashboard.status_code == 200
    assert dashboard.json()["core_assets"] == 0


@pytest.mark.asyncio
async def test_empty_signal_and_paper_collections_are_real_empty_states(api_client) -> None:
    signals = await api_client.get("/api/v1/signals")
    assert signals.status_code == 200
    assert signals.json() == {"count": 0, "signals": []}

    trades = await api_client.get("/api/v1/paper/trades")
    assert trades.status_code == 200
    assert trades.json() == {"count": 0, "trades": []}

    account = await api_client.get("/api/v1/paper/account")
    assert account.status_code == 404
