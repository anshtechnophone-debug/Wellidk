import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.database.models import GlobalUser, KnownUser
from app.database.session import create_database, initialize_schema
from app.modules.quote_generator import _recent_group_messages, _render_sticker, _resolve_hidden_forward_user, _resolve_quote_sender
from app.services.activity_log import ActivityEvent


@pytest.mark.asyncio
async def test_multi_message_quote_reads_recent_group_activity_in_order():
    engine, sessions = create_database("sqlite+aiosqlite:///:memory:")
    try:
        await initialize_schema(engine)
        now = datetime.now(UTC)
        async with sessions.begin() as session:
            session.add_all([
                GlobalUser(
                    user_id=101, username="alpha", first_name="Alpha", last_name="One",
                    is_bot=False, seen_in_private=False, seen_in_groups=True,
                    first_seen=now, last_seen=now,
                ),
                GlobalUser(
                    user_id=102, username="beta", first_name="Beta", last_name="Two",
                    is_bot=False, seen_in_private=False, seen_in_groups=True,
                    first_seen=now, last_seen=now,
                ),
                ActivityEvent(
                    chat_id=-100123, event_type="message", actor_id=101,
                    message_id=40, status="observed",
                    details=json.dumps({"text_or_caption": "first message"}),
                    created_at=now,
                ),
                ActivityEvent(
                    chat_id=-100123, event_type="message", actor_id=102,
                    message_id=41, status="observed",
                    details=json.dumps({"text_or_caption": "second message"}),
                    created_at=now,
                ),
            ])
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"sessions": sessions})
        )
        rows = await _recent_group_messages(context, -100123, 41, 2)
        assert [row["name"] for row in rows] == ["Alpha One", "Beta Two"]
        assert [row["text"] for row in rows] == ["first message", "second message"]
        assert [row["render_text"] for row in rows] == ["first message", "second message"]
        assert [row["user_id"] for row in rows] == [101, 102]
        assert all(row["entities"] == [] for row in rows)
    finally:
        await engine.dispose()


def test_quote_renderer_can_produce_png_and_webp():
    png = _render_sticker("Hello from XYRON", "Test User", None, None, 0, image_format="PNG")
    webp = _render_sticker("Hello from XYRON", "Test User", None, None, 0)
    assert png.read(8) == b"\x89PNG\r\n\x1a\n"
    assert webp.read(4) == b"RIFF"
    assert webp.read(4) != b""



@pytest.mark.asyncio
async def test_hidden_forward_lookup_requires_one_exact_display_name_match():
    engine, sessions = create_database("sqlite+aiosqlite:///:memory:")
    try:
        await initialize_schema(engine)
        now = datetime.now(UTC)
        async with sessions.begin() as session:
            session.add(GlobalUser(
                user_id=909, username="must_not_be_rendered",
                first_name="Hidden", last_name="Sender",
                is_bot=False, seen_in_private=False, seen_in_groups=True,
                first_seen=now, last_seen=now,
            ))
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"sessions": sessions})
        )
        message = SimpleNamespace(
            forward_origin=SimpleNamespace(sender_user_name="Hidden Sender"),
            forward_sender_name=None,
        )
        resolved = await _resolve_hidden_forward_user(context, message)
        assert resolved.id == 909
        assert resolved.full_name == "Hidden Sender"
        assert resolved.username is None
    finally:
        await engine.dispose()



@pytest.mark.asyncio
async def test_group_forward_is_attributed_to_origin_only_when_origin_is_known_member():
    engine, sessions = create_database("sqlite+aiosqlite:///:memory:")
    try:
        await initialize_schema(engine)
        now = datetime.now(UTC)
        async with sessions.begin() as session:
            session.add(KnownUser(
                chat_id=-1001, user_id=77, username="origin_handle",
                first_name="Origin", last_seen=now,
            ))
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"sessions": sessions})
        )
        origin_user = SimpleNamespace(id=77, full_name="Origin User")
        origin = SimpleNamespace(type="user", sender_user=origin_user, chat=None, sender_chat=None)
        forwarder = SimpleNamespace(id=42, full_name="Forwarder")
        message = SimpleNamespace(
            forward_origin=origin,
            forward_from=None,
            forward_from_chat=None,
            forward_sender_name=None,
            from_user=forwarder,
            sender_chat=None,
        )
        author, include_forward = await _resolve_quote_sender(
            context, message, -1001, "supergroup"
        )
        assert author.id == 77
        assert include_forward is False

        outsider = SimpleNamespace(id=88, full_name="Outsider")
        message.forward_origin = SimpleNamespace(
            type="user", sender_user=outsider, chat=None, sender_chat=None
        )
        author, include_forward = await _resolve_quote_sender(
            context, message, -1001, "supergroup"
        )
        assert author.id == 42
        assert include_forward is True
    finally:
        await engine.dispose()
