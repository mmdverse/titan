"""Market conditions are telemetry only: the overview job must never push to Telegram."""

from __future__ import annotations

import pytest

from titan.workers import jobs


@pytest.mark.asyncio
async def test_market_overview_records_conditions_without_dispatch(monkeypatch) -> None:
    async def fake_capture(database):  # noqa: ARG001
        return {"condition_ids": [1, 2, 3], "status": "CAPTURED"}

    def boom(*args, **kwargs):  # noqa: ARG001
        raise AssertionError("realtime market-condition push must not run")

    import titan.modules.monitoring.overview as overview
    import titan.modules.notifications.telegram as telegram

    monkeypatch.setattr(overview, "capture_market_overview", fake_capture)
    monkeypatch.setattr(telegram, "dispatch_market_conditions", boom)

    result = await jobs.run_market_overview(database=None, settings=None)  # type: ignore[arg-type]

    assert result["condition_ids"] == [1, 2, 3]
    assert result["notifications"]["attempted"] == 0
