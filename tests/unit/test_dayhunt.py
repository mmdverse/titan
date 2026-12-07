"""Unit tests for the Day Hunt engine (موتور شکار روز) — validation-gated delivery."""

from __future__ import annotations

import numpy as np
import pandas as pd

from titan.modules.dayhunt import detector as dh
from titan.modules.dayhunt.service import day_hunt_settings_dict, resample_weekly
from titan.modules.sniper.validation import family_verdict, validated_families


def _coiled_ignition_frame(rows: int = 160, direction: str = "UP") -> pd.DataFrame:
    """Long compression coil followed by one large bullish ignition bar."""
    rng = np.random.default_rng(11)
    position = np.arange(rows)
    coil_start = rows - 40
    # volatile early, very quiet near the end -> ATR10 << ATR60 (coiled spring)
    sigma = np.where(position < coil_start, 0.6, 0.08)
    drift = 0.02 * (1 if direction == "UP" else -1)
    close = 100.0 + position * drift + np.cumsum(rng.normal(0, sigma))
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    amplitude = np.where(position < coil_start, 1.2, 0.18)
    high = np.maximum(open_, close) + rng.uniform(0.3, 1.0, rows) * amplitude
    low = np.minimum(open_, close) - rng.uniform(0.3, 1.0, rows) * amplitude
    volume = np.full(rows, 500.0)
    # ignition bar (last bar)
    ign = rows - 1
    move = 8.0 * (1 if direction == "UP" else -1)
    open_[ign] = close[ign - 1]
    close[ign] = open_[ign] + move
    high[ign] = close[ign] + 0.4
    low[ign] = open_[ign] - 0.4
    volume[ign] = 500.0 * 4.0
    index = pd.date_range("2026-06-01", periods=rows, freq="D", tz="UTC")
    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
            "quote_volume": volume * close,
        },
        index=index,
    )


class TestDetector:
    def test_ignition_fires_after_coil(self) -> None:
        frame = _coiled_ignition_frame()
        from titan.modules.sniper.structure import evaluate_structure

        states = evaluate_structure(frame, k=2)
        sig = dh.detect_dayhunt_ignition(frame, states, len(frame) - 1, direction="LONG")
        assert sig is not None
        assert sig.setup == "DAYHUNT_IGNITION"
        assert sig.direction == "LONG"
        assert sig.entry_stop > 0
        assert sig.net_rr >= dh.MIN_NET_RR

    def test_no_ignition_without_volume(self) -> None:
        frame = _coiled_ignition_frame()
        frame.loc[frame.index[-1], "volume"] = 100.0  # below SMA threshold
        from titan.modules.sniper.structure import evaluate_structure

        states = evaluate_structure(frame, k=2)
        sig = dh.detect_dayhunt_ignition(frame, states, len(frame) - 1, direction="LONG")
        assert sig is None

    def test_no_ignition_when_not_compressed(self) -> None:
        frame = _coiled_ignition_frame()
        # blow up recent volatility so compression ratio exceeds the coil threshold
        for i in range(len(frame) - 12, len(frame) - 1):
            frame.loc[frame.index[i], "high"] = float(frame["close"].iloc[i]) + 12.0
            frame.loc[frame.index[i], "low"] = float(frame["close"].iloc[i]) - 12.0
        from titan.modules.sniper.structure import evaluate_structure

        states = evaluate_structure(frame, k=2)
        sig = dh.detect_dayhunt_ignition(frame, states, len(frame) - 1, direction="LONG")
        assert sig is None


class TestValidation:
    def test_dayhunt_not_validated_anywhere(self) -> None:
        assert family_verdict("DAYHUNT_IGNITION", "LONG", "1d") == "REJECTED"
        assert family_verdict("DAYHUNT_IGNITION", "SHORT", "1d") == "REJECTED"
        assert family_verdict("DAYHUNT_IGNITION", "LONG", "4h") == "REJECTED"

    def test_validated_families_unchanged(self) -> None:
        assert validated_families() == [("BREAKOUT_RETEST", "LONG", "1d")]


class TestSettings:
    def test_settings_dict_shape(self) -> None:
        class FakeRow:
            enabled = False
            min_quote_volume_24h = 1_000_000
            cooldown_minutes = 1440
            max_signals_per_scan = 5

        data = day_hunt_settings_dict(FakeRow())
        assert data["enabled"] is False
        assert data["min_quote_volume_24h"] == 1_000_000.0
        assert data["max_signals_per_scan"] == 5


class TestWeeklyResample:
    def test_partial_week_dropped(self) -> None:
        frame = _coiled_ignition_frame(rows=30)
        weekly = resample_weekly(frame)
        # Last daily bar is a Sunday? 2026-06-30 is a Tuesday; partial week must drop.
        assert len(weekly) >= 1
        assert weekly.index[-1] + pd.Timedelta(days=7) <= frame.index[-1] + pd.Timedelta(days=1)
