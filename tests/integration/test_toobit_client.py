from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
import respx

from titan.core.config import Settings
from titan.exchange.toobit.client import ToobitPublicClient


@pytest.mark.asyncio
@respx.mock
async def test_kline_parser_uses_documented_array_layout() -> None:
    route = respx.get("https://api.toobit.com/quote/v1/klines").mock(
        return_value=httpx.Response(
            200,
            json=[[1767225600000, "10", "12", "9", "11", "100", 0, "1100", 5, "60", "660"]],
        )
    )
    settings = Settings(environment="test", toobit_max_retries=0)
    async with ToobitPublicClient(settings) as client:
        rows = await client.klines(
            "BTC-SWAP-USDT",
            "1h",
            server_now=datetime(2026, 1, 1, 2, tzinfo=UTC),
        )
    assert route.called
    assert rows[0].open == Decimal("10")
    assert rows[0].quote_volume == Decimal("1100")
    assert rows[0].trade_count == 5
    assert rows[0].is_closed


@pytest.mark.asyncio
@respx.mock
async def test_429_retries_and_records_metrics() -> None:
    route = respx.get("https://api.toobit.com/api/v1/time").mock(
        side_effect=[
            httpx.Response(429, headers={"x-api-limit-reset-timestamp": "0"}),
            httpx.Response(200, json={"serverTime": 1767225600000}),
        ]
    )
    settings = Settings(environment="test", toobit_max_retries=1)
    async with ToobitPublicClient(settings) as client:
        result = await client.server_time()
    assert route.call_count == 2
    assert result.year == 2026
    assert client.metrics["retries"] == 1
