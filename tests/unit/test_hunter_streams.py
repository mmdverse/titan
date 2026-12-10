from datetime import UTC, datetime
from decimal import Decimal

from titan.hunter.data.events import BookTop, DepthSnapshot, TradeTick
from titan.hunter.data.toobit_streams import (
    depth_subscription,
    parse_book_ticker_message,
    parse_depth_message,
    parse_trade_message,
    route_stream_message,
    trade_subscription,
    whole_book_ticker_subscription,
)

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


def test_parse_trade_message_with_replay_flag() -> None:
    payload = {
        "symbol": "BTC-SWAP-USDT",
        "topic": "trade",
        "data": [
            {"v": "1291465821801168896", "t": 1700000000123, "p": "399", "q": "1", "m": True},
            {"v": "1291465842546196481", "t": 1700000000456, "p": "398.5", "q": "2.5", "m": False},
        ],
        "f": True,
        "sendTime": 1700000000999,
    }
    ticks = parse_trade_message(payload, received_at=NOW)
    assert len(ticks) == 2
    first = ticks[0]
    assert isinstance(first, TradeTick)
    assert first.symbol == "BTC-SWAP-USDT"
    assert first.trade_id == "1291465821801168896"
    assert first.price == Decimal("399")
    assert first.qty == Decimal("1")
    assert first.taker_buy is True
    assert first.is_replay is True
    assert ticks[1].taker_buy is False
    assert ticks[1].is_replay is True


def test_parse_trade_message_skips_malformed_rows() -> None:
    payload = {
        "symbol": "ETH-SWAP-USDT",
        "topic": "trade",
        "data": [
            {"v": "1", "t": 1700000000000, "p": "not-a-price", "q": "1", "m": True},  # bad price
            {"v": "2", "t": 1700000000001, "p": "10"},  # missing qty
            "junk-row",
            {"v": "3", "t": 1700000000002, "p": "10", "q": "1", "m": False},
        ],
        "f": False,
    }
    ticks = parse_trade_message(payload, received_at=NOW)
    assert len(ticks) == 1
    assert ticks[0].trade_id == "3"
    assert ticks[0].is_replay is False


def test_parse_trade_message_other_topic_ignored() -> None:
    assert parse_trade_message({"topic": "depth", "data": []}, received_at=NOW) == []


def test_parse_depth_message_partial_book() -> None:
    payload = {
        "symbol": "BTC-SWAP-USDT",
        "topic": "depth",
        "data": [
            {
                "s": "BTC-SWAP-USDT",
                "t": 1565600357643,
                "v": "112801745_18",
                "b": [["11371.49", "0.0014"], ["11371.12", "0.2"], ["bad", "x"]],
                "a": [["11375.41", "0.0053"]],
            }
        ],
        "f": True,
    }
    snapshots = parse_depth_message(payload, received_at=NOW)
    assert len(snapshots) == 1
    snap = snapshots[0]
    assert isinstance(snap, DepthSnapshot)
    assert snap.version == "112801745_18"
    assert len(snap.bids) == 2  # malformed level skipped
    assert snap.bids[0].price == Decimal("11371.49")
    assert snap.asks[0].qty == Decimal("0.0053")
    assert snap.ts == datetime.fromtimestamp(1565600357.643, tz=UTC)


def test_parse_book_ticker_single_and_whole() -> None:
    single = {
        "topic": "bookTicker",
        "data": {
            "e": "bookTicker",
            "E": 1768249193064,
            "s": "BTC-SWAP-USDT",
            "b": "91791.9",
            "bq": "41710",
            "a": "92704.1",
            "aq": "57121",
            "t": 1768249193006,
        },
    }
    tops = parse_book_ticker_message(single, received_at=NOW)
    assert len(tops) == 1
    top = tops[0]
    assert isinstance(top, BookTop)
    assert top.bid == Decimal("91791.9")
    assert top.ask_qty == Decimal("57121")

    whole = {
        "topic": "wholeBookTicker",
        "data": {"e": "wholeBookTicker", "E": 1768249218139, "s": "ETH-SWAP-USDT", "b": "4325",
                 "bq": "405", "a": "4330", "aq": "310", "t": 1768249218057},
    }
    tops = parse_book_ticker_message(whole, received_at=NOW)
    assert len(tops) == 1
    assert tops[0].symbol == "ETH-SWAP-USDT"


def test_route_stream_message_dispatch() -> None:
    events = route_stream_message(
        {"symbol": "BTC-SWAP-USDT", "topic": "trade",
         "data": [{"v": "5", "t": 1700000000000, "p": "1", "q": "1", "m": True}], "f": False},
        received_at=NOW,
    )
    assert len(events) == 1
    assert isinstance(events[0], TradeTick)
    assert route_stream_message({"topic": "unknown"}, received_at=NOW) == []


def test_subscription_message_shapes() -> None:
    trade = trade_subscription(["BTC-SWAP-USDT", "ETH-SWAP-USDT"])
    messages = trade.messages(chunk_size=1)
    assert len(messages) == 2
    assert messages[0]["topic"] == "trade"
    assert messages[0]["event"] == "sub"
    assert messages[0]["symbol"] == "BTC-SWAP-USDT"

    whole = whole_book_ticker_subscription()
    messages = whole.messages()
    assert messages == [{"topic": "wholeBookTicker", "event": "sub", "params": {"binary": False}}]
    assert "symbol" not in messages[0]

    depth = depth_subscription(["SOL-SWAP-USDT"])
    assert depth.messages()[0]["topic"] == "depth"
