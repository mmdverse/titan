from decimal import Decimal

import pytest

from titan.modules.market_data.websocket import (
    kline_subscription,
    parse_kline_message,
    realtime_subscription,
)


def test_subscription_messages_follow_documented_shape_and_chunk_symbols() -> None:
    symbols = [f"ASSET{i}-SWAP-USDT" for i in range(120)]
    messages = kline_subscription(symbols, "5m").messages(chunk_size=50)
    assert len(messages) == 3
    assert messages[0]["topic"] == "kline_5m"
    assert messages[0]["event"] == "sub"
    assert len(messages[0]["symbol"].split(",")) == 50
    assert messages[-1]["symbol"].split(",") == symbols[100:]
    assert realtime_subscription(["BTC-SWAP-USDT"]).topic == "realtimes"


def test_unsupported_websocket_interval_is_rejected() -> None:
    with pytest.raises(ValueError, match="does not document"):
        kline_subscription(["BTC-SWAP-USDT"], "3m")


def test_stream_kline_is_parsed_without_fabricating_unavailable_fields() -> None:
    payload = {
        "symbol": "BTC-SWAP-USDT",
        "topic": "kline",
        "params": {"klineType": "1m"},
        "data": [
            {
                "t": 1767225600000,
                "s": "BTC-SWAP-USDT",
                "o": "10",
                "h": "12",
                "l": "9",
                "c": "11",
                "v": "100",
            }
        ],
        "sendTime": 1767225605000,
    }
    candle = parse_kline_message(payload)[0]
    assert candle.open == Decimal("10")
    assert candle.close == Decimal("11")
    assert candle.quote_volume is None
    assert candle.trade_count is None
    assert candle.is_closed is False


def test_stream_kline_can_only_be_closed_after_interval_boundary() -> None:
    payload = {
        "symbol": "BTC-SWAP-USDT",
        "topic": "kline",
        "params": {"klineType": "1m"},
        "data": [
            {"t": 1767225600000, "s": "BTC-SWAP-USDT", "o": "10", "h": "12", "l": "9", "c": "11", "v": "100"}
        ],
        "sendTime": 1767225660000,
    }
    assert parse_kline_message(payload)[0].is_closed is True
    assert parse_kline_message({"topic": "trade", "data": []}) == []
