from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Chat

from app.config import Settings
from app.database.models import Base
from app.database.session import create_database
from app.modules.community import giveaway
from app.services.group_policy import GroupPolicyRepository


@pytest.fixture
async def giveaway_context(tmp_path):
    engine, sessions = create_database(f"sqlite+aiosqlite:///{tmp_path / 'giveaway.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    settings = Settings(bot_token="token", owner_id=10)
    context = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"sessions": sessions, "settings": settings}
        ),
        bot=SimpleNamespace(id=99, send_message=AsyncMock()),
    )
    yield context, GroupPolicyRepository(sessions)
    giveaway._POLICY_CACHE.clear()
    await engine.dispose()


def _update(chat_id, text, *, user_id=10, reply=None):
    message = SimpleNamespace(
        text=text,
        reply_to_message=reply,
        reply_text=AsyncMock(),
        reply_photo=AsyncMock(),
    )
    return SimpleNamespace(
        effective_message=message,
        effective_chat=SimpleNamespace(
            id=chat_id, type=Chat.SUPERGROUP, title=f"Group {chat_id}"
        ),
        effective_user=SimpleNamespace(
            id=user_id, is_bot=False, full_name=f"User {user_id}", username=None
        ),
    )


@pytest.mark.asyncio
async def test_start_clears_only_old_giveaways_and_preserves_daily_state(
    giveaway_context, monkeypatch
):
    context, repository = giveaway_context
    await repository.set_value(0, "global_giveaway", {"members": {"1": {"score": 99}}})
    await repository.set_value(-1002, "giveaway", {"members": {"2": {"score": 50}}})
    await repository.set_value(-1002, "daily_reset_at", "2026-12-01T00:00:00+00:00")
    monkeypatch.setattr(giveaway, "_eligible_group", AsyncMock(return_value=True))

    update = _update(-1001, "/gw start")
    await giveaway.giveaway_text_handler(update, context)

    started = await repository.get(-1001)
    other_group = await repository.get(-1002)
    global_policy = await repository.get(0)
    assert started["giveaway"]["active"] is True
    assert started["giveaway"]["scope"] == "group"
    assert started["giveaway"]["chat_id"] == -1001
    assert "giveaway" not in other_group
    assert other_group["daily_reset_at"] == "2026-12-01T00:00:00+00:00"
    assert "global_giveaway" not in global_policy
    assert global_policy["giveaway_v2_migrated"] is True


@pytest.mark.asyncio
async def test_group_scoring_is_isolated_and_keeps_reply_point_rules(
    giveaway_context, monkeypatch
):
    context, repository = giveaway_context
    await repository.set_value(
        -1001,
        "giveaway",
        {
            "active": True,
            "scope": "group",
            "chat_id": -1001,
            "started_at": giveaway._now().isoformat(),
            "ends_at": (giveaway._now().replace(year=giveaway._now().year + 1)).isoformat(),
            "members": {
                "22": {
                    "name": "Participant", "score": 0.0, "channel_ok": True,
                    "recent": [], "flags": [], "risk": 0, "last_text": "",
                    "last_at": 0, "messages": 0, "replies": 0,
                    "distinct_replies": [], "groups": [-1001],
                }
            },
        },
    )
    monkeypatch.setattr(giveaway, "_eligible_group", AsyncMock(return_value=True))
    monkeypatch.setattr(giveaway, "_channel_member", AsyncMock(return_value=True))

    standalone = _update(-1001, "hello everyone", user_id=22)
    await giveaway.giveaway_text_handler(standalone, context)
    state = await repository.get(-1001)
    assert state["giveaway"]["members"]["22"]["score"] == 0.5

    reply = SimpleNamespace(from_user=SimpleNamespace(id=33, is_bot=False))
    replied = _update(-1001, "thanks for the reply", user_id=22, reply=reply)
    await giveaway.giveaway_text_handler(replied, context)
    state = await repository.get(-1001)
    assert state["giveaway"]["members"]["22"]["score"] == 1.5
    assert state["giveaway"]["members"]["22"]["groups"] == [-1001]
    assert "giveaway" not in await repository.get(-1002)

@pytest.mark.asyncio
async def test_channel_membership_lookup_is_cached_and_can_be_refreshed(giveaway_context):
    context, _ = giveaway_context
    context.bot.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="member", is_member=True)
    )

    assert await giveaway._channel_member(context, 22) is True
    assert await giveaway._channel_member(context, 22) is True
    assert context.bot.get_chat_member.await_count == 1

    # The join-confirmation button must bypass a stale negative cache.
    assert await giveaway._channel_member(context, 22, force_refresh=True) is True
    assert context.bot.get_chat_member.await_count == 2
