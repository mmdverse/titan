from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tests.unit.test_expanded_engines import _contract, _trend_frame
from titan.db.models import StrategyAssignment, StrategyDefinition
from titan.modules.strategy_engine import engine


@pytest.mark.asyncio
async def test_scan_prepares_features_and_regime_only_from_signal_prefix(database, settings, monkeypatch):
    frame = _trend_frame()
    observations = {}

    async def fake_candles(*args, **kwargs):
        return [object()]

    def fake_validation(*args, **kwargs):
        return SimpleNamespace(score=100, candles=[])

    def fake_regime(data):
        observations["regime_last"] = data.index[-1]
        return SimpleNamespace(regime="SIDEWAYS", confidence=1, as_dict=lambda: {})

    class Strategy:
        def prepare(self, data):
            observations["prepare_last"] = data.index[-1]
            return data.assign(test_feature=1.0)

        def generate(self, data, index, direction, context):
            observations["generate_last"] = data.index[index]
            assert "test_feature" in data.columns
            return None

    monkeypatch.setattr(engine, "recent_candles", fake_candles)
    monkeypatch.setattr(engine, "validate_candles", fake_validation)
    monkeypatch.setattr(engine, "candles_to_frame", lambda _: frame)
    monkeypatch.setattr(engine, "detect_regime", fake_regime)
    monkeypatch.setattr(engine, "get_strategy", lambda *_: Strategy())
    async with database.session() as session:
        contract = await _contract(session, symbol="PREPARE-SWAP-USDT")
        strategy = StrategyDefinition(
            name="test",
            version="1",
            description="test",
            status="PAPER_TRADING",
            parameters={},
            compatible_regimes=[],
        )
        session.add(strategy)
        await session.flush()
        assignment = StrategyAssignment(
            contract_id=contract.id,
            strategy_id=strategy.id,
            direction="LONG",
            timeframe="1h",
            status="PAPER_TRADING",
            reason="test",
        )
        session.add(assignment)
        await session.flush()
        result = await engine.scan_assignment(session, settings, assignment, now=datetime.now(UTC))
        assert result["status"] == "NO_SIGNAL"
    expected = frame.index[-2]
    assert observations == {"regime_last": expected, "prepare_last": expected, "generate_last": expected}
