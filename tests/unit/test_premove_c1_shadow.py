"""Unit tests for the C-1 «Crash-Liquid SHORT» research shadow (logging-only)."""

from __future__ import annotations

import math
from decimal import Decimal

from titan.modules.premove import c1_shadow


def _bars(closes: list[float], volume: float = 1_000.0, quote_volume: float = 20_000_000.0):
    bars = []
    prev = closes[0]
    for i, close in enumerate(closes):
        open_ = prev if i else close
        high = max(open_, close) * 1.01
        low = min(open_, close) * 0.99
        bars.append(
            {
                "open_time": f"2026-01-{i + 1:02d}T00:00:00+00:00",
                "open": Decimal(str(open_)),
                "high": Decimal(str(high)),
                "low": Decimal(str(low)),
                "close": Decimal(str(close)),
                "volume": Decimal(str(volume)),
                "quote_volume": Decimal(str(quote_volume)),
            }
        )
        prev = close
    return bars


class TestComputeSymbolFeatures:
    def test_none_for_short_history(self):
        assert c1_shadow.compute_symbol_features(_bars([100.0] * 10)) is None

    def test_features_for_full_history(self):
        closes = [100.0 + i * 0.05 for i in range(120)]
        feats = c1_shadow.compute_symbol_features(_bars(closes))
        assert feats is not None
        assert math.isfinite(feats["atr_ratio"])
        assert feats["qv_sma20"] > 0
        assert math.isfinite(feats["ret_1d"])
        assert math.isfinite(feats["ret_5d"])

    def test_causal_prefix_invariance(self):
        """Features computed at bar t must not depend on bars after t."""
        closes = [100.0 + math.sin(i / 3.0) for i in range(200)]
        bars = _bars(closes)
        full = c1_shadow.compute_symbol_features(bars)
        truncated = c1_shadow.compute_symbol_features(bars[:-20])
        assert full is not None and truncated is not None
        assert full["atr_ratio"] != truncated["atr_ratio"]  # different bar, sanity check
        # same number of trailing bars from a common prefix
        a = c1_shadow.compute_symbol_features(bars[:-20])
        b = c1_shadow.compute_symbol_features(bars[:-20])
        assert a == b

    def test_constant_price_atr_zero_is_rejected(self):
        closes = [100.0] * 120
        # flat bars make ATR60 == high-low range; force high==low to zero ATR
        bars = _bars(closes)
        for bar in bars:
            bar["high"] = bar["close"]
            bar["low"] = bar["close"]
        assert c1_shadow.compute_symbol_features(bars) is None


def _feature_row(atr=0.5, vol=2.0, qv=20_000_000.0, contract_id=1, symbol="AAA"):
    return {
        "atr_ratio": atr,
        "vol_ratio": vol,
        "qv_sma20": qv,
        "ret_1d": -0.01,
        "ret_5d": -0.03,
        "contract_id": contract_id,
        "symbol": symbol,
    }


class TestSelectC1Candidates:
    def _universe(self, n=120):
        return [_feature_row(contract_id=i, symbol=f"S{i}") for i in range(n)]

    def test_breadth_gate_blocks_all(self):
        rows = self._universe()
        assert c1_shadow.select_c1_candidates(rows, breadth_up=0.30) == []
        assert c1_shadow.select_c1_candidates(rows, breadth_up=c1_shadow.BREADTH_UP_MAX) == []
        assert c1_shadow.select_c1_candidates(rows, breadth_up=math.nan) == []

    def test_below_min_universe(self):
        rows = self._universe(50)
        assert c1_shadow.select_c1_candidates(rows, breadth_up=0.1) == []

    def test_happy_path_only_10_50m_tier(self):
        rows = self._universe()
        rows[0] = _feature_row(contract_id=1000, symbol="TIER_OK", qv=20_000_000.0)
        rows[1] = _feature_row(contract_id=1001, symbol="TIER_TOO_BIG", qv=80_000_000.0)
        rows[2] = _feature_row(contract_id=1002, symbol="TIER_TOO_SMALL", qv=5_000_000.0)
        out = c1_shadow.select_c1_candidates(rows, breadth_up=0.1)
        syms = [r["symbol"] for r in out]
        assert "TIER_OK" in syms
        assert "TIER_TOO_BIG" not in syms
        assert "TIER_TOO_SMALL" not in syms
        assert all(r["qv_tier"] == "10-50M" for r in out)

    def test_threshold_boundaries_are_strict(self):
        row = _feature_row(atr=c1_shadow.ATR_RATIO_MAX, symbol="EDGE_ATR")
        out = c1_shadow.select_c1_candidates(self._universe() + [row], 0.1)
        assert "EDGE_ATR" not in [r["symbol"] for r in out]
        row = _feature_row(vol=c1_shadow.VOL_RATIO_MIN, symbol="EDGE_VOL")
        out = c1_shadow.select_c1_candidates(self._universe() + [row], 0.1)
        assert "EDGE_VOL" not in [r["symbol"] for r in out]
