from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.modules.music.handlers import MusicPlugin


def _update(chat_id, user_id):
    message = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(id=user_id),
        effective_message=message,
    )


@pytest.mark.asyncio
async def test_permission_notice_cooldown_is_shared_by_group(monkeypatch):
    plugin = MusicPlugin.__new__(MusicPlugin)
    plugin._permission_notice_at = {}
    plugin._require_membership = AsyncMock(return_value=True)
    plugin._can_control = AsyncMock(return_value=False)

    now = [100.0]
    monkeypatch.setattr("app.modules.music.handlers.time.monotonic", lambda: now[0])

    first = _update(-1001, 11)
    second = _update(-1001, 22)

    assert await plugin._reject_control(first) is True
    now[0] += 1
    assert await plugin._reject_control(second) is True

    first.effective_message.reply_text.assert_awaited_once()
    second.effective_message.reply_text.assert_not_awaited()

    now[0] += 30
    assert await plugin._reject_control(second) is True
    second.effective_message.reply_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_permission_notice_cooldown_is_independent_between_groups(monkeypatch):
    plugin = MusicPlugin.__new__(MusicPlugin)
    plugin._permission_notice_at = {}
    plugin._require_membership = AsyncMock(return_value=True)
    plugin._can_control = AsyncMock(return_value=False)
    monkeypatch.setattr("app.modules.music.handlers.time.monotonic", lambda: 100.0)

    first = _update(-1001, 11)
    second = _update(-1002, 11)

    assert await plugin._reject_control(first) is True
    assert await plugin._reject_control(second) is True

    first.effective_message.reply_text.assert_awaited_once()
    second.effective_message.reply_text.assert_awaited_once()
