from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Chat

from app.config import Settings
from app.database.models import Base
from app.database.session import create_database
from app.modules.games.handlers import (
    _wordseek_enabled,
    wordoff_command,
    wordon_command,
    wordseek_command,
    wordseek_text_handler,
)
from app.services import group_policy


@pytest.fixture(autouse=True)
def clear_group_policy_cache():
    group_policy._POLICY_CACHE.clear()
    yield
    group_policy._POLICY_CACHE.clear()


@pytest.fixture
async def wordseek_group_context(tmp_path):
    engine, sessions = create_database(f"sqlite+aiosqlite:///{tmp_path / 'wordseek-policy.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    context = SimpleNamespace(
        args=[],
        application=SimpleNamespace(
            bot_data={
                "settings": Settings(bot_token="token", owner_id=10),
                "sessions": sessions,
            }
        ),
    )
    yield context
    await engine.dispose()


def make_update(chat_id=-1001, user_id=10, text="/wordoff"):
    message = SimpleNamespace(
        text=text,
        reply_text=AsyncMock(),
    )
    chat = SimpleNamespace(id=chat_id, type=Chat.SUPERGROUP)
    user = SimpleNamespace(id=user_id)
    return SimpleNamespace(
        effective_message=message,
        effective_chat=chat,
        effective_user=user,
    )


@pytest.mark.asyncio
async def test_wordseek_toggle_is_group_scoped_and_persistent(wordseek_group_context):
    context = wordseek_group_context
    first_group = make_update(-1001)
    second_group = make_update(-1002)

    assert await _wordseek_enabled(first_group, context) is True
    await wordoff_command(first_group, context)

    assert await _wordseek_enabled(first_group, context) is False
    assert await _wordseek_enabled(second_group, context) is True
    first_group.effective_message.reply_text.assert_awaited_once()

    # Drop the in-process cache and confirm the value is recovered from storage.
    group_policy._POLICY_CACHE.pop(-1001, None)
    assert await _wordseek_enabled(first_group, context) is False
    await wordon_command(first_group, context)
    assert await _wordseek_enabled(first_group, context) is True


@pytest.mark.asyncio
async def test_only_primary_owner_can_toggle_wordseek(wordseek_group_context):
    context = wordseek_group_context
    non_owner = make_update(user_id=99)

    await wordoff_command(non_owner, context)

    assert await _wordseek_enabled(non_owner, context) is True
    non_owner.effective_message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_wordseek_commands_and_plain_guesses_are_silent(wordseek_group_context):
    context = wordseek_group_context
    update = make_update()
    await wordoff_command(update, context)

    command_update = make_update(text="/wordseek")
    await wordseek_command(command_update, context)
    command_update.effective_message.reply_text.assert_not_awaited()

    text_update = make_update(text="apple")
    await wordseek_text_handler(text_update, context)
    text_update.effective_message.reply_text.assert_not_awaited()
