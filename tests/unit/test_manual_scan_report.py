from unittest.mock import AsyncMock

import pytest

from titan.modules.notifications import bot as bot_module
from titan.modules.notifications.bot import TelegramCommandBot


@pytest.mark.asyncio
async def test_manual_short_scan_reports_nested_result(database, settings, monkeypatch):
    worker = TelegramCommandBot(settings, database, None, None)
    worker.send_message = AsyncMock()
    mock = AsyncMock(
        return_value={"status": "SUCCESS", "result": {"contracts_scanned": 37, "signals_created": 4}}
    )
    monkeypatch.setattr(bot_module, "run_tracked_job", mock)
    await worker._scan_and_report(1, "short")
    text = worker.send_message.await_args.args[1]
    assert mock.await_args.args[2] == "short-term-signals"
    assert "37" in text and "4" in text
    await worker._client.aclose()


@pytest.mark.asyncio
async def test_manual_short_scan_reports_skipped_instead_of_fake_zero(database, settings, monkeypatch):
    worker = TelegramCommandBot(settings, database, None, None)
    worker.send_message = AsyncMock()
    monkeypatch.setattr(
        bot_module, "run_tracked_job", AsyncMock(return_value={"status": "SKIPPED", "reason": "lock_held"})
    )
    await worker._scan_and_report(1, "short")
    text = worker.send_message.await_args.args[1]
    assert "اسکن شروع نشد" in text
    await worker._client.aclose()


@pytest.mark.asyncio
async def test_manual_and_scheduled_scan_use_one_shared_lock(database):
    import asyncio

    from titan.workers.locks import JobLockManager, run_tracked_job

    scheduled = JobLockManager(database)
    manual = JobLockManager(database)
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = []

    async def scan():
        calls.append("scheduled")
        started.set()
        await finish.wait()
        return {"signals_created": 1}

    task = asyncio.create_task(
        run_tracked_job(database, scheduled, "short-term-signals", scan, ttl_seconds=300)
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    try:
        result = await run_tracked_job(database, manual, "short-term-signals", scan, ttl_seconds=300)
        assert result["status"] == "SKIPPED"
        assert calls == ["scheduled"]
    finally:
        finish.set()
        await task
        await scheduled.aclose()
        await manual.aclose()
