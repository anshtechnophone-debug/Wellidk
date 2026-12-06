"""Build Telegram-compatible payloads for the upstream QuotLy renderer."""
from __future__ import annotations

from typing import Any


def _entity_value(entity: Any, field: str, default: Any = None) -> Any:
    if isinstance(entity, dict):
        return entity.get(field, default)
    return getattr(entity, field, default)


def _entity_type(entity: Any) -> str:
    value = _entity_value(entity, "type", "")
    return str(getattr(value, "value", value))


def serialize_entities(entities: Any) -> list[dict[str, Any]]:
    """Preserve Telegram's UTF-16 offsets while dropping identity metadata."""
    result: list[dict[str, Any]] = []
    for entity in entities or ():
        kind = _entity_type(entity)
        offset = _entity_value(entity, "offset")
        length = _entity_value(entity, "length")
        if not kind or offset is None or length is None:
            continue
        item: dict[str, Any] = {"type": kind, "offset": int(offset), "length": int(length)}
        for field in ("url", "language", "custom_emoji_id"):
            value = _entity_value(entity, field)
            if value:
                item[field] = value
        mentioned = _entity_value(entity, "user")
        if mentioned is not None:
            item["user"] = {
                "id": int(mentioned.id),
                "first_name": str(_entity_value(mentioned, "first_name", "") or ""),
                "last_name": str(_entity_value(mentioned, "last_name", "") or ""),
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
            if kind in {"video", "video_note"} or getattr(item, "is_video", False):
                media["is_video"] = True
            if kind == "animation" or getattr(item, "is_animated", False):
                media["is_animated"] = True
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


def _forward_fields(message: Any, resolved_user: Any = None) -> dict[str, Any]:
    origin = getattr(message, "forward_origin", None)
    name = ""
    origin_id = None
    kind = "hidden"

    if origin is not None:
        raw_type = getattr(origin, "type", "")
        origin_type = str(getattr(raw_type, "value", raw_type))
        # Telegram channel/chat forwards are attributed to that chat directly,
        # not decorated with a separate "Forwarded from" line.
        if origin_type in {"chat", "channel"}:
            return {}
        sender = getattr(origin, "sender_user", None)
        chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
        if sender is not None:
            name = getattr(sender, "full_name", None) or " ".join(
                part for part in (
                    getattr(sender, "first_name", ""),
                    getattr(sender, "last_name", ""),
                ) if part
            )
            origin_id = getattr(sender, "id", None)
            kind = "user"
        elif chat is not None:
            name = getattr(chat, "title", "") or ""
            origin_id = getattr(chat, "id", None)
            kind = "chat"
        else:
            name = getattr(origin, "sender_user_name", "") or ""
            kind = "hidden"
            if resolved_user is not None:
                name = getattr(resolved_user, "full_name", None) or name
                origin_id = getattr(resolved_user, "id", None)
                kind = "user"
    else:
        sender = getattr(message, "forward_from", None)
        chat = getattr(message, "forward_from_chat", None)
        if chat is not None:
            return {}
        name = (
            getattr(sender, "full_name", None)
            or getattr(chat, "title", None)
            or getattr(message, "forward_sender_name", None)
            or ""
        )
        origin_id = getattr(sender, "id", None) or getattr(chat, "id", None)
        kind = "user" if sender is not None else "chat" if chat is not None else "hidden"
        if sender is None and chat is None and resolved_user is not None:
            name = getattr(resolved_user, "full_name", None) or name
            origin_id = getattr(resolved_user, "id", None)
            kind = "user"

    if not name and not origin:
        return {}
    source = {"kind": kind}
    if origin_id is not None:
        source["id"] = int(origin_id)
    label = f"Forwarded from {name}" if name else "Forwarded message"
    return {"forward": {"label": label, "name": name or None, "from": source}}


def _reply_label(reply: Any) -> str:
    if getattr(reply, "photo", None):
        return "Photo"
    if getattr(reply, "sticker", None):
        return "Sticker"
    if getattr(reply, "animation", None):
        return "GIF"
    if getattr(reply, "video", None):
        return "Video"
    if getattr(reply, "video_note", None):
        return "Video message"
    if getattr(reply, "voice", None):
        return "Voice message"
    if getattr(reply, "audio", None):
        return "Audio"
    if getattr(reply, "document", None):
        return getattr(reply.document, "file_name", None) or "File"
    poll = getattr(reply, "poll", None)
    if poll:
        return f"📊 {poll.question}"
    dice = getattr(reply, "dice", None)
    if dice:
        return str(dice.emoji)
    venue = getattr(reply, "venue", None)
    if venue:
        return f"📍 {venue.title}"
    location = getattr(reply, "location", None)
    if location:
        return "📍 Location"
    contact = getattr(reply, "contact", None)
    if contact:
        return "👤 " + " ".join(
            part for part in (contact.first_name, contact.last_name) if part
        )
    return "Message"


def _reply_media(reply: Any) -> dict[str, Any] | None:
    for attr, kind in (("photo", "photo"), ("sticker", "sticker"),
                       ("animation", "animation"), ("video", "video"),
                       ("video_note", "video_note"), ("voice", "voice"),
                       ("audio", "audio"), ("document", "document")):
        value = getattr(reply, attr, None)
        if value:
            item = value[-1] if kind == "photo" else value
            file_id = getattr(item, "file_id", None)
            duration = getattr(item, "duration", None)
            media: dict[str, Any] = {"kind": kind}
            if file_id:
                media["fileId"] = file_id
            elif getattr(item, "thumbnail", None):
                media["fileId"] = item.thumbnail.file_id
            if duration is not None:
                media["duration"] = duration
            return media
    return None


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
    album: list[dict[str, Any]] | None = None,
    hide_sender: bool = False,
    include_forward: bool = True,
    resolved_forward_user: Any = None,
    sender_colors: dict[str, Any] | None = None,
    emoji_status: str | None = None,
) -> dict[str, Any]:
    """Build one message; usernames are never part of this schema."""
    sender: dict[str, Any] = {
        "id": int(user_id),
        "name": False if hide_sender else (display_name or "Unknown user"),
    }
    sender["photo"] = {"big_file_id": avatar_file_id} if avatar_file_id and not hide_sender else {}
    if sender_colors:
        if sender_colors.get("accentColorId") is not None:
            sender["accentColorId"] = int(sender_colors["accentColorId"])
        if sender_colors.get("backgroundEmojiId"):
            sender["backgroundEmojiId"] = str(sender_colors["backgroundEmojiId"])
    if emoji_status:
        sender["emoji_status"] = str(emoji_status)

    result: dict[str, Any] = {
        "chatId": int(chat_id),
        "from": sender,
        "avatar": bool(avatar_file_id and not hide_sender),
        "text": text or "",
        "entities": serialize_entities(entities),
    }
    if source_message is not None:
        result.update(media_fields(source_message, enabled=include_media, crop=crop_media))
        if include_forward:
            result.update(_forward_fields(source_message, resolved_forward_user))
        signature = getattr(source_message, "author_signature", None)
        if signature:
            result["senderTag"] = str(signature)
            result["senderTagRole"] = "member"
        if getattr(source_message, "has_media_spoiler", False):
            result["hasMediaSpoiler"] = True
        if getattr(source_message, "show_caption_above_media", False):
            result["captionAboveMedia"] = True
    if album and len(album) > 1:
        result.pop("media", None)
        result.pop("mediaType", None)
        result["album"] = album[:10]

    if reply_message is not None:
        reply_user = getattr(reply_message, "from_user", None)
        sender_chat = getattr(reply_message, "sender_chat", None)
        reply_origin = getattr(reply_message, "forward_origin", None)
        raw_reply_origin_type = getattr(reply_origin, "type", "")
        reply_origin_type = str(getattr(raw_reply_origin_type, "value", raw_reply_origin_type))
        reply_origin_user = (
            getattr(reply_origin, "sender_user", None)
            or getattr(reply_message, "forward_from", None)
        )
        reply_origin_chat = (
            getattr(reply_origin, "chat", None)
            or getattr(reply_origin, "sender_chat", None)
            or getattr(reply_message, "forward_from_chat", None)
        )
        hidden_reply_name = (
            getattr(reply_origin, "sender_user_name", None)
            or getattr(reply_message, "forward_sender_name", None)
        )
        if reply_origin_type in {"chat", "channel"} or (
            reply_origin is None and getattr(reply_message, "forward_from_chat", None)
        ):
            reply_author = reply_origin_chat or sender_chat
        elif reply_origin_user is not None:
            reply_author = reply_origin_user
        elif hidden_reply_name:
            reply_author = None
        else:
            reply_author = reply_user or sender_chat
        reply_name = (
            getattr(reply_author, "full_name", None)
            or getattr(reply_author, "title", None)
            or hidden_reply_name
            or "Unknown user"
        )
        reply_from: dict[str, Any] = {
            "id": int(getattr(reply_author, "id", 0) or 0),
            "name": reply_name,
            "photo": {},
        }
        accent_id = getattr(reply_author, "accent_color_id", None)
        background_emoji_id = getattr(reply_author, "background_custom_emoji_id", None)
        if accent_id is not None:
            reply_from["accentColorId"] = int(accent_id)
        if background_emoji_id:
            reply_from["backgroundEmojiId"] = str(background_emoji_id)
        reply_text = (
            getattr(reply_message, "text", None)
            or getattr(reply_message, "caption", None)
            or _reply_label(reply_message)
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
        media = _reply_media(reply_message)
        if media:
            result["replyMessage"]["media"] = media
    return result


def build_history_message(
    item: dict[str, Any],
    *,
    chat_id: int,
    include_media: bool = False,
    crop_media: bool = False,
) -> dict[str, Any]:
    """Convert one retained group-history row, including supported media IDs."""
    user_id = int(item.get("user_id") or 0)
    text = str(item.get("render_text", item.get("text") or ""))
    result: dict[str, Any] = {
        "chatId": user_id or int(chat_id),
        "from": {"id": user_id, "name": str(item.get("name") or "Unknown user"), "photo": {}},
        "avatar": False,
        "text": text,
        "entities": serialize_entities(item.get("entities")),
    }
    file_id = item.get("media_file_id")
    media_type = str(item.get("media_type") or "")
    # QuotLy keeps media-only messages even without the explicit media flag;
    # the media flag additionally retains media attached to captioned messages.
    if file_id and (include_media or not text):
        media: dict[str, Any] = {"file_id": str(file_id)}
        for key in ("width", "height", "duration"):
            value = item.get(f"media_{key}")
            if value is not None:
                media[key] = value
        result["media"] = media
        result["mediaType"] = media_type
        result["mediaCrop"] = bool(crop_media)
        if media_type in {"video", "video_note"}:
            media["is_video"] = True
        elif media_type == "animation":
            media["is_animated"] = True
        elif media_type == "sticker":
            if item.get("is_video"):
                media["is_video"] = True
            if item.get("is_animated"):
                media["is_animated"] = True
        if media_type == "document":
            result["document"] = {
                "file_name": item.get("media_file_name"),
                "file_size": item.get("media_file_size"),
            }
        elif media_type == "audio":
            result["audio"] = {
                "title": item.get("media_title"),
                "performer": item.get("media_performer"),
                "duration": item.get("media_duration"),
            }
        elif media_type == "voice":
            result.pop("mediaType", None)
            result["voice"] = {"duration": int(item.get("media_duration") or 0)}
    return result
