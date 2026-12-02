import pytest


@pytest.mark.asyncio
async def test_short_term_and_market_overview_endpoints(api_client) -> None:
    response = await api_client.get("/api/v1/short-term/settings")
    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is True
    assert "1m" in body["timeframes"] and "4h" in body["timeframes"]

    response = await api_client.put(
        "/api/v1/short-term/settings",
        json={"min_score": 72, "timeframes": ["5m", "15m", "1h"], "cooldown_minutes": 45},
    )
    assert response.status_code == 200
    assert response.json()["min_score"] == 72
    assert response.json()["timeframes"] == ["5m", "15m", "1h"]

    response = await api_client.get("/api/v1/short-term/signals")
    assert response.status_code == 200
    assert response.json()["total"] == 0

    response = await api_client.get("/api/v1/short-term/summary")
    assert response.status_code == 200
    assert response.json()["independent_engine"] is True

    response = await api_client.get("/api/v1/market/overview")
    assert response.status_code == 200
    assert response.json()["status"] == "NO_DATA"

    response = await api_client.get("/api/v1/market/conditions")
    assert response.status_code == 200
    assert response.json()["items"] == []

    response = await api_client.get("/api/v1/market/overview/history")
    assert response.status_code == 200
    assert response.json()["items"] == []


@pytest.mark.asyncio
async def test_floor_scan_accepts_full_market_batch(api_client) -> None:
    response = await api_client.post("/api/v1/floors/scan", json={"batch_size": 514, "timeframes": ["1h"]})
    assert response.status_code == 200
    assert response.json()["batch_contracts"] == 0
