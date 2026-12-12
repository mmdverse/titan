"""Unit tests for the production Sniper evaluation path (validation-gated)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from titan.modules.sniper import live as sniper_live
from titan.modules.sniper.setups import SetupSignal
from titan.modules.sniper.validation import FAMILY_STATUS, family_verdict, validated_families


def _trend_frame(rows: int = 300, direction: str = "UP", freq: str = "h") -> pd.DataFrame:
    rng = np.random.default_rng(7)
    position = np.arange(rows)
    drift = 0.3 if direction == "UP" else -0.3
    base = 100 + position * drift
    close = base + np.sin(position / 4) * 2.0 + rng.normal(0, 0.3, rows)
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) + rng.uniform(0.3, 0.9, rows)
    low = np.minimum(open_, close) - rng.uniform(0.3, 0.9, rows)
    index = pd.date_range("2026-01-01", periods=rows, freq=freq, tz="UTC")
    data = {
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": np.full(rows, 1000.0),
    }
    return pd.DataFrame(data, index=index)


def _flat_frame(rows: int = 240, freq: str = "h") -> pd.DataFrame:
    index = pd.date_range("2026-01-01", periods=rows, freq=freq, tz="UTC")
    frame = pd.DataFrame(
        {
            "open": [100.0] * rows,
            "high": [100.1] * rows,
            "low": [99.9] * rows,
            "close": [100.0] * rows,
            "volume": [1000.0] * rows,
        },
        index=index,
    )
    return frame


class _FakeDetector:
    def __init__(self, setup: str = "FAKE_SETUP", direction: str = "LONG"):
        self.setup = setup
        self.direction = direction

    def __call__(self, frame, states, index, *, direction, **kwargs):
        if direction != self.direction:
            return None
        entry = float(frame["close"].iloc[index]) * 1.001
        return SetupSignal(
            setup=self.setup,
            direction=direction,
            index=index,
            entry_stop=Decimal(str(entry)),
            stop_loss=Decimal(str(entry * 0.98)),
            target=Decimal(str(entry * 1.10)),
            net_rr=Decimal("4.25"),
            reasons=("fake_detector",),
        )


def _now_for(frame: pd.DataFrame, timeframe: str) -> datetime:
    interval = {"1h": timedelta(hours=1), "4h": timedelta(hours=4), "1d": timedelta(days=1)}[timeframe]
    last_open = frame.index[-1]
    last_open = last_open.to_pydatetime() if hasattr(last_open, "to_pydatetime") else last_open
    return last_open + interval + timedelta(minutes=1)


def test_validation_registry_defaults_everything_to_rejected_except_1d_long() -> None:
    validated = validated_families()
    assert validated == [("BREAKOUT_RETEST", "LONG", "1d")]
    assert family_verdict("BREAKOUT_RETEST", "LONG", "1d") == "VALIDATED"
    assert family_verdict("BREAKOUT_RETEST", "LONG", "4h") == "REJECTED"
    assert family_verdict("BREAKOUT_RETEST", "LONG", "1h") == "REJECTED"
    assert family_verdict("BREAKOUT_RETEST", "SHORT", "1d") == "REJECTED"
    assert family_verdict("FAILED_BREAKOUT", "LONG", "1d") == "REJECTED"
    assert family_verdict("NO_SUCH_FAMILY", "LONG", "1d") == "REJECTED"
    assert family_verdict("BREAKOUT_RETEST", "LONG", "1w") == "REJECTED"


def test_htf_gate_blocks_when_context_unavailable() -> None:
    frames = {"1h": _trend_frame(direction="UP")}  # no 4h context
    now = _now_for(frames["1h"], "1h")
    candidates, suppressed = sniper_live.evaluate_sniper_candidates(frames, timeframes=("1h",), now=now)
    assert candidates == []
    assert any(item["reason"] == "HTF_FRAME_UNAVAILABLE" for item in suppressed)


def test_htf_gate_blocks_counter_trend_and_untradeable_range() -> None:
    uptrend = _trend_frame(direction="UP")
    frames = {"1h": uptrend, "4h": _flat_frame(freq="4h")}
    now = _now_for(uptrend, "1h")
    candidates, suppressed = sniper_live.evaluate_sniper_candidates(
        frames, timeframes=("1h",), now=now
    )
    assert candidates == []
    assert any(item["reason"] == "HTF_RANGE_NO_TRADE" for item in suppressed)


def test_unvalidated_detector_is_suppressed_never_finalized(monkeypatch) -> None:
    uptrend_h1 = _trend_frame(direction="UP")
    uptrend_h4 = _trend_frame(direction="UP", freq="4h")
    monkeypatch.setattr(sniper_live, "_DETECTORS", (("FAKE_SETUP", _FakeDetector()),))
    frames = {"1h": uptrend_h1, "4h": uptrend_h4}
    now = _now_for(uptrend_h1, "1h")
    candidates, suppressed = sniper_live.evaluate_sniper_candidates(
        frames, timeframes=("1h",), now=now
    )
    assert candidates == []
    assert any(
        item["reason"] == "NOT_VALIDATED" and item["setup"] == "FAKE_SETUP" for item in suppressed
    )


def test_validated_family_emits_fully_formed_candidate(monkeypatch) -> None:
    uptrend_h1 = _trend_frame(direction="UP")
    uptrend_h4 = _trend_frame(direction="UP", freq="4h")
    monkeypatch.setattr(sniper_live, "_DETECTORS", (("FAKE_SETUP", _FakeDetector()),))
    monkeypatch.setitem(FAMILY_STATUS, ("FAKE_SETUP", "LONG", "1h"), "VALIDATED")
    frames = {"1h": uptrend_h1, "4h": uptrend_h4}
    now = _now_for(uptrend_h1, "1h")
    candidates, suppressed = sniper_live.evaluate_sniper_candidates(
        frames, timeframes=("1h",), now=now
    )
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.setup == "FAKE_SETUP"
    assert candidate.direction == "LONG"
    assert candidate.entry_low == candidate.entry_high
    assert candidate.tp1 == candidate.tp2 == candidate.tp3
    assert candidate.risk_reward == pytest.approx(4.25)

    assert candidate.expires_at == candidate.signal_time + timedelta(hours=24)
    assert any(reason.startswith("HTF_4h_UP_ALIGNED") for reason in candidate.reasons)
    assert candidate.context["validation_verdict"] == "VALIDATED"


@pytest.mark.asyncio
async def test_scan_persists_only_validated_candidates(database, monkeypatch) -> None:
    from datetime import timedelta as _td

    from sqlalchemy import select

    from tests.unit.test_expanded_engines import _contract, _store_frame
    from titan.db.models import MarketCandle, ShortTermSignal
    from titan.modules.sniper.scanner import get_sniper_settings as get_short_term_settings
    from titan.modules.sniper.scanner import scan_contract_sniper as scan_contract_short_term

    now = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)

    async def _store_4h(session, contract, frame, now):
        interval = _td(hours=4)
        # 4h candles must start on 4h boundaries or the validator rejects them all.
        aligned = now.replace(hour=(now.hour // 4) * 4, minute=0, second=0, microsecond=0)
        for position, (_, row) in enumerate(frame.iterrows()):
            open_time = aligned - (len(frame) - position) * interval
            session.add(
                MarketCandle(
                    contract_id=contract.id,
                    timeframe="4h",
                    open_time=open_time,
                    close_time=open_time + interval,
                    open=Decimal(str(row["open"])),
                    high=Decimal(str(row["high"])),
                    low=Decimal(str(row["low"])),
                    close=Decimal(str(row["close"])),
                    volume=Decimal(str(row["volume"])),
                    quote_volume=Decimal("100000"),
                    is_closed=True,
                    quality_flags=[],
                    source="test",
                )
            )


    frame_1h = _trend_frame(rows=260, direction="UP", freq="1h")
    frame_4h = _trend_frame(rows=240, direction="UP", freq="4h")

    async with database.session() as session:
        contract = await _contract(session, symbol="SNIPER-TEST-SWAP-USDT")
        _store_frame(session, contract, frame_1h, "1h", now)
        await _store_4h(session, contract, frame_4h, now)
        settings_row = await get_short_term_settings(session)
        assert settings_row is not None
        settings_row.timeframes = ["1h"]

        # Default: validation registry rejects everything -> nothing persisted
        result = await scan_contract_short_term(
            session, contract, settings_row, now=now, timeframes=("1h",)
        )
        assert result["signals_created"] == 0

        # Approve one fake family and re-scan; exactly one signal persisted, then deduplicated
        monkeypatch.setattr(sniper_live, "_DETECTORS", (("FAKE_SETUP", _FakeDetector()),))
        monkeypatch.setitem(FAMILY_STATUS, ("FAKE_SETUP", "LONG", "1h"), "VALIDATED")
        result = await scan_contract_short_term(
            session, contract, settings_row, now=now, timeframes=("1h",)
        )
        assert result["signals_created"] == 1
        again = await scan_contract_short_term(
            session, contract, settings_row, now=now, timeframes=("1h",)
        )
        assert again["signals_created"] == 0
        rows = (await session.scalars(select(ShortTermSignal))).all()
        assert len(rows) == 1
        assert rows[0].dedupe_key.startswith("sniper:")
        assert rows[0].setup == "FAKE_SETUP"


def _daily_trend_frame(rows: int = 300, direction: str = "UP") -> pd.DataFrame:
    """Daily frame with weekly-scale oscillation so the weekly Always-In gate resolves."""
    rng = np.random.default_rng(7)
    position = np.arange(rows)
    drift = 0.5 if direction == "UP" else -0.5
    close = 100 + position * drift + np.sin(position / 5) * 10 + rng.normal(0, 0.2, rows)
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) + rng.uniform(0.3, 0.9, rows)
    low = np.minimum(open_, close) - rng.uniform(0.3, 0.9, rows)
    index = pd.date_range("2025-01-01", periods=rows, freq="D", tz="UTC")
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": np.full(rows, 1000.0)},
        index=index,
    )


def test_resample_weekly_drops_incomplete_week() -> None:
    from titan.modules.sniper.live import _resample_weekly

    frame = _daily_trend_frame(rows=120, direction="UP")
    weekly = _resample_weekly(frame)
    assert weekly.index[-1] + pd.Timedelta(days=7) <= frame.index[-1] + pd.Timedelta(days=1)
    assert (weekly["high"] >= weekly["low"]).all()
    assert len(weekly) >= 10


def test_one_day_breakout_retest_long_is_validated_and_emits(monkeypatch) -> None:
    monkeypatch.setattr(
        sniper_live,
        "_DETECTORS",
        (("BREAKOUT_RETEST", _FakeDetector(setup="BREAKOUT_RETEST", direction="LONG")),),
    )
    frames = {"1d": _daily_trend_frame(direction="UP")}
    now = _now_for(frames["1d"], "1d")
    candidates, suppressed = sniper_live.evaluate_sniper_candidates(
        frames, timeframes=("1d",), now=now
    )
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.timeframe == "1d"
    assert candidate.setup == "BREAKOUT_RETEST"
    assert candidate.direction == "LONG"
    assert candidate.context["validation_verdict"] == "VALIDATED"
    assert any(reason.startswith("HTF_1w_UP_ALIGNED") for reason in candidate.reasons)
    assert candidate.expires_at == candidate.signal_time + timedelta(days=15)


def test_one_day_breakout_retest_short_stays_silent(monkeypatch) -> None:
    monkeypatch.setattr(
        sniper_live,
        "_DETECTORS",
        (("BREAKOUT_RETEST", _FakeDetector(setup="BREAKOUT_RETEST", direction="SHORT")),),
    )
    frames = {"1d": _daily_trend_frame(direction="DOWN")}
    now = _now_for(frames["1d"], "1d")
    candidates, suppressed = sniper_live.evaluate_sniper_candidates(
        frames, timeframes=("1d",), now=now
    )
    assert candidates == []
    assert any(
        item["reason"] == "NOT_VALIDATED" and item["setup"] == "BREAKOUT_RETEST"
        for item in suppressed
    )


def test_one_day_flat_weekly_blocks_all_signals(monkeypatch) -> None:
    monkeypatch.setattr(
        sniper_live,
        "_DETECTORS",
        (("BREAKOUT_RETEST", _FakeDetector(setup="BREAKOUT_RETEST", direction="LONG")),),
    )
    frames = {"1d": _flat_frame(rows=240, freq="D")}
    now = _now_for(frames["1d"], "1d")
    candidates, suppressed = sniper_live.evaluate_sniper_candidates(
        frames, timeframes=("1d",), now=now
    )
    assert candidates == []
    assert any(item["reason"] == "HTF_RANGE_NO_TRADE" for item in suppressed)
