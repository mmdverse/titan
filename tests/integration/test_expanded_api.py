import pytest


@pytest.mark.asyncio


@pytest.mark.asyncio
async def test_floor_scan_endpoint_is_retired(api_client) -> None:
    response = await api_client.post("/api/v1/floors/scan", json={"batch_size": 514, "timeframes": ["1h"]})
    assert response.status_code == 404
