from datetime import UTC, datetime, timedelta
from decimal import Decimal

from titan.hunter.quality.metrics import EntryQualityRecorder

DECIDED = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


def test_long_milestones_and_excursions() -> None:
    rec = EntryQualityRecorder(window_seconds=300, milestone_seconds=(5, 15, 30, 60, 180, 300))
    rec.register(
        "sig-1",
        "BTC-SWAP-USDT",
        "LONG",
        DECIDED,
        Decimal("100"),
        price_at_detection=Decimal("99.5"),
        price_at_finalization=Decimal("100"),
    )
    # +3s: adverse dip (below entry)
    rec.on_price("BTC-SWAP-USDT", DECIDED + timedelta(seconds=3), Decimal("99"))
    # +6s: first price past the 5s milestone
    rec.on_price("BTC-SWAP-USDT", DECIDED + timedelta(seconds=6), Decimal("101"))
    # +20s: covers the 15s milestone
    rec.on_price("BTC-SWAP-USDT", DECIDED + timedelta(seconds=20), Decimal("104"))
    # +61s: covers 30s and 60s milestones
    rec.on_price("BTC-SWAP-USDT", DECIDED + timedelta(seconds=61), Decimal("102"))
    assert rec.due(DECIDED + timedelta(seconds=301)) == ["sig-1"]
    record = rec.finalize("sig-1")
    assert record is not None
    assert record.milestones["5s"] == Decimal("101")
    assert record.milestones["15s"] == Decimal("104")
    assert record.milestones["30s"] == Decimal("102")
    assert record.milestones["60s"] == Decimal("102")
    # 180s and 300s never saw a sample after their timestamps → None (no fabrication)
    assert record.milestones["180s"] is None
    assert record.milestones["300s"] is None
    assert record.mfe_pct == 4.0  # 104 vs 100
    assert record.mae_pct == 1.0  # 99 vs 100
    assert record.initial_adverse_pct == 1.0  # dip before first favorable sample
    assert record.first_adverse_ms == 3_000
    assert record.first_favorable_ms == 6_000
    assert record.sample_count == 4
    assert record.observed_ms == 61_000


def test_short_direction_is_mirrored() -> None:
    rec = EntryQualityRecorder(window_seconds=60, milestone_seconds=(5,))
    rec.register("sig-2", "ETH-SWAP-USDT", "SHORT", DECIDED, Decimal("200"))
    rec.on_price("ETH-SWAP-USDT", DECIDED + timedelta(seconds=2), Decimal("202"))  # adverse
    rec.on_price("ETH-SWAP-USDT", DECIDED + timedelta(seconds=6), Decimal("196"))  # favorable
    record = rec.finalize("sig-2")
    assert record is not None
    assert record.mae_pct == 1.0  # 202 up is adverse for SHORT
    assert record.mfe_pct == 2.0  # 196 down is favorable for SHORT
    assert record.first_adverse_ms == 2_000
    assert record.first_favorable_ms == 6_000
    assert record.initial_adverse_pct == 1.0


def test_never_favorable_initial_adverse_equals_mae() -> None:
    rec = EntryQualityRecorder(window_seconds=60, milestone_seconds=())
    rec.register("sig-3", "BTC-SWAP-USDT", "LONG", DECIDED, Decimal("100"))
    rec.on_price("BTC-SWAP-USDT", DECIDED + timedelta(seconds=1), Decimal("98"))
    rec.on_price("BTC-SWAP-USDT", DECIDED + timedelta(seconds=2), Decimal("97"))
    record = rec.finalize("sig-3")
    assert record is not None
    assert record.first_favorable_ms is None
    assert record.mae_pct == 3.0
    assert record.initial_adverse_pct == 3.0
    assert record.mfe_pct == 0.0


def test_pre_decision_samples_ignored() -> None:
    rec = EntryQualityRecorder(window_seconds=60, milestone_seconds=(5,))
    rec.register("sig-4", "BTC-SWAP-USDT", "LONG", DECIDED, Decimal("100"))
    rec.on_price("BTC-SWAP-USDT", DECIDED - timedelta(seconds=10), Decimal("50"))
    assert rec.due(DECIDED + timedelta(seconds=61)) == ["sig-4"]
    record = rec.finalize("sig-4")
    assert record is not None
    assert record.sample_count == 0
    assert record.mfe_pct == 0.0
    assert record.mae_pct == 0.0


def test_duplicate_register_rejected_and_symbol_routing() -> None:
    rec = EntryQualityRecorder(window_seconds=60, milestone_seconds=())
    rec.register("sig-5", "BTC-SWAP-USDT", "LONG", DECIDED, Decimal("100"))
    rec.register("sig-6", "ETH-SWAP-USDT", "LONG", DECIDED, Decimal("10"))
    try:
        rec.register("sig-5", "BTC-SWAP-USDT", "LONG", DECIDED, Decimal("100"))
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")
    rec.on_price("ETH-SWAP-USDT", DECIDED + timedelta(seconds=1), Decimal("11"))
    record = rec.finalize("sig-6")
    assert record is not None
    assert record.sample_count == 1  # only the ETH tracker got the ETH price
    other = rec.finalize("sig-5")
    assert other is not None
    assert other.sample_count == 0
    assert rec.active_count == 0


def test_finalize_unknown_returns_none() -> None:
    rec = EntryQualityRecorder()
    assert rec.finalize("missing") is None


def test_as_dict_is_json_friendly() -> None:
    rec = EntryQualityRecorder(window_seconds=5, milestone_seconds=(5,))
    rec.register("sig-7", "BTC-SWAP-USDT", "LONG", DECIDED, Decimal("100"))
    rec.on_price("BTC-SWAP-USDT", DECIDED + timedelta(seconds=6), Decimal("103"))
    record = rec.finalize("sig-7")
    assert record is not None
    data = record.as_dict()
    assert data["milestones"]["5s"] == "103"
    assert data["reference_entry"] == "100"
    assert data["direction"] == "LONG"
