from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from titan.db.models import FloorSettings, NotificationSetting, TelegramDelivery
from titan.modules.notifications.bot import TelegramCommandBot
from titan.modules.notifications.telegram import retry_failed_deliveries
from titan.workers.runner import TitanWorker


@pytest.mark.asyncio
async def test_old_floor_controls_are_blocked_but_atl_and_signals_remain(database, settings):
    config = settings.model_copy(update={"telegram_chat_ids": [101], "telegram_admin_chat_ids": [101]})
    bot = TelegramCommandBot(config, database, None, None)
    bot.answer_callback_query = AsyncMock()
    bot.edit_message_text = AsyncMock()
    async with database.session() as session:
        row = FloorSettings(
            id=1,
            profile="BALANCED",
            min_score=55,
            max_distance_percent=1,
            min_confirmations=2,
            min_alert_interval_seconds=900,
            timeframes=[],
            floor_types=[],
            stages=[],
            is_active=False,
        )
        session.add(row)
    try:
        text, markup = await bot._settings_view()
        callbacks = [button["callback_data"] for row in markup["inline_keyboard"] for button in row]
        assert "cb:toggle:floor" not in callbacks and "cb:notify:FLOOR_ALERTS" not in callbacks
        assert "cb:notify:ATL_ALERTS" in callbacks and "cb:toggle:short" in callbacks
        assert "هشدارهای کف تاریخی" in text and "موتور کف:" not in text
        for old in ("cb:toggle:floor", "cb:notify:FLOOR_ALERTS", "cb:scan:floor", "cb:preset:BALANCED"):
            await bot.handle_callback_query(
                {"id": "q", "data": old, "message": {"chat": {"id": 101}, "message_id": 7}}
            )
            assert "حذف" in bot.answer_callback_query.await_args.args[1]
        async with database.session() as session:
            row = await session.scalar(select(FloorSettings))
            assert row is not None and not row.is_active
    finally:
        await bot._client.aclose()


@pytest.mark.asyncio
async def test_floor_retry_cancelled_even_if_legacy_setting_enabled(database, settings):
    async with database.session() as session:
        session.add(
            NotificationSetting(
                category="FLOOR_ALERTS",
                enabled=True,
                sensitivity="BALANCED",
                min_score=55,
                timeframes=[],
                stages=[],
                chat_ids=[101],
            )
        )
        session.add(
            TelegramDelivery(
                dedupe_key="floor:test:101",
                chat_id="101",
                message_type="FLOOR_ALERT",
                payload={"_text": "test"},
                status="FAILED",
                attempts=1,
            )
        )
    async with database.session() as session:
        result = await retry_failed_deliveries(session, settings)
        assert result["attempted"] == 0 and result["sent"] == 0
    async with database.session() as session:
        delivery = await session.scalar(select(TelegramDelivery))
        assert delivery is not None and delivery.status == "CANCELLED"


@pytest.mark.asyncio
async def test_worker_retains_shared_ingestion_atl_and_signals_without_floor_jobs(settings):
    worker = TitanWorker(settings)
    try:
        worker.configure()
        names = {job.id for job in worker.scheduler.get_jobs()}
        assert {
            "shared-market-data", "atl-monitor", "short-term-signals", "strategy-signals",
            "short-term-live-lifecycle", "short-term-outcomes",
        } <= names
        assert "floor-monitor" not in names and "floor-evaluation" not in names
    finally:
        await worker.client.close()
        await worker.database.dispose()


@pytest.mark.asyncio
async def test_shared_sync_retains_crypto_perpetual_candles(database, settings, monkeypatch):
    from types import SimpleNamespace

    from tests.unit.test_expanded_engines import _contract
    from titan.modules.market_data import shared

    now = __import__("datetime").datetime.now(__import__("datetime").UTC)
    async with database.session() as session:
        contract = await _contract(session, symbol="SYNC-RETAIN-SWAP-USDT")
        symbol = contract.symbol
    calls = []

    async def fake_sync(session, client, contract, timeframe, **kwargs):
        calls.append((contract.symbol, timeframe, kwargs["target_bars"]))
        return {"validation": SimpleNamespace(status="VALID", valid_count=7), "inserted": 2, "updated": 1}

    monkeypatch.setattr(shared, "sync_candles", fake_sync)
    result = await shared.sync_shared_market_candles(
        database, None, settings, timeframes=("1m", "1h"), target_bars=400, now=now
    )
    assert result["contracts"] == 1 and result["jobs"] == 2 and result["failed"] == 0
    assert sorted(calls) == [(symbol, "1h", 400), (symbol, "1m", 400)]
