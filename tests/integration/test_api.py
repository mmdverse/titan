import pytest


@pytest.mark.asyncio
async def test_health_is_public_and_reports_signal_only(api_client) -> None:
    response = await api_client.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["mode"] == "signal-only"


@pytest.mark.asyncio
async def test_market_universe_requires_authentication(api_client) -> None:
    response = await api_client.get("/api/v1/market/universe", headers={"X-API-Key": "wrong"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_empty_universe_is_real_empty_state_not_mock_data(api_client) -> None:
    response = await api_client.get("/api/v1/market/universe")
    assert response.status_code == 200
    assert response.json() == {"page": 1, "page_size": 100, "total": 0, "items": []}


@pytest.mark.asyncio
async def test_system_status_has_zero_counts_before_scan(api_client) -> None:
    response = await api_client.get("/api/v1/system/status")
    assert response.status_code == 200
    body = response.json()
    assert body["market"]["total_contracts"] == 0
    assert body["signals"]["active"] == 0
