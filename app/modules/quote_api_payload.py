"""Build Telegram-compatible payloads for the upstream QuotLy renderer."""
from __future__ import annotations

from typing import Any


def _entity_type(entity: Any) -> str:
    value = getattr(entity, "type", "")
    return str(getattr(value, "value", value))


def serialize_entities(entities: Any) -> list[dict[str, Any]]:
    """Preserve Telegram's UTF-16 offsets while dropping identity metadata."""
    result: list[dict[str, Any]] = []
    for entity in entities or ():
        kind = _entity_type(entity)
        offset = getattr(entity, "offset", None)
        length = getattr(entity, "length", None)
        if not kind or offset is None or length is None:
            continue
        item: dict[str, Any] = {"type": kind, "offset": int(offset), "length": int(length)}
        for field in ("url", "language", "custom_emoji_id"):
            value = getattr(entity, field, None)
            if value:
                item[field] = value
        # text_mention requires a Telegram user object; deliberately omit its
        # username and keep only stable ID/display-name fields.
        mentioned = getattr(entity, "user", None)
        if mentioned is not None:
            item["user"] = {
                "id": int(mentioned.id),
                "first_name": str(getattr(mentioned, "first_name", "") or ""),
                "last_name": str(getattr(mentioned, "last_name", "") or ""),
            }
        result.append(item)
    return result


def _file_dimensions(media: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for field in ("width", "height", "duration", "file_name", "file_size"):
        value = getattr(media, field, None)
        if value is not None:
            result[field] = value
    return result


def media_fields(message: Any, *, enabled: bool, crop: bool = False) -> dict[str, Any]:
    """Return the media/attachment fields understood by LyoSU quote-api."""
    if not enabled:
        return {}
    result: dict[str, Any] = {}

    photo = getattr(message, "photo", None)
    if photo:
        item = photo[-1]
        result["media"] = {"file_id": item.file_id, **_file_dimensions(item)}
        result["mediaType"] = "photo"
        result["mediaCrop"] = bool(crop)
        return result

    for attr, kind in (("video", "video"), ("animation", "animation"),
                       ("sticker", "sticker"), ("video_note", "video_note")):
        item = getattr(message, attr, None)
        if item:
            media = {"file_id": item.file_id, **_file_dimensions(item)}
            if kind in {"video", "video_note"}:
                media["is_video"] = True
            if kind == "animation" or getattr(item, "is_animated", False):
                media["is_animated"] = True
            if getattr(item, "is_video", False):
                media["is_video"] = True
            result["media"] = media
            result["mediaType"] = kind
            result["mediaCrop"] = bool(crop)
            duration = getattr(item, "duration", None)
            if duration is not None:
                result["mediaDuration"] = duration
            return result

    voice = getattr(message, "voice", None)
    if voice:
        result["voice"] = {
            "duration": int(getattr(voice, "duration", 0) or 0),
            **({"waveform": list(voice.waveform)} if getattr(voice, "waveform", None) else {}),
            "fileId": voice.file_id,
            "mimeType": getattr(voice, "mime_type", None),
        }
        result["mediaType"] = "voice"
        return result

    audio = getattr(message, "audio", None)
    if audio:
        result["media"] = {"file_id": audio.file_id, **_file_dimensions(audio)}
        result["audio"] = {
            "title": getattr(audio, "title", None),
            "performer": getattr(audio, "performer", None),
            "duration": getattr(audio, "duration", None),
            **({"thumb": {"file_id": audio.thumbnail.file_id}}
               if getattr(audio, "thumbnail", None) else {}),
        }
        result["mediaType"] = "audio"
        return result

    document = getattr(message, "document", None)
    if document:
        result["media"] = {"file_id": document.file_id, **_file_dimensions(document)}
        result["document"] = {
            "file_name": getattr(document, "file_name", None),
            "file_size": getattr(document, "file_size", None),
        }
        result["mediaType"] = "document"
    return result


def build_quote_message(
    *,
    user_id: int,
    display_name: str,
    chat_id: int,
    text: str,
    entities: Any = None,
    avatar_file_id: str | None = None,
    source_message: Any = None,
    include_media: bool = False,
    crop_media: bool = False,
    reply_message: Any = None,
    hide_sender: bool = False,
) -> dict[str, Any]:
    """Build one message; usernames are never part of this schema."""
    sender: dict[str, Any] = {
        "id": int(user_id),
        "name": False if hide_sender else (display_name or "Unknown user"),
    }
    if avatar_file_id and not hide_sender:
        sender["photo"] = {"big_file_id": avatar_file_id}
    else:
        sender["photo"] = {}

    result: dict[str, Any] = {
        "chatId": int(chat_id),
        "from": sender,
        "avatar": bool(avatar_file_id and not hide_sender),
        "text": text or "",
        "entities": serialize_entities(entities),
    }
    if source_message is not None:
        result.update(media_fields(source_message, enabled=include_media, crop=crop_media))

    if reply_message is not None:
        reply_user = getattr(reply_message, "from_user", None)
        reply_name = (
            getattr(reply_user, "full_name", None)
            or getattr(reply_message, "sender_chat", None) and getattr(reply_message.sender_chat, "title", None)
            or "Unknown user"
        )
        reply_from: dict[str, Any] = {
            "id": int(getattr(reply_user, "id", 0) or 0),
            "name": reply_name,
            "photo": {},
        }
        reply_text = (
            getattr(reply_message, "text", None)
            or getattr(reply_message, "caption", None)
            or ""
        )
        result["replyMessage"] = {
            "name": reply_name,
            "text": reply_text,
            "entities": serialize_entities(
                getattr(reply_message, "entities", None)
                or getattr(reply_message, "caption_entities", None)
            ),
            "chatId": int(chat_id),
            "from": reply_from,
        }
    return result


def build_history_message(item: dict[str, Any], *, chat_id: int) -> dict[str, Any]:
    """Convert one retained group-history row into a QuotLy message."""
    user_id = int(item.get("user_id") or 0)
    return {
        "chatId": user_id or int(chat_id),
        "from": {"id": user_id, "name": str(item.get("name") or "Unknown user"), "photo": {}},
        "avatar": False,
        "text": str(item.get("text") or ""),
        "entities": [],
    }
