import pytest


@pytest.mark.asyncio
async def test_short_term_endpoints(api_client) -> None:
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



@pytest.mark.asyncio
async def test_floor_scan_endpoint_is_retired(api_client) -> None:
    response = await api_client.post("/api/v1/floors/scan", json={"batch_size": 514, "timeframes": ["1h"]})
    assert response.status_code == 404
