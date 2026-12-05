from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.errors import UserNotParticipantError
from telethon.tl.functions.messages import ImportChatInviteRequest

from app.modules.music.player_pool import MultiCallPool


class _FakeClient:
    def __init__(self, joined=True):
        self.joined = joined
        self.get_me = AsyncMock(return_value=SimpleNamespace(id=123))
        self.get_permissions = AsyncMock(side_effect=self._get_permissions)
        self.entity = SimpleNamespace(id=3801913218)
        self.get_dialogs = AsyncMock(side_effect=self._get_dialogs)
        self.get_entity = AsyncMock(side_effect=ValueError("entity not cached"))
        self.imports = []

    async def _get_dialogs(self, limit=None):
        if not self.joined:
            return []
        return [SimpleNamespace(id=-100123, entity=self.entity)]

    async def _get_permissions(self, _chat_id, _user):
        if not self.joined:
            raise UserNotParticipantError(request=None)
        return object()

    async def __call__(self, request):
        self.imports.append(request)
        self.joined = True


def _pool(client):
    pool = MultiCallPool()
    pool.clients = [client]
    pool.instances = [object()]
    pool.chat_to_slot[-100123] = 0
    pool.slot_to_chat[0] = -100123
    return pool


@pytest.mark.asyncio
async def test_existing_player_member_does_not_import_invite():
    client = _FakeClient(joined=True)
    pool = _pool(client)

    member = await pool.ensure_member(-100123)

    assert member.id == 123
    assert client.imports == []
    client.get_permissions.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_member_is_reported_without_consuming_invite():
    client = _FakeClient(joined=False)
    pool = _pool(client)

    member = await pool.ensure_member(-100123)

    assert member is None
    assert client.imports == []


@pytest.mark.asyncio
async def test_invite_is_imported_only_after_membership_check_fails():
    client = _FakeClient(joined=False)
    pool = _pool(client)

    member = await pool.ensure_member(-100123, "https://t.me/+freshInvite")

    assert member.id == 123
    assert len(client.imports) == 1
    assert isinstance(client.imports[0], ImportChatInviteRequest)
    assert client.get_permissions.await_count == 1
