from unittest.mock import AsyncMock, SimpleNamespace

import pytest

from app.modules.games.handlers import (
    _send_wordseek_keyboard_fallback,
    _wordseek_feedback_text,
)


def test_wordseek_feedback_renders_colored_letter_rows_as_text():
    rendered = _wordseek_feedback_text(
        5, ("crane",), ("🟩🟨🟥🟥🟨",), ending_text="Game complete."
    )

    assert "<b>5 LETTERS</b>" in rendered
    assert "1/30 guesses" in rendered
    assert "🟩C 🟨R 🟥A 🟥N 🟨E" in rendered
    assert "Game complete." in rendered


@pytest.mark.asyncio
async def test_wordseek_sender_uses_ptb_bot_api_without_manual_url():
    message = SimpleNamespace(
        chat_id=-100123,
        message_id=456,
        message_thread_id=None,
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    context = SimpleNamespace(bot=bot)

    await _send_wordseek_keyboard_fallback(
        message, context, "<b>5 LETTERS</b>", ("crane",), ("🟩🟨🟥🟥🟨",)
    )

    bot.send_message.assert_awaited_once_with(
        chat_id=-100123,
        text="<b>5 LETTERS</b>",
        parse_mode="HTML",
        reply_to_message_id=456,
        message_thread_id=None,
    )
