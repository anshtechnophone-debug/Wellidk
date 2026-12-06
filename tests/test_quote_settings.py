import pytest

from app.database.session import create_database, initialize_schema
from app.modules.quote_settings import QuoteGroupSettings, get_quote_settings


@pytest.mark.asyncio
async def test_quote_settings_defaults_and_persistence():
    engine, sessions = create_database("sqlite+aiosqlite:///:memory:")
    try:
        await initialize_schema(engine)
        defaults = await get_quote_settings(sessions, -100123)
        assert defaults["background_color"] == "#34233f"
        assert defaults["media_default"] is False
        assert defaults["show_reply"] is True
        assert defaults["image_format"] == "sticker"
        assert defaults["ratings_enabled"] is True
        assert defaults["privacy_enabled"] is False

        async with sessions.begin() as session:
            session.add(QuoteGroupSettings(
                chat_id=-100123,
                background_color="#cbafff",
                media_default=True,
                show_reply=False,
                image_format="png",
                ratings_enabled=False,
                privacy_enabled=True,
                partial_mode=True,
                emoji_style="bold",
            ))

        saved = await get_quote_settings(sessions, -100123)
        assert saved == {
            "background_color": "#cbafff",
            "media_default": True,
            "show_reply": False,
            "image_format": "png",
            "ratings_enabled": False,
            "privacy_enabled": True,
            "partial_mode": True,
            "emoji_style": "bold",
        }
    finally:
        await engine.dispose()
