from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from titan.db.models import NotificationSetting
from titan.modules.notifications.bot import TelegramCommandBot
from titan.modules.notifications.telegram import CATEGORIES


@pytest.fixture
def bot(database, settings):
    configured = settings.model_copy(
        update={"telegram_chat_ids": [101, 202], "telegram_admin_chat_ids": [101]}
    )
    instance = TelegramCommandBot(configured, database, None, None)
    instance.send_message = AsyncMock()
    instance.edit_message_text = AsyncMock()
    instance.answer_callback_query = AsyncMock()
    instance._settings_view = AsyncMock(return_value=("sensitive settings", {}))
    return instance


@pytest.mark.asyncio
async def test_nonadmin_cannot_view_settings_via_command_or_callback(bot):
    await bot.handle_update({"message": {"chat": {"id": 202}, "text": "/settings"}})
    await bot.handle_callback_query(
        {"id": "q1", "data": "cb:settings", "message": {"chat": {"id": 202}, "message_id": 55}}
    )
    bot._settings_view.assert_not_awaited()
    assert "ادمین" in bot.send_message.await_args_list[0].args[1]
    assert "ادمین" in bot.answer_callback_query.await_args_list[0].args[1]
    await bot._client.aclose()


@pytest.mark.asyncio
async def test_admin_can_view_settings(bot):
    await bot.handle_update({"message": {"chat": {"id": 101}, "text": "/settings"}})
    await bot.handle_callback_query(
        {"id": "q2", "data": "cb:settings", "message": {"chat": {"id": 101}, "message_id": 56}}
    )
    assert bot._settings_view.await_count == 2
    await bot._client.aclose()


@pytest.mark.asyncio
async def test_adding_recipient_preserves_fallback_and_does_not_grant_admin(bot, database):
    async with database.session() as session:
        for category in CATEGORIES:
            session.add(
                NotificationSetting(
                    category=category,
                    enabled=False,
                    sensitivity="BALANCED",
                    min_score=55,
                    timeframes=[],
                    stages=[],
                    chat_ids=[],
                )
            )
    bot._awaiting_chat_id.add(101)
    await bot.handle_update({"message": {"chat": {"id": 101}, "text": "303"}})
    async with database.session() as session:
        rows = list((await session.scalars(select(NotificationSetting))).all())
        assert len(rows) == len(CATEGORIES)
        assert all(row.chat_ids == [101, 202, 303] for row in rows)
        assert all(not row.enabled for row in rows)
    assert 303 not in bot.admin_chats
    await bot._client.aclose()
