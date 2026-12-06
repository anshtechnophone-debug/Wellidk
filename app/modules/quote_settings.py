"""Persistent per-group QuotLy settings with categorized controls."""

from __future__ import annotations

from sqlalchemy import BigInteger, Boolean, String
from sqlalchemy.orm import Mapped, mapped_column
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.database.models import Base


class QuoteGroupSettings(Base):
    __tablename__ = "quote_group_settings"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    background_color: Mapped[str] = mapped_column(String(32), default="#34233f")
    media_default: Mapped[bool] = mapped_column(Boolean, default=False)
    show_reply: Mapped[bool] = mapped_column(Boolean, default=True)
    image_format: Mapped[str] = mapped_column(String(8), default="sticker")
    ratings_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    privacy_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    partial_mode: Mapped[bool] = mapped_column(Boolean, default=False)
    emoji_style: Mapped[str] = mapped_column(String(16), default="classic")
    quote_style: Mapped[str] = mapped_column(String(16), default="glass")
    quote_backdrop: Mapped[str] = mapped_column(String(16), default="doodle")
    emoji_brand: Mapped[str] = mapped_column(String(16), default="apple")


COLORS = ("#34233f", "#263b5b", "#285044", "#5a303d", "#3d3d3d", "random")
QUOTE_STYLES = ("glass", "classic")
BACKDROPS = ("doodle", "mesh", "aurora")
EMOJI_BRANDS = ("apple", "google", "twitter", "joypixels", "blob")
CATEGORIES = {
    "appearance": "🎨 Appearance",
    "content": "🧩 Content",
    "privacy": "🔒 Privacy",
    "group": "👥 Group",
}


def _state(value: bool) -> str:
    return "ON" if value else "OFF"


def _keyboard(settings: QuoteGroupSettings, category: str | None = None) -> InlineKeyboardMarkup:
    if category is None:
        return InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🎨 Appearance", callback_data="qset:cat:appearance"),
                InlineKeyboardButton("🧩 Content", callback_data="qset:cat:content"),
            ],
            [
                InlineKeyboardButton("🔒 Privacy", callback_data="qset:cat:privacy"),
                InlineKeyboardButton("👥 Group", callback_data="qset:cat:group"),
            ],
            [InlineKeyboardButton("↩️ Reset settings", callback_data="qset:reset")],
        ])

    rows: list[list[InlineKeyboardButton]] = []
    if category == "appearance":
        rows.extend([
            [InlineKeyboardButton(f"Color: {settings.background_color}", callback_data="qset:color")],
            [
                InlineKeyboardButton(f"Style: {settings.quote_style}", callback_data="qset:style"),
                InlineKeyboardButton(f"Wallpaper: {settings.quote_backdrop}", callback_data="qset:backdrop"),
            ],
            [
                InlineKeyboardButton(f"Emoji: {settings.emoji_brand}", callback_data="qset:brand"),
                InlineKeyboardButton(f"Format: {settings.image_format.upper()}", callback_data="qset:format"),
            ],
        ])
    elif category == "content":
        rows.extend([
            [
                InlineKeyboardButton(f"Media: {_state(settings.media_default)}", callback_data="qset:media"),
                InlineKeyboardButton(f"Reply preview: {_state(settings.show_reply)}", callback_data="qset:reply"),
            ],
            [InlineKeyboardButton(f"Limit long text: {_state(settings.partial_mode)}", callback_data="qset:partial")],
        ])
    elif category == "privacy":
        rows.append([
            InlineKeyboardButton(
                f"Quote archive: {'OFF' if settings.privacy_enabled else 'ON'}",
                callback_data="qset:privacy",
            )
        ])
    elif category == "group":
        rows.append([
            InlineKeyboardButton(f"Rating buttons: {_state(settings.ratings_enabled)}", callback_data="qset:ratings")
        ])
    rows.append([InlineKeyboardButton("⬅️ Back to quote settings", callback_data="qset:back")])
    return InlineKeyboardMarkup(rows)


def _panel_text(category: str | None = None) -> str:
    if category is None:
        return "⚙️ <b>QuotLy Settings</b>\nChoose a category to configure quote generation."
    descriptions = {
        "appearance": "🎨 <b>Appearance</b>\nChoose the quote style, wallpaper, emoji rendering and output format.",
        "content": "🧩 <b>Content</b>\nChoose which message content and reply context appears in quotes.",
        "privacy": "🔒 <b>Privacy</b>\nChoose whether XYRON stores generated group quotes in its quote archive.",
        "group": "👥 <b>Group</b>\nConfigure group quote interactions.",
    }
    return descriptions.get(category, _panel_text())


async def get_quote_settings(sessions, chat_id: int) -> dict[str, object]:
    defaults: dict[str, object] = {
        "background_color": "#34233f",
        "media_default": False,
        "show_reply": True,
        "image_format": "sticker",
        "ratings_enabled": True,
        "privacy_enabled": False,
        "partial_mode": False,
        "emoji_style": "classic",
        "quote_style": "glass",
        "quote_backdrop": "doodle",
        "emoji_brand": "apple",
    }
    if sessions is None:
        return defaults
    async with sessions() as session:
        settings = await session.get(QuoteGroupSettings, chat_id)
        if settings is None:
            return defaults
        return {
            "background_color": settings.background_color,
            "media_default": settings.media_default,
            "show_reply": settings.show_reply,
            "image_format": settings.image_format,
            "ratings_enabled": settings.ratings_enabled,
            "privacy_enabled": settings.privacy_enabled,
            "partial_mode": settings.partial_mode,
            "emoji_style": settings.emoji_style,
            "quote_style": settings.quote_style,
            "quote_backdrop": settings.quote_backdrop,
            "emoji_brand": settings.emoji_brand,
        }


async def _is_group_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat:
        return False
    app_settings = context.application.bot_data.get("settings")
    if user.id in set(getattr(app_settings, "owner_ids", ()) or ()):
        return True
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        return member.status in {"administrator", "creator"}
    except TelegramError:
        return False


async def quote_settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat = update.effective_message, update.effective_chat
    if not message or not chat:
        return
    if chat.type not in {"group", "supergroup"}:
        await message.reply_text("Use /qsettings inside a group.")
        return
    if not await _is_group_admin(update, context):
        await message.reply_text("Only group admins can change quote settings.")
        return
    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        await message.reply_text("Quote settings are temporarily unavailable.")
        return
    async with sessions.begin() as session:
        settings = await session.get(QuoteGroupSettings, chat.id)
        if settings is None:
            settings = QuoteGroupSettings(chat_id=chat.id)
            session.add(settings)
            await session.flush()
    await message.reply_text(
        _panel_text(),
        parse_mode="HTML",
        reply_markup=_keyboard(settings),
    )


async def quote_settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query, chat = update.callback_query, update.effective_chat
    if not query or not query.data or not chat:
        return
    if chat.type not in {"group", "supergroup"}:
        await query.answer("Quote settings are available in groups only.", show_alert=True)
        return
    if not await _is_group_admin(update, context):
        await query.answer("Only group admins can change quote settings.", show_alert=True)
        return

    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    category = parts[2] if len(parts) > 2 else None
    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        await query.answer("Settings are temporarily unavailable.", show_alert=True)
        return

    async with sessions.begin() as session:
        settings = await session.get(QuoteGroupSettings, chat.id)
        if settings is None:
            settings = QuoteGroupSettings(chat_id=chat.id)
            session.add(settings)
            await session.flush()

        if action == "cat":
            if category not in CATEGORIES:
                await query.answer("Unknown settings category.", show_alert=True)
                return
            panel = category
        elif action == "back":
            panel = None
        else:
            panel = category if category in CATEGORIES else "appearance"
            if action == "reset":
                settings.background_color = "#34233f"
                settings.media_default = False
                settings.show_reply = True
                settings.image_format = "sticker"
                settings.ratings_enabled = True
                settings.privacy_enabled = False
                settings.partial_mode = False
                settings.quote_style = "glass"
                settings.quote_backdrop = "doodle"
                settings.emoji_brand = "apple"
            elif action == "color":
                current = settings.background_color
                settings.background_color = COLORS[(COLORS.index(current) + 1) % len(COLORS)] if current in COLORS else COLORS[0]
            elif action == "style":
                settings.quote_style = QUOTE_STYLES[(QUOTE_STYLES.index(settings.quote_style) + 1) % len(QUOTE_STYLES)] if settings.quote_style in QUOTE_STYLES else QUOTE_STYLES[0]
            elif action == "backdrop":
                settings.quote_backdrop = BACKDROPS[(BACKDROPS.index(settings.quote_backdrop) + 1) % len(BACKDROPS)] if settings.quote_backdrop in BACKDROPS else BACKDROPS[0]
            elif action == "brand":
                settings.emoji_brand = EMOJI_BRANDS[(EMOJI_BRANDS.index(settings.emoji_brand) + 1) % len(EMOJI_BRANDS)] if settings.emoji_brand in EMOJI_BRANDS else EMOJI_BRANDS[0]
            elif action == "media":
                settings.media_default = not settings.media_default
                panel = "content"
            elif action == "reply":
                settings.show_reply = not settings.show_reply
                panel = "content"
            elif action == "partial":
                settings.partial_mode = not settings.partial_mode
                panel = "content"
            elif action == "format":
                settings.image_format = "png" if settings.image_format == "sticker" else "sticker"
                panel = "appearance"
            elif action == "privacy":
                settings.privacy_enabled = not settings.privacy_enabled
                panel = "privacy"
            elif action == "ratings":
                settings.ratings_enabled = not settings.ratings_enabled
                panel = "group"
            else:
                await query.answer("Unknown setting.")
                return

    await query.edit_message_text(
        _panel_text(panel),
        parse_mode="HTML",
        reply_markup=_keyboard(settings, panel),
    )
    await query.answer("Quote settings updated." if action not in {"cat", "back"} else "")
