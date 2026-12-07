import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.database.models import GlobalUser
from app.database.session import create_database, initialize_schema
from app.modules.quote_generator import _recent_group_messages, _render_multi_sticker, _render_sticker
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
        assert rows == [
            {"name": "Alpha One", "text": "first message", "user_id": 101},
            {"name": "Beta Two", "text": "second message", "user_id": 102},
        ]
    finally:
        await engine.dispose()


def test_quote_renderer_can_produce_png_and_webp():
    png = _render_sticker("Hello from XYRON", "Test User", None, None, 0, image_format="PNG")
    webp = _render_sticker("Hello from XYRON", "Test User", None, None, 0)
    assert png.read(8) == b"\x89PNG\r\n\x1a\n"
    assert webp.read(4) == b"RIFF"
    assert webp.read(4) != b""


def test_quote_renderer_draws_reply_as_a_nested_preview_card():
    plain = _render_sticker("This is the reply", "Reply Author", None, None, 0, image_format="PNG")
    nested = _render_sticker(
        "This is the reply", "Reply Author", None, None, 0,
        image_format="PNG", reply_preview=("Original Author", "The original message"),
    )
    from PIL import Image
    plain_image = Image.open(plain)
    nested_image = Image.open(nested)
    assert nested_image.height > plain_image.height
    assert nested_image.width == plain_image.width


def test_multi_message_quote_uses_separate_rows_and_fits_sticker_canvas():
    from PIL import Image

    messages = [
        {"name": "ANSH", "text": "Hey", "user_id": 1},
        {"name": "ANSH", "text": ".", "user_id": 1},
        {"name": "Another user", "text": "A second readable message", "user_id": 2},
    ]
    sticker = _render_multi_sticker(messages, None, 0, image_format="PNG")
    rendered = Image.open(sticker)
    assert rendered.width == 512
    assert 250 < rendered.height < 512


def test_multi_message_quote_supports_ten_messages_without_overflow():
    from PIL import Image

    messages = [
        {"name": f"User {index}", "text": f"Message number {index}", "user_id": index}
        for index in range(10)
    ]
    sticker = _render_multi_sticker(messages, None, 1, image_format="PNG")
    rendered = Image.open(sticker)
    assert rendered.width == 512
    assert rendered.height <= 512
