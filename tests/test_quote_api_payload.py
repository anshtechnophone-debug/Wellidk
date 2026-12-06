from types import SimpleNamespace

from app.modules.quote_api_client import strip_quote_usernames
from app.modules.quote_api_payload import build_quote_message, media_fields, serialize_entities


def test_quote_message_keeps_display_name_but_never_sends_username():
    user = SimpleNamespace(id=42, full_name="Display Name", username="private_handle")
    message = build_quote_message(
        user_id=user.id,
        display_name=user.full_name,
        chat_id=-100123,
        text="Hello",
    )
    assert message["from"]["name"] == "Display Name"
    assert "username" not in message["from"]
    assert "private_handle" not in repr(strip_quote_usernames(message))


def test_quote_payload_preserves_telegram_entity_offsets():
    entity = SimpleNamespace(type="bold", offset=2, length=5, url=None, language=None, custom_emoji_id=None, user=None)
    assert serialize_entities([entity]) == [{"type": "bold", "offset": 2, "length": 5}]


def test_photo_media_is_passed_by_file_id_not_downloaded():
    photo = SimpleNamespace(file_id="telegram-file-id", width=1280, height=720)
    message = SimpleNamespace(photo=[photo], video=None, animation=None, sticker=None, video_note=None, voice=None, audio=None, document=None)
    fields = media_fields(message, enabled=True, crop=True)
    assert fields["media"]["file_id"] == "telegram-file-id"
    assert fields["mediaCrop"] is True
    assert fields["mediaType"] == "photo"


def test_username_keys_are_removed_recursively():
    payload = {
        "from": {"name": "Display", "username": "handle"},
        "replyMessage": {"from": {"name": "Reply", "username": "reply_handle"}},
    }
    clean = strip_quote_usernames(payload)
    assert clean == {
        "from": {"name": "Display"},
        "replyMessage": {"from": {"name": "Reply"}},
    }
