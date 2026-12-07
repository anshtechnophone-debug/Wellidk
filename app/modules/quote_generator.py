"""QuotLy-style group quote stickers for XYRON."""

from __future__ import annotations

import io
import logging
import os
import re
import unicodedata

from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps
from sqlalchemy import select
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.modules.quote_features import quote_delete_command, quote_keyboard, save_group_quote, save_quote_sticker
from app.services.activity_log import ActivityEvent
from app.database.models import GlobalUser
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
    # Telegram custom emoji object markers have no standalone glyph in Pillow.
    value = str(value or "").replace("\ufffc", "").replace("\ufffd", "")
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
    reply_preview: tuple[str, str] | None = None,
    author_badge: str | None = None,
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

    # Reply context is a compact nested card, not a plain-text prefix.
    preview_layout = None
    preview_height = 0
    if reply_preview:
        preview_author, preview_text = reply_preview
        preview_author = _plain_unicode(preview_author)[:36] or "Previous message"
        preview_text = _plain_unicode(preview_text) or "[Message]"
        preview_author_font = font_for_text(preview_author, max(13, int(16 * scale)), True)
        preview_text_font = font_for_text(preview_text, max(14, int(19 * scale)))
        all_preview_lines = _wrap(probe, preview_text, preview_text_font, text_width - 22)
        preview_lines = all_preview_lines[:2]
        if len(all_preview_lines) > 2:
            preview_lines[-1] = preview_lines[-1].rstrip(" .") + "…"
        preview_line_height = preview_text_font.size + 4
        preview_height = 12 + preview_author_font.size + 3 + len(preview_lines) * preview_line_height + 10
        preview_layout = (preview_author, preview_lines, preview_author_font, preview_text_font, preview_line_height)

    bubble_height = max(
        88,
        13 + name_height + (preview_height + 9 if preview_layout else 0) + 5
        + len(lines) * line_height + 13 + media_height + media_gap,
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
    if author_badge:
        badge_text = _plain_unicode(author_badge)[:12]
        badge_font = font_for_text(badge_text, max(11, int(13 * scale)), True)
        name_width = probe.textbbox((0, 0), author[:42], font=name_font)[2]
        badge_width = probe.textbbox((0, 0), badge_text, font=badge_font)[2] + 18
        badge_left = min(text_left + name_width + 10, bubble_right - badge_width - 15)
        badge_top = cursor_y + max(0, (name_height - badge_font.size - 8) // 2)
        draw.rounded_rectangle(
            (badge_left, badge_top, badge_left + badge_width, badge_top + badge_font.size + 8),
            radius=10, fill=tuple(accent) + (52,), outline=tuple(accent) + (220,), width=1,
        )
        _draw_rich_text(image, (badge_left + 9, badge_top + 3), badge_text,
                        badge_font, tuple(accent) + (255,))
    cursor_y += name_height + 7

    if preview_layout:
        preview_author, preview_lines, preview_author_font, preview_text_font, preview_line_height = preview_layout
        preview_top = cursor_y
        preview_bottom = preview_top + preview_height
        draw.rounded_rectangle(
            (text_left, preview_top, bubble_right - 17, preview_bottom),
            radius=13,
            fill=tuple(min(255, int(channel * 0.78 + 255 * 0.10)) for channel in bubble_color) + (255,),
            outline=tuple(min(255, int(channel * 0.82 + 255 * 0.10)) for channel in accent) + (220,),
            width=1,
        )
        draw.rounded_rectangle(
            (text_left, preview_top + 8, text_left + 4, preview_bottom - 8),
            radius=3, fill=tuple(min(255, int(channel * 0.72 + 255 * 0.28)) for channel in accent) + (255,),
        )
        _draw_rich_text(image, (text_left + 16, preview_top + 9), preview_author,
                        preview_author_font, tuple(accent) + (255,))
        preview_text_y = preview_top + 9 + preview_author_font.size + 5
        for preview_line in preview_lines:
            _draw_rich_text(image, (text_left + 16, preview_text_y), preview_line,
                            preview_text_font, (224, 222, 231, 255))
            preview_text_y += preview_line_height
        cursor_y = preview_bottom + 9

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
        ring_size = avatar.width + 6
        ring = Image.new("RGBA", (ring_size, ring_size), (0, 0, 0, 0))
        ImageDraw.Draw(ring).ellipse((0, 0, ring_size - 1, ring_size - 1), fill=(238, 224, 245, 255))
        avatar_x = 2
        avatar_y = top + (bubble_height - ring_size) // 2
        image.alpha_composite(ring, (avatar_x, avatar_y))
        image.alpha_composite(avatar, (avatar_x + 3, avatar_y + 3))

    output = io.BytesIO()
    extension = "png" if image_format.upper() == "PNG" else "webp"
    output.name = f"xyron_quote.{extension}"
    if extension == "png":
        image.save(output, format="PNG", optimize=True)
    else:
        image.save(output, format="WEBP", lossless=True, method=6)
    output.seek(0)
    return output



def _render_multi_sticker(
    messages: list[dict[str, object]],
    avatar_data,
    theme_index: int,
    *,
    background_color: str | None = None,
    image_format: str = "WEBP",
) -> io.BytesIO:
    """Render a recent-message quote as separate readable message rows."""
    theme_index %= len(ACCENTS)
    accent, bubble_color = ACCENTS[theme_index], BUBBLES[theme_index]
    if background_color:
        try:
            bubble_color = ImageColor.getrgb(background_color)[:3]
        except (ValueError, TypeError):
            pass

    items = messages[:10]
    count = len(items)
    avatar = _avatar(avatar_data, size=54)

    left, right = 68, WIDTH - 8
    top = 8
    row_top = top + 54
    row_gap = 6
    compact = count >= 7
    name_size = 13 if compact else 15
    body_size = 16 if compact else 19
    row_height = max(36, min(82, (430 - row_gap * max(0, count - 1)) // max(1, count)))
    bottom = min(504, row_top + count * row_height + row_gap * max(0, count - 1) + 14)
    image = Image.new("RGBA", (WIDTH, bottom + 8), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (left, top, right, bottom), radius=27,
        fill=tuple(bubble_color) + (255,),
        outline=(116, 94, 124, 230), width=2,
    )
    draw.polygon(
        [(left + 5, bottom - 36), (left - 12, bottom - 13),
         (left + 25, bottom - 18)],
        fill=tuple(bubble_color) + (255,),
    )

    title_font = font_for_text(f"{count} messages", 19, True)
    draw.rounded_rectangle(
        (left + 18, top + 13, left + 18 + 122, top + 42),
        radius=12, fill=tuple(min(255, int(channel * 0.65 + 255 * 0.12)) for channel in accent) + (255,),
    )
    _draw_rich_text(image, (left + 28, top + 18), f"{count} messages", title_font, (255, 235, 211, 255))

    name_font = font_for_text("XYRON", name_size, True)
    body_font = font_for_text("Message preview", body_size)
    body_line_height = body_font.size + 2

    for index, item in enumerate(items):
        y = row_top + index * (row_height + row_gap)
        row_bottom = min(bottom - 8, y + row_height)
        row_fill = tuple(min(255, int(channel * 0.72 + 255 * 0.10)) for channel in bubble_color)
        draw.rounded_rectangle(
            (left + 16, y, right - 16, row_bottom),
            radius=12, fill=row_fill + (255,),
        )
        draw.rounded_rectangle(
            (left + 16, y + 7, left + 20, max(y + 9, row_bottom - 7)),
            radius=2, fill=tuple(accent) + (255,),
        )
        name = _plain_unicode(str(item.get("name") or "Unknown user"))[:34]
        text_value = _plain_unicode(str(item.get("text") or "[Message]"))
        _draw_rich_text(image, (left + 29, y + 4), name, name_font, tuple(accent) + (255,))

        body_y = y + 5 + name_font.size
        text_width = right - (left + 29) - 18
        lines = _wrap(draw, text_value, body_font, text_width)
        max_lines = 1 if compact else 2
        lines = lines[:max_lines]
        if len(_wrap(draw, text_value, body_font, text_width)) > max_lines and lines:
            last = lines[-1]
            while last and draw.textbbox((0, 0), last + "…", font=body_font)[2] > text_width:
                last = last[:-1]
            lines[-1] = last.rstrip() + "…"
        for line in lines:
            _draw_rich_text(image, (left + 29, body_y), line, body_font, (250, 248, 252, 255))
            body_y += body_line_height

    if avatar:
        # Keep the sender avatar outside the bubble with a clean gap and ring.
        avatar_x, avatar_y = 7, max(12, (image.height - 60) // 2)
        ring = Image.new("RGBA", (60, 60), (0, 0, 0, 0))
        ImageDraw.Draw(ring).ellipse((0, 0, 59, 59), fill=(238, 224, 245, 255))
        image.alpha_composite(ring, (avatar_x, avatar_y))
        image.alpha_composite(avatar, (avatar_x + 3, avatar_y + 3))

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
    if getattr(message, "document", None):
        return f"[File: {message.document.file_name or 'document'}]"
    return "[Telegram message]"


def _forwarded_author(message):
    origin = getattr(message, "forward_origin", None)
    return (
        getattr(origin, "sender_user", None)
        or getattr(message, "forward_from", None)
        or getattr(message, "from_user", None)
    )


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
        if not text:
            text = f"[{details.get('media_type') or 'message'}]"
        result.append({"name": name, "text": text, "user_id": row.actor_id})
    return result


async def _history_message(context, chat_id: int, message_id: int):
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
            details = {}
        sender = await session.get(GlobalUser, row.actor_id) if row.actor_id else None
    text = str(details.get("text_or_caption") or "").strip()
    if not text:
        text = f"[{details.get('media_type') or 'message'}]"
    name = " ".join(part for part in (
        getattr(sender, "first_name", "") if sender else "",
        getattr(sender, "last_name", "") if sender else "",
    ) if part) or "Previous message"
    return name, text


async def _user_role_badge(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> str | None:
    """Return a short visible group role label without exposing usernames."""
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        status = str(getattr(member, "status", "")).casefold()
        if status in {"creator", "owner"}:
            return "owner"
        if status in {"administrator", "admin"}:
            return "admin"
    except TelegramError:
        logger.debug("Could not resolve quote author role for user_id=%s", user_id, exc_info=True)
    return None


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
    image_format = "WEBP"
    format_explicit = False
    rate_requested = False
    scale = 1.0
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
        elif lower in {"i", "img", "p", "png"}:
            image_format = "PNG"
            format_explicit = True
        elif lower == "rate":
            rate_requested = True
        elif lower in {"rp", "pr"}:
            include_reply = True
            image_format = "PNG"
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
        image_format = "PNG"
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

    user = _forwarded_author(source) if forwarded_directly else source.from_user
    if not user:
        await command_message.reply_text("I can only quote messages with a visible Telegram sender.")
        return

    quote_text = _message_quote_text(source)
    author_name = user.full_name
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
        else:
            await command_message.reply_text("I couldn't find enough recent messages for that range. XYRON keeps this history for 24 hours.")
            return

    # Resolve the replied-to message into a separate nested preview card.
    reply_preview = None
    parent = getattr(source, "reply_to_message", None)
    if parent is None and include_reply:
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
                        reply_preview = await _history_message(
                            context, command_message.chat_id, int(parent_id)
                        )
        except (TypeError, ValueError):
            logger.debug("Could not resolve quote parent from history", exc_info=True)
    elif parent is not None and include_reply:
        parent_user = getattr(parent, "from_user", None)
        reply_preview = (
            getattr(parent_user, "full_name", "Previous message"),
            _message_quote_text(parent),
        )

    if bool(group_settings.get("partial_mode", False)) and len(quote_text) > 320:
        quote_text = quote_text[:317].rstrip() + "…"
    avatar_data = await _user_avatar(context, user.id)
    author_badge = None
    if count == 1 and command_message.chat.type in {"group", "supergroup"}:
        author_badge = await _user_role_badge(context, command_message.chat_id, user.id)
    media_data = None
    if include_media and not text_only:
        media_data = await _download_quote_media(context, source)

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
            username=user.username,
            quote_text=quote_text,
        )
        if ratings_enabled:
            reply_markup = quote_keyboard(quote_id)

    try:
        theme_index = {"classic": 0, "minimal": 1, "bold": 2}.get(str(group_settings.get("emoji_style", "classic")), 0)
        if count > 1:
            # Multi-message mode gets a dedicated stacked layout; do not flatten
            # every sender and message into one string or attach one reply preview.
            sticker = _render_multi_sticker(
                messages,
                avatar_data,
                theme_index,
                background_color=background_color,
                image_format=image_format,
            )
        else:
            sticker = _render_sticker(
                quote_text,
                author_name,
                user.username,
                avatar_data,
                theme_index,
                background_color=background_color,
                media_data=media_data,
                crop=crop_media,
                scale=scale,
                image_format=image_format,
                reply_preview=reply_preview,
                author_badge=author_badge,
            )
        if image_format == "PNG":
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
    except (OSError, TelegramError):
        logger.exception("Quote sticker generation failed")
        await command_message.reply_text("I couldn't generate that quote. Please try again.")
