from decimal import Decimal

from titan.hunter.data.events import TradeTick
from titan.hunter.data.tick_stats import BUCKET_MS, TickStatsAggregator, _dt


def _tick(trade_id: str, ts_ms: int, price: str, qty: str = "1", taker_buy: bool = True,
          symbol: str = "BTC-SWAP-USDT") -> TradeTick:
    ts = _dt(ts_ms)
    return TradeTick(
        symbol=symbol,
        trade_id=trade_id,
        ts=ts,
        price=Decimal(price),
        qty=Decimal(qty),
        taker_buy=taker_buy,
        is_replay=False,
        received_at=ts,
    )


def test_flow_bucket_aggregates_buy_sell_pressure() -> None:
    agg = TickStatsAggregator()
    base = 1_700_000_000_000 - (1_700_000_000_000 % BUCKET_MS)
    assert agg.on_trade(_tick("1", base + 1_000, "100", "2", taker_buy=True)) == []
    assert agg.on_trade(_tick("2", base + 2_000, "104", "3", taker_buy=False)) == []
    assert agg.on_trade(_tick("3", base + 3_000, "98", "1", taker_buy=True)) == []
    row = agg.on_trade(_tick("4", base + BUCKET_MS + 500, "101"))[0]  # rollover
    assert row["symbol"] == "BTC-SWAP-USDT"
    assert row["trade_count"] == 3
    assert row["buy_trades"] == 2
    assert row["sell_trades"] == 1
    assert row["base_volume"] == Decimal("6")
    assert row["quote_volume"] == Decimal("200") + Decimal("312") + Decimal("98")
    assert row["taker_buy_quote_volume"] == Decimal("200") + Decimal("98")
    assert row["open"] == Decimal("100")
    assert row["high"] == Decimal("104")
    assert row["low"] == Decimal("98")
    assert row["close"] == Decimal("98")
    assert row["vwap"] == row["quote_volume"] / Decimal("6")
    assert row["bucket_time"] == _dt(base)


def test_flow_finalize_due_and_late_ticks() -> None:
    agg = TickStatsAggregator()
    base = 1_700_000_000_000 - (1_700_000_000_000 % BUCKET_MS)
    agg.on_trade(_tick("1", base + 1_000, "100"))
    assert agg.finalize_due(_dt(base + BUCKET_MS + 500)) == []  # inside grace
    rows = agg.finalize_due(_dt(base + BUCKET_MS + 2_500))
    assert len(rows) == 1
    assert agg.snapshot_stats()["forming_buckets"] == 0
    # late tick for the finalized bucket
    assert agg.on_trade(_tick("2", base + 2_000, "100")) == []
    assert agg.stats["late_ticks"] == 1


def test_flow_independent_symbols() -> None:
    agg = TickStatsAggregator()
    base = 1_700_000_000_000 - (1_700_000_000_000 % BUCKET_MS)
    agg.on_trade(_tick("1", base + 1_000, "100", symbol="BTC-SWAP-USDT"))
    agg.on_trade(_tick("1", base + 1_100, "50", symbol="ETH-SWAP-USDT"))
    assert agg.snapshot_stats()["forming_buckets"] == 2


def test_flow_empty_minute_produces_no_row() -> None:
    """Minutes without trades must never fabricate rows (no zero-filled buckets)."""
    agg = TickStatsAggregator()
    base = 1_700_000_000_000 - (1_700_000_000_000 % BUCKET_MS)
    agg.on_trade(_tick("1", base + 1_000, "100"))
    # jump three minutes ahead via rollover on a new tick
    rows = agg.on_trade(_tick("2", base + 3 * BUCKET_MS, "100"))
    assert len(rows) == 1  # only the traded minute exists
    assert rows[0]["bucket_time"] == _dt(base)
