from datetime import datetime, timedelta
from decimal import Decimal

from titan.hunter.data.events import TradeTick
from titan.hunter.data.live_candles import LiveCandleBook, _dt


def _tick(
    trade_id: str,
    ts_ms: int,
    price: str,
    qty: str = "1",
    taker_buy: bool = True,
    symbol: str = "BTC-SWAP-USDT",
    is_replay: bool = False,
    received_at: datetime | None = None,
) -> TradeTick:
    ts = _dt(ts_ms)
    return TradeTick(
        symbol=symbol,
        trade_id=trade_id,
        ts=ts,
        price=Decimal(price),
        qty=Decimal(qty),
        taker_buy=taker_buy,
        is_replay=is_replay,
        received_at=received_at or ts,
    )


def test_bucket_aggregation_and_provisional() -> None:
    book = LiveCandleBook(["1m"])
    base = 1_700_000_000_000  # aligned-ish ms
    base = base - (base % 60_000)  # start of a 1m bucket
    book.on_trade(_tick("1", base + 1_000, "100", "2", taker_buy=True))
    book.on_trade(_tick("2", base + 30_000, "105", "3", taker_buy=False))
    book.on_trade(_tick("3", base + 59_000, "99", "1", taker_buy=True))
    candle = book.provisional("BTC-SWAP-USDT", "1m")
    assert candle is not None
    assert candle.kind == "provisional"
    assert candle.open == Decimal("100")
    assert candle.high == Decimal("105")
    assert candle.low == Decimal("99")
    assert candle.close == Decimal("99")
    assert candle.volume == Decimal("6")
    assert candle.trade_count == 3
    # taker buy quote = 100*2 + 99*1 = 299 (the 105*3 sell does not count)
    assert candle.taker_buy_quote_volume == Decimal("299")


def test_rollover_finalizes_previous_bucket() -> None:
    book = LiveCandleBook(["1m"])
    base = 1_700_000_000_000
    base = base - (base % 60_000)
    book.on_trade(_tick("1", base + 1_000, "100"))
    finals = book.on_trade(_tick("2", base + 60_000 + 500, "101"))
    assert len(finals) == 1
    candle = finals[0]
    assert candle.kind == "final"
    assert candle.open_time == _dt(base)
    assert candle.close_time == _dt(base + 60_000)
    assert candle.close == Decimal("100")
    assert book.stats["rollover_finalized"] == 1
    assert book.provisional("BTC-SWAP-USDT", "1m") is not None  # new bucket started


def test_finalize_due_with_grace() -> None:
    book = LiveCandleBook(["1m"])
    base = 1_700_000_000_000
    base = base - (base % 60_000)
    book.on_trade(_tick("1", base + 1_000, "100"))
    # Within grace: not finalized yet.
    assert book.finalize_due(_dt(base + 60_500)) == []
    finals = book.finalize_due(_dt(base + 60_000 + 2_100))
    assert len(finals) == 1
    assert finals[0].kind == "final"
    assert book.provisional("BTC-SWAP-USDT", "1m") is None


def test_late_ticks_are_dropped_and_counted() -> None:
    book = LiveCandleBook(["1m"])
    base = 1_700_000_000_000
    base = base - (base % 60_000)
    book.on_trade(_tick("1", base + 1_000, "100"))
    book.on_trade(_tick("2", base + 61_000, "101"))  # rollover finalizes bucket 0
    finals = book.on_trade(_tick("3", base + 30_000, "102"))  # late tick for old bucket
    assert finals == []
    assert book.stats["late_ticks"] == 1
    # The finalized bucket was not mutated.
    assert book.provisional("BTC-SWAP-USDT", "1m") is not None


def test_monotonic_trade_id_dedupe() -> None:
    book = LiveCandleBook(["1m"])
    base = 1_700_000_000_000
    base = base - (base % 60_000)
    book.on_trade(_tick("10", base + 1_000, "100"))
    book.on_trade(_tick("10", base + 1_500, "100"))  # replay duplicate
    book.on_trade(_tick("9", base + 1_600, "100"))  # older id (replay backlog)
    candle = book.provisional("BTC-SWAP-USDT", "1m")
    assert candle is not None
    assert candle.trade_count == 1
    assert book.stats["deduped_dropped"] == 2


def test_multiple_timeframes_independent() -> None:
    book = LiveCandleBook(["1m", "5m"])
    base = 1_700_000_000_000
    base = base - (base % 300_000)  # aligned to 5m boundary as well
    book.on_trade(_tick("1", base + 1_000, "100"))
    finals = book.on_trade(_tick("2", base + 61_000, "101"))
    # Only the 1m bucket rolled over; the 5m bucket continues.
    assert len(finals) == 1
    assert finals[0].timeframe == "1m"
    five = book.provisional("BTC-SWAP-USDT", "5m")
    assert five is not None
    assert five.trade_count == 2


def test_invalid_timeframe_rejected() -> None:
    try:
        LiveCandleBook(["7m"])
    except ValueError as exc:
        assert "unsupported" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_aggregates_from_multiple_symbols() -> None:
    book = LiveCandleBook(["1m"])
    base = 1_700_000_000_000
    base = base - (base % 60_000)
    book.on_trade(_tick("1", base + 1_000, "100", symbol="BTC-SWAP-USDT"))
    book.on_trade(_tick("1", base + 1_100, "50", symbol="ETH-SWAP-USDT"))
    stats = book.snapshot_stats()
    assert stats["forming_buckets"] == 2
    assert stats["tracked_symbols"] == 2


def test_grace_boundary_exact() -> None:
    book = LiveCandleBook(["1m"])
    base = 1_700_000_000_000
    base = base - (base % 60_000)
    book.on_trade(_tick("1", base + 1_000, "100"))
    cutoff = _dt(base + 60_000) + timedelta(seconds=2)
    # close_time + grace == cutoff → finalized (<=)
    assert len(book.finalize_due(cutoff)) == 1
