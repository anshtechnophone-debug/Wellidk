"""QuotLy-style group quote stickers for XYRON."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import unicodedata
from types import SimpleNamespace

from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps
from sqlalchemy import select
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.modules.quote_features import quote_delete_command, quote_keyboard, save_group_quote, save_quote_sticker
from app.modules.quote_api_client import render_quotly
from app.modules.quote_api_payload import build_history_message, build_quote_message
from app.services.activity_log import ActivityEvent
from app.database.models import GlobalUser, KnownUser
from app.modules.quote_settings import get_quote_settings
from app.services.image_fonts import font_for_text

logger = logging.getLogger(__name__)
WIDTH = 512
ACCENTS = ((244, 177, 104), (143, 176, 255), (120, 220, 174))
BUBBLES = ((49, 38, 55), (37, 46, 66), (32, 54, 51))
EMOJI_FONT_PATHS = (
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/truetype/noto/NotoEmoji-Regular.ttf",
)


def _plain_unicode(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip()


def _font(size: int, bold: bool = False):
    return font_for_text("XYRON", size, bold)


def _emoji_font():
    for path in EMOJI_FONT_PATHS:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=109)
            except OSError:
                continue
    return None


def _is_emoji_char(char: str) -> bool:
    cp = ord(char)
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27FF
        or 0x2300 <= cp <= 0x23FF
        or cp in (0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139)
    )


def _clusters(text: str):
    result = []
    current = ""
    join_next = False
    regional_count = 0
    for char in text:
        cp = ord(char)
        is_modifier = 0xFE00 <= cp <= 0xFE0F or 0x1F3FB <= cp <= 0x1F3FF or cp == 0x20E3
        is_regional = 0x1F1E6 <= cp <= 0x1F1FF
        if not current:
            current = char
        elif is_modifier or join_next or char == "\u200d" or (is_regional and regional_count == 1):
            current += char
        else:
            result.append(current)
            current = char
        join_next = char == "\u200d"
        regional_count = regional_count + 1 if is_regional else 0
    if current:
        result.append(current)
    return result


def _draw_rich_text(image: Image.Image, xy: tuple[int, int], text: str, font, fill):
    """Draw normal text with color emoji glyphs when Noto Color Emoji is installed."""
    draw = ImageDraw.Draw(image)
    emoji_font = _emoji_font()
    x, y = xy
    for cluster in _clusters(text):
        if emoji_font and any(_is_emoji_char(ch) for ch in cluster):
            try:
                temp = Image.new("RGBA", (140, 140), (0, 0, 0, 0))
                ImageDraw.Draw(temp).text((8, 0), cluster, font=emoji_font, embedded_color=True)
                bbox = temp.getbbox()
                if bbox:
                    glyph = temp.crop(bbox)
                    target_h = max(20, int(font.size * 1.08))
                    target_w = max(18, int(glyph.width * target_h / max(1, glyph.height)))
                    glyph = glyph.resize((target_w, target_h), Image.Resampling.LANCZOS)
                    image.alpha_composite(glyph, (int(x), int(y + (font.size - target_h) // 2)))
                    x += target_w + 2
                    continue
            except (OSError, ValueError, TypeError):
                pass
        draw.text((int(x), y), cluster, font=font, fill=fill)
        try:
            x += draw.textlength(cluster, font=font)
        except AttributeError:
            x += font.getlength(cluster)
    return x


def _wrap(draw, text: str, font, width: int) -> list[str]:
    lines = []
    for paragraph in text.splitlines() or [""]:
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            if draw.textbbox((0, 0), candidate, font=font)[2] <= width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
    return lines


def _avatar(data: bytes | bytearray | None, size: int = 50):
    if not data:
        return None
    try:
        avatar = ImageOps.fit(Image.open(io.BytesIO(data)).convert("RGBA"), (size, size))
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
        avatar.putalpha(mask)
        return avatar
    except (OSError, ValueError):
        return None


async def _user_avatar(context: ContextTypes.DEFAULT_TYPE, user_id: int):
    try:
        photos = await context.bot.get_user_profile_photos(user_id, limit=1)
        if photos.total_count and photos.photos:
            file = await context.bot.get_file(photos.photos[0][-1].file_id)
            return await file.download_as_bytearray()
    except TelegramError:
        logger.debug("Could not fetch quote avatar for user_id=%s", user_id, exc_info=True)
    return None


async def _user_avatar_file_id(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> str | None:
    """Return a Telegram file_id so the local QuotLy API fetches the avatar."""
    try:
        photos = await context.bot.get_user_profile_photos(user_id, limit=1)
        if photos.total_count and photos.photos:
            return photos.photos[0][-1].file_id
    except TelegramError:
        logger.debug("Could not resolve quote avatar file_id for user_id=%s", user_id, exc_info=True)
    return None


def _render_sticker(
    quote: str,
    author: str,
    username: str | None,
    avatar_data,
    theme_index: int,
    *,
    background_color: str | None = None,
    media_data: bytes | bytearray | None = None,
    crop: bool = False,
    scale: float = 1.0,
    image_format: str = "WEBP",
) -> io.BytesIO:
    theme_index %= len(ACCENTS)
    accent, bubble_color = ACCENTS[theme_index], BUBBLES[theme_index]
    if background_color:
        try:
            bubble_color = ImageColor.getrgb(background_color)[:3]
        except (ValueError, TypeError):
            pass

    scale = max(0.65, min(float(scale or 1.0), 1.5))
    quote = _plain_unicode(quote or "[Empty message]")
    author = _plain_unicode(author) or "Unknown user"
    avatar = _avatar(avatar_data)
    bubble_left, bubble_right = 58, WIDTH - 8
    text_left = bubble_left + 22
    text_width = bubble_right - text_left - 18
    name_font = font_for_text(author, max(16, int(22 * scale)), True)
    message_font = font_for_text(quote, max(18, int(31 * scale)))
    probe = ImageDraw.Draw(Image.new("RGBA", (WIDTH, 700), (0, 0, 0, 0)))
    lines = _wrap(probe, quote, message_font, text_width)
    while len(lines) > 5 and message_font.size > 20:
        message_font = font_for_text(quote, message_font.size - 2)
        lines = _wrap(probe, quote, message_font, text_width)
    if len(lines) > 5:
        lines = lines[:5]
        lines[-1] = lines[-1].rstrip(" .") + "…"

    media_image = None
    media_height = 0
    if media_data:
        try:
            media_image = Image.open(io.BytesIO(media_data)).convert("RGBA")
            media_height = 174
        except (OSError, ValueError):
            media_image = None

    name_bbox = probe.textbbox((0, 0), author[:42], font=name_font)
    name_height = name_bbox[3] - name_bbox[1]
    line_height = message_font.size + 7
    media_gap = 10 if media_image else 0
    bubble_height = max(
        88,
        13 + name_height + 5 + len(lines) * line_height + 13
        + media_height + media_gap,
    )
    bubble_height = min(430, bubble_height)
    image = Image.new("RGBA", (WIDTH, bubble_height + 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    top, bottom = 8, 8 + bubble_height
    draw.rounded_rectangle(
        (bubble_left, top, bubble_right, bottom),
        radius=29,
        fill=tuple(bubble_color) + (255,),
        outline=(91, 73, 91, 210),
        width=2,
    )
    draw.polygon(
        [(bubble_left + 5, bottom - 37), (bubble_left - 14, bottom - 13),
         (bubble_left + 25, bottom - 17)],
        fill=tuple(bubble_color) + (255,),
    )

    cursor_y = top + 13
    _draw_rich_text(image, (text_left, cursor_y), author[:42], name_font, tuple(accent) + (255,))
    cursor_y += name_height + 5

    if media_image:
        media_width = text_width
        media_box_height = 174
        if crop:
            media_image = ImageOps.fit(media_image, (media_width, media_box_height), method=Image.Resampling.LANCZOS)
        else:
            media_image.thumbnail((media_width, media_box_height), Image.Resampling.LANCZOS)
        media_x = text_left + (media_width - media_image.width) // 2
        image.alpha_composite(media_image, (media_x, cursor_y))
        cursor_y += media_box_height + media_gap

    for line in lines:
        _draw_rich_text(image, (text_left, cursor_y), line, message_font, (248, 247, 250, 255))
        cursor_y += line_height

    if avatar:
        image.alpha_composite(avatar, (2, top + (bubble_height - avatar.height) // 2))

    output = io.BytesIO()
    extension = "png" if image_format.upper() == "PNG" else "webp"
    output.name = f"xyron_quote.{extension}"
    if extension == "png":
        image.save(output, format="PNG", optimize=True)
    else:
        image.save(output, format="WEBP", lossless=True, method=6)
    output.seek(0)
    return output


def _message_quote_text(message) -> str:
    text = (getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()
    if text:
        return text
    if getattr(message, "photo", None):
        return "[Photo]"
    if getattr(message, "video", None):
        return "[Video]"
    if getattr(message, "animation", None):
        return "[GIF]"
    if getattr(message, "sticker", None):
        return "[Sticker]"
    if getattr(message, "voice", None):
        return "[Voice message]"
    if getattr(message, "video_note", None):
        return "[Video message]"
    if getattr(message, "audio", None):
        return f"[Audio: {getattr(message.audio, 'title', None) or 'audio'}]"
    if getattr(message, "document", None):
        return f"[File: {message.document.file_name or 'document'}]"
    poll = getattr(message, "poll", None)
    if poll:
        return f"📊 {poll.question}"
    dice = getattr(message, "dice", None)
    if dice:
        return str(dice.emoji)
    venue = getattr(message, "venue", None)
    if venue:
        return f"📍 {venue.title} — {venue.address}"
    location = getattr(message, "location", None)
    if location:
        return f"📍 {location.latitude:.5f}, {location.longitude:.5f}"
    contact = getattr(message, "contact", None)
    if contact:
        name = " ".join(part for part in (contact.first_name, contact.last_name) if part)
        return f"👤 {name or 'Contact'} · {contact.phone_number}"
    game = getattr(message, "game", None)
    if game:
        return f"🎮 {game.title}"
    return "[Telegram message]"


async def _resolve_quote_sender(context, message, chat_id: int, chat_type: str):
    """Mirror QuotLy: attribute group forwards to their origin only if it is a member."""
    origin = getattr(message, "forward_origin", None)
    raw_type = getattr(origin, "type", "")
    origin_type = str(getattr(raw_type, "value", raw_type))
    origin_user = (
        getattr(origin, "sender_user", None)
        or getattr(message, "forward_from", None)
    )
    origin_chat = (
        getattr(origin, "chat", None)
        or getattr(origin, "sender_chat", None)
        or getattr(message, "forward_from_chat", None)
    )
    hidden_name = (
        getattr(origin, "sender_user_name", None)
        or getattr(message, "forward_sender_name", None)
    )

    if origin_type in {"chat", "channel"} or (
        origin is None and getattr(message, "forward_from_chat", None)
    ):
        return origin_chat, False
    if origin_user is not None:
        if chat_type == "private":
            return origin_user, False
        sessions = context.application.bot_data.get("sessions")
        if sessions is not None:
            async with sessions() as session:
                member = await session.get(KnownUser, (int(chat_id), int(origin_user.id)))
            if member is not None:
                return origin_user, False
        return getattr(message, "sender_chat", None) or getattr(message, "from_user", None) or origin_user, True
    if hidden_name:
        if chat_type == "private":
            return SimpleNamespace(id=0, full_name=str(hidden_name), username=None), False
        return getattr(message, "sender_chat", None) or getattr(message, "from_user", None), True
    return getattr(message, "sender_chat", None) or getattr(message, "from_user", None), False


async def _resolve_hidden_forward_user(context, message):
    """Resolve a hidden forward only when the display-name match is unique."""
    origin = getattr(message, "forward_origin", None)
    hidden_name = (
        getattr(origin, "sender_user_name", None)
        or getattr(message, "forward_sender_name", None)
    )
    if not hidden_name:
        return None
    parts = " ".join(str(hidden_name).split()).split(" ", 1)
    first_name = parts[0]
    last_name = parts[1] if len(parts) > 1 else None
    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        return None
    async with sessions() as session:
        matches = (await session.scalars(
            select(GlobalUser).where(
                GlobalUser.first_name == first_name,
                GlobalUser.last_name == (last_name or ""),
            ).limit(2)
        )).all()
    if len(matches) != 1:
        return None
    match = matches[0]
    return SimpleNamespace(
        id=match.user_id,
        full_name=" ".join(part for part in (match.first_name, match.last_name) if part),
        username=None,
    )


async def _attach_history_avatars(context, messages):
    """Resolve profile photos concurrently but cap Bot API calls per quote."""
    semaphore = asyncio.Semaphore(3)

    async def attach(item):
        user_id = int(item.get("from", {}).get("id") or 0)
        if user_id <= 0:
            return
        async with semaphore:
            photo_id = await _user_avatar_file_id(context, user_id)
        if photo_id:
            item["from"]["photo"] = {"big_file_id": photo_id}
            item["avatar"] = True

    await asyncio.gather(*(attach(item) for item in messages))


async def _recent_album_items(context, chat_id: int, media_group_id: str):
    """Recover album siblings captured by the activity collector."""
    sessions = context.application.bot_data.get("sessions")
    if sessions is None or not media_group_id:
        return []
    async with sessions() as session:
        rows = (await session.scalars(
            select(ActivityEvent)
            .where(
                ActivityEvent.chat_id == chat_id,
                ActivityEvent.event_type == "message",
            )
            .order_by(ActivityEvent.message_id.desc())
            .limit(50)
        )).all()
    items = []
    for row in rows:
        try:
            details = __import__("json").loads(row.details or "{}")
        except (TypeError, ValueError):
            continue
        if str(details.get("media_group_id") or "") != str(media_group_id):
            continue
        file_id = details.get("media_file_id")
        kind = details.get("media_type")
        if not file_id or kind not in {"photo", "video", "animation"}:
            continue
        item = {"file_id": file_id, "type": kind}
        for field in ("media_width", "media_height", "media_duration"):
            if details.get(field) is not None:
                item[field.removeprefix("media_")] = details[field]
        items.append((row.message_id or 0, item))
    items.sort(key=lambda pair: pair[0])
    return [item for _, item in items[:10]]


async def _download_quote_media(context, message):
    photo = getattr(message, "photo", None)
    if photo:
        try:
            file = await context.bot.get_file(photo[-1].file_id)
            return await file.download_as_bytearray()
        except TelegramError:
            logger.debug("Could not download quote photo", exc_info=True)
    video = getattr(message, "video", None)
    thumbnail = getattr(video, "thumbnail", None) if video else None
    if thumbnail:
        try:
            file = await context.bot.get_file(thumbnail.file_id)
            return await file.download_as_bytearray()
        except TelegramError:
            logger.debug("Could not download quote video thumbnail", exc_info=True)
    return None


async def _recent_group_messages(context, chat_id: int, anchor_id: int, count: int):
    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        return []
    async with sessions() as session:
        rows = (await session.scalars(
            select(ActivityEvent)
            .where(
                ActivityEvent.chat_id == chat_id,
                ActivityEvent.event_type == "message",
                ActivityEvent.message_id <= anchor_id,
            )
            .order_by(ActivityEvent.message_id.desc())
            .limit(max(1, min(count, 10)))
        )).all()
        actor_ids = {row.actor_id for row in rows if row.actor_id}
        users = {}
        if actor_ids:
            users = {
                user.user_id: user
                for user in (await session.scalars(
                    select(GlobalUser).where(GlobalUser.user_id.in_(actor_ids))
                )).all()
            }

    result = []
    for row in reversed(rows):
        try:
            details = __import__("json").loads(row.details or "{}")
        except (TypeError, ValueError):
            details = {}
        user = users.get(row.actor_id)
        name = " ".join(
            part for part in (
                getattr(user, "first_name", "") if user else "",
                getattr(user, "last_name", "") if user else "",
            ) if part
        ) or f"User {row.actor_id or 'unknown'}"
        text = str(details.get("text_or_caption") or "").strip()
        media_file_id = details.get("media_file_id")
        render_text = text if text else ("" if media_file_id else f"[{details.get('media_type') or 'message'}]")
        result.append({
            "name": name,
            "text": text or f"[{details.get('media_type') or 'message'}]",
            "render_text": render_text,
            "entities": details.get("entities") or [],
            "user_id": row.actor_id,
            "media_type": details.get("media_type"),
            "media_file_id": media_file_id,
            "media_width": details.get("media_width"),
            "media_height": details.get("media_height"),
            "media_duration": details.get("media_duration"),
            "media_file_name": details.get("media_file_name"),
            "media_file_size": details.get("media_file_size"),
            "media_title": details.get("media_title"),
            "media_performer": details.get("media_performer"),
            "is_animated": details.get("media_is_animated", False),
            "is_video": details.get("media_is_video", False),
        })
    return result


async def _history_message_text(context, chat_id: int, message_id: int):
    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        return None
    async with sessions() as session:
        row = await session.scalar(select(ActivityEvent).where(
            ActivityEvent.chat_id == chat_id,
            ActivityEvent.message_id == message_id,
            ActivityEvent.event_type == "message",
        ).order_by(ActivityEvent.id.desc()))
    if not row:
        return None
    try:
        details = __import__("json").loads(row.details or "{}")
    except (TypeError, ValueError):
        return None
    return str(details.get("text_or_caption") or "").strip() or None


async def quote_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    command_message = update.effective_message
    if not command_message:
        return

    raw_text = command_message.text or command_message.caption or ""
    raw_command = raw_text.split(maxsplit=1)[0].split("@")[0].lstrip("/").casefold() if raw_text.strip() else ""
    if raw_command == "d":
        await quote_delete_command(update, context)
        return

    args = [str(item).strip() for item in (context.args or []) if str(item).strip()]
    if raw_command == "q" and args and args[0].casefold() in {"delete", "list"}:
        await quote_delete_command(update, context)
        return
    count = 1
    background_color = None
    include_media = False
    crop_media = False
    text_only = False
    include_reply = False
    image_format = "webp"
    output_type = "quote"
    format_explicit = False
    rate_requested = False
    resolve_hidden_forward = False
    scale = 2.0
    for token in args:
        lower = token.casefold()
        if lower in {"m", "media"}:
            include_media = True
        elif lower in {"c", "crop"}:
            crop_media = True
            include_media = True
        elif lower in {"t", "text"}:
            text_only = True
        elif lower in {"r", "reply"}:
            include_reply = True
        elif lower in {"i", "img", "image"}:
            output_type = "image"
            format_explicit = True
        elif lower in {"p", "png"}:
            image_format = "png"
            format_explicit = True
        elif lower in {"s", "stories"}:
            output_type = "stories"
            format_explicit = True
        elif lower in {"h", "hidden"}:
            resolve_hidden_forward = True
        elif lower == "rate":
            rate_requested = True
        elif lower in {"rp", "pr"}:
            include_reply = True
            image_format = "png"
            format_explicit = True
        elif lower.startswith("s") and len(lower) > 1:
            try:
                scale = float(lower[1:])
            except ValueError:
                pass
        elif lower == "random":
            import random as _random
            background_color = _random.choice(["#34233f", "#263b5b", "#285044", "#5a303d", "#3d3d3d"])
        elif re.fullmatch(r"-?\d+", token) and count == 1:
            count = max(1, min(abs(int(token)), 10))
        else:
            try:
                ImageColor.getrgb(token)
                background_color = token
            except (ValueError, TypeError):
                logger.debug("Ignoring unrecognized quote option: %s", token)

    sessions = context.application.bot_data.get("sessions")
    group_settings = await get_quote_settings(sessions, command_message.chat_id) if command_message.chat.type in {"group", "supergroup"} else {}
    if background_color is None:
        background_color = group_settings.get("background_color")
        if background_color == "random":
            import random as _random
            background_color = _random.choice(["#34233f", "#263b5b", "#285044", "#5a303d", "#3d3d3d"])
    include_media = include_media or bool(group_settings.get("media_default", False))
    if not format_explicit and group_settings.get("image_format") == "png":
        image_format = "png"
    include_reply = include_reply or bool(group_settings.get("show_reply", True))
    if rate_requested and not bool(group_settings.get("ratings_enabled", True)):
        await command_message.reply_text("Quote ratings are disabled by this group's admins.")
        return

    source = command_message.reply_to_message
    forwarded_directly = source is None and (
        getattr(command_message, "forward_origin", None)
        or getattr(command_message, "forward_from", None)
    )
    if source is None and forwarded_directly:
        source = command_message
    if source is None:
        await command_message.reply_text("Reply to a message with /q, or forward a message to me in private chat.")
        return

    user, include_forward = await _resolve_quote_sender(
        context, source, command_message.chat_id, command_message.chat.type
    )
    resolved_forward_user = (
        await _resolve_hidden_forward_user(context, source)
        if resolve_hidden_forward else None
    )
    if command_message.chat.type == "private" and resolved_forward_user is not None:
        user = resolved_forward_user
    if not user:
        await command_message.reply_text("I can only quote messages with a visible Telegram sender.")
        return

    quote_text = _message_quote_text(source)
    author_name = (
        getattr(user, "full_name", None)
        or getattr(user, "title", None)
        or getattr(getattr(source, "forward_origin", None), "sender_user_name", None)
        or "Unknown user"
    )
    render_messages = None
    if count > 1:
        if command_message.chat.type not in {"group", "supergroup"}:
            await command_message.reply_text("Multi-message quotes work in groups where XYRON has recent message history.")
            return
        messages = await _recent_group_messages(
            context, command_message.chat_id, source.message_id, count
        )
        if messages:
            quote_text = "\n\n".join(f"{item['name']}: {item['text']}" for item in messages)
            author_name = f"{len(messages)} messages"
            render_messages = [
                build_history_message(
                    item,
                    chat_id=command_message.chat_id,
                    include_media=include_media and not text_only,
                    crop_media=crop_media,
                )
                for item in messages
            ]
        else:
            await command_message.reply_text("I couldn't find enough recent messages for that range. XYRON keeps this history for 24 hours.")
            return

    # Include the parent message by default whenever the quoted message is itself a reply.
    parent = getattr(source, "reply_to_message", None)
    reply_preview_message = parent if include_reply else None
    if parent is None and (include_reply or getattr(source, "reply_to_message", None)):
        try:
            sessions = context.application.bot_data.get("sessions")
            if sessions is not None:
                async with sessions() as session:
                    event = await session.scalar(select(ActivityEvent).where(
                        ActivityEvent.chat_id == command_message.chat_id,
                        ActivityEvent.message_id == source.message_id,
                        ActivityEvent.event_type == "message",
                    ).order_by(ActivityEvent.id.desc()))
                if event:
                    import json
                    details = json.loads(event.details or "{}")
                    parent_id = details.get("reply_to_message_id")
                    if parent_id:
                        parent_text = await _history_message_text(context, command_message.chat_id, int(parent_id))
                        if parent_text:
                            quote_text = f"↳ Replying to: {parent_text}\n\n{quote_text}"
        except (TypeError, ValueError):
            logger.debug("Could not resolve quote parent from history", exc_info=True)
    elif parent is not None and include_reply:
        # Render the parent as a dedicated Telegram-style reply preview.
        reply_preview_message = parent

    if bool(group_settings.get("partial_mode", False)) and len(quote_text) > 320:
        quote_text = quote_text[:317].rstrip() + "…"
    if render_messages is None:
        avatar_file_id = await _user_avatar_file_id(context, user.id) if user.id > 0 else None
        source_text = (getattr(source, "text", None) or getattr(source, "caption", None) or "").strip()
        source_has_media = any(getattr(source, field, None) for field in (
            "photo", "video", "animation", "sticker", "voice", "video_note", "audio", "document"
        ))
        media_for_api = (include_media and not text_only) or (source_has_media and not source_text)
        api_text = source_text if media_for_api else quote_text
        album = []
        media_group_id = getattr(source, "media_group_id", None)
        if media_for_api and media_group_id:
            album = await _recent_album_items(context, command_message.chat_id, media_group_id)
        sender_colors = {
            key: value
            for key, value in {
                "accentColorId": getattr(user, "accent_color_id", None),
                "backgroundEmojiId": getattr(user, "background_custom_emoji_id", None),
            }.items()
            if value is not None
        }
        emoji_status = getattr(user, "emoji_status_custom_emoji_id", None)
        if not emoji_status:
            status = getattr(user, "emoji_status", None)
            emoji_status = getattr(status, "custom_emoji_id", None)
        render_messages = [build_quote_message(
            user_id=user.id,
            display_name=author_name,
            chat_id=command_message.chat_id,
            text=api_text,
            entities=(getattr(source, "entities", None) or getattr(source, "caption_entities", None)),
            avatar_file_id=avatar_file_id,
            source_message=source,
            include_media=media_for_api,
            crop_media=crop_media,
            reply_message=reply_preview_message,
            album=album,
            include_forward=include_forward,
            resolved_forward_user=resolved_forward_user,
            sender_colors=sender_colors,
            emoji_status=emoji_status,
        )]
    elif count > 1:
        await _attach_history_avatars(context, render_messages)

    reply_markup = None
    quote_id = None
    quote_private = bool(group_settings.get("privacy_enabled", False))
    ratings_enabled = bool(group_settings.get("ratings_enabled", True))
    if command_message.chat.type in {"group", "supergroup"} and sessions and not quote_private:
        quote_id = await save_group_quote(
            sessions,
            chat_id=command_message.chat_id,
            source_message_id=source.message_id,
            author_id=user.id,
            author_name=author_name,
            username=getattr(user, "username", None),
            quote_text=quote_text,
        )
        if ratings_enabled:
            reply_markup = quote_keyboard(quote_id)

    try:
        emoji_brand = str(group_settings.get("emoji_brand", "apple"))
        sticker = await render_quotly(
            {
                "backgroundColor": background_color or "#292232",
                "width": 512,
                "scale": max(1.0, min(float(scale or 2.0), 6.0)),
                "emojiBrand": emoji_brand,
                "style": str(group_settings.get("quote_style", "glass")),
                "backdrop": str(group_settings.get("quote_backdrop", "doodle")),
                "messages": render_messages,
            },
            output_type=output_type,
            image_format=image_format,
        )
        if output_type != "quote" or image_format == "png":
            sent_message = await command_message.reply_photo(
                photo=sticker,
                reply_markup=reply_markup,
                read_timeout=30,
                write_timeout=30,
                connect_timeout=15,
                pool_timeout=15,
            )
        else:
            sent_message = await command_message.reply_sticker(
                sticker=sticker,
                reply_markup=reply_markup,
                read_timeout=30,
                write_timeout=30,
                connect_timeout=15,
                pool_timeout=15,
            )
        if quote_id is not None and sessions is not None:
            await save_quote_sticker(
                sessions,
                quote_id=quote_id,
                chat_id=command_message.chat_id,
                message_id=sent_message.message_id,
            )
    except Exception:
        logger.exception("QuotLy quote generation failed")
        await command_message.reply_text("I couldn't generate that quote. Please try again.")
