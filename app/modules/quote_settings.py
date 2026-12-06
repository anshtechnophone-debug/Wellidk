"""Persistent per-group quote settings and admin controls."""

from __future__ import annotations

from sqlalchemy import BigInteger, Boolean, String, select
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


COLORS = ("#34233f", "#263b5b", "#285044", "#5a303d", "#3d3d3d", "random")
EMOJI_STYLES = ("classic", "minimal", "bold")


def _keyboard(settings: QuoteGroupSettings) -> InlineKeyboardMarkup:
    def state(value: bool) -> str:
        return "ON" if value else "OFF"

    rows = [
        [InlineKeyboardButton(f"Color: {settings.background_color}", callback_data="qset:color")],
        [
            InlineKeyboardButton(f"Media: {state(settings.media_default)}", callback_data="qset:media"),
            InlineKeyboardButton(f"Reply context: {state(settings.show_reply)}", callback_data="qset:reply"),
        ],
        [
            InlineKeyboardButton(f"Format: {settings.image_format.upper()}", callback_data="qset:format"),
            InlineKeyboardButton(f"Ratings: {state(settings.ratings_enabled)}", callback_data="qset:ratings"),
        ],
        [
            InlineKeyboardButton(f"Privacy: {state(settings.privacy_enabled)}", callback_data="qset:privacy"),
            InlineKeyboardButton(f"Partial: {state(settings.partial_mode)}", callback_data="qset:partial"),
        ],
        [InlineKeyboardButton(f"Emoji style: {settings.emoji_style}", callback_data="qset:emoji")],
    ]
    return InlineKeyboardMarkup(rows)


async def get_quote_settings(sessions, chat_id: int) -> dict[str, object]:
    if sessions is None:
        return {}
    async with sessions() as session:
        settings = await session.get(QuoteGroupSettings, chat_id)
        if settings is None:
            return {
                "background_color": "#34233f",
                "media_default": False,
                "show_reply": True,
                "image_format": "sticker",
                "ratings_enabled": True,
                "privacy_enabled": False,
                "partial_mode": False,
                "emoji_style": "classic",
            }
        return {
            "background_color": settings.background_color,
            "media_default": settings.media_default,
            "show_reply": settings.show_reply,
            "image_format": settings.image_format,
            "ratings_enabled": settings.ratings_enabled,
            "privacy_enabled": settings.privacy_enabled,
            "partial_mode": settings.partial_mode,
            "emoji_style": settings.emoji_style,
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
        keyboard = _keyboard(settings)
    await message.reply_text("⚙️ <b>XYRON Quote Settings</b>\nChoose a setting to cycle or toggle it.", parse_mode="HTML", reply_markup=keyboard)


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
    setting = query.data.partition(":")[2]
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
        if setting == "color":
            current = settings.background_color
            settings.background_color = COLORS[(COLORS.index(current) + 1) % len(COLORS)] if current in COLORS else COLORS[0]
        elif setting == "media":
            settings.media_default = not settings.media_default
        elif setting == "reply":
            settings.show_reply = not settings.show_reply
        elif setting == "format":
            settings.image_format = "png" if settings.image_format == "sticker" else "sticker"
        elif setting == "ratings":
            settings.ratings_enabled = not settings.ratings_enabled
        elif setting == "privacy":
            settings.privacy_enabled = not settings.privacy_enabled
        elif setting == "partial":
            settings.partial_mode = not settings.partial_mode
        elif setting == "emoji":
            settings.emoji_style = EMOJI_STYLES[(EMOJI_STYLES.index(settings.emoji_style) + 1) % len(EMOJI_STYLES)] if settings.emoji_style in EMOJI_STYLES else EMOJI_STYLES[0]
        else:
            await query.answer("Unknown setting.", show_alert=True)
            return
        keyboard = _keyboard(settings)
    await query.edit_message_reply_markup(reply_markup=keyboard)
    await query.answer("Quote setting updated.")
