from types import SimpleNamespace

from app.modules.quote_api_client import strip_quote_usernames
from app.modules.quote_api_payload import build_history_message, build_quote_message, media_fields, serialize_entities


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



def test_forward_attribution_uses_display_name_without_username():
    origin_user = SimpleNamespace(id=77, full_name="Original Sender")
    origin = SimpleNamespace(type="user", sender_user=origin_user, chat=None, sender_chat=None, sender_user_name=None)
    source = SimpleNamespace(forward_origin=origin)
    message = build_quote_message(
        user_id=42,
        display_name="Forwarder",
        chat_id=-100123,
        text="Forwarded text",
        source_message=source,
    )
    assert message["forward"]["name"] == "Original Sender"
    assert message["forward"]["label"] == "Forwarded from Original Sender"
    assert "username" not in repr(message)


def test_reply_preview_includes_media_thumbnail_reference():
    photo = SimpleNamespace(file_id="reply-photo-id")
    reply = SimpleNamespace(
        from_user=SimpleNamespace(id=8, full_name="Reply Author"),
        sender_chat=None,
        text=None,
        caption=None,
        entities=[],
        caption_entities=[],
        photo=[photo],
        sticker=None,
        animation=None,
        video=None,
        video_note=None,
        voice=None,
        audio=None,
        document=None,
    )
    message = build_quote_message(
        user_id=42,
        display_name="Sender",
        chat_id=-100123,
        text="Replying",
        reply_message=reply,
    )
    assert message["replyMessage"]["name"] == "Reply Author"
    assert message["replyMessage"]["media"] == {"kind": "photo", "fileId": "reply-photo-id"}


def test_album_replaces_single_media_field():
    message = build_quote_message(
        user_id=42,
        display_name="Sender",
        chat_id=-100123,
        text="Album caption",
        album=[
            {"file_id": "photo-1", "type": "photo", "width": 800, "height": 600},
            {"file_id": "photo-2", "type": "photo", "width": 800, "height": 600},
        ],
    )
    assert len(message["album"]) == 2
    assert "media" not in message



def test_history_quote_preserves_entities_and_media_only_messages():
    payload = build_history_message(
        {
            "user_id": 101,
            "name": "History Sender",
            "text": "[photo]",
            "render_text": "",
            "entities": [{"type": "bold", "offset": 0, "length": 4}],
            "media_type": "photo",
            "media_file_id": "history-photo-id",
            "media_width": 640,
            "media_height": 480,
        },
        chat_id=-100123,
    )
    assert payload["text"] == ""
    assert payload["entities"] == [{"type": "bold", "offset": 0, "length": 4}]
    assert payload["media"]["file_id"] == "history-photo-id"
    assert payload["media"]["width"] == 640


def test_history_captioned_media_respects_media_flag():
    item = {
        "user_id": 101,
        "name": "History Sender",
        "text": "caption",
        "media_type": "photo",
        "media_file_id": "history-photo-id",
    }
    text_only = build_history_message(item, chat_id=-100123, include_media=False)
    with_media = build_history_message(item, chat_id=-100123, include_media=True)
    assert "media" not in text_only
    assert with_media["media"]["file_id"] == "history-photo-id"



def test_sender_colors_emoji_status_and_signature_are_preserved():
    source = SimpleNamespace(author_signature="Group Moderator")
    message = build_quote_message(
        user_id=42,
        display_name="Sender",
        chat_id=-100123,
        text="Hello",
        source_message=source,
        sender_colors={"accentColorId": 5, "backgroundEmojiId": "emoji-123"},
        emoji_status="status-456",
    )
    assert message["from"]["accentColorId"] == 5
    assert message["from"]["backgroundEmojiId"] == "emoji-123"
    assert message["from"]["emoji_status"] == "status-456"
    assert message["senderTag"] == "Group Moderator"
