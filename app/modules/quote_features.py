"""Persistent group quote voting and automatic quote matching."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import BigInteger, ForeignKey, Integer, String, Text, UniqueConstraint, delete, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Forbidden, TelegramError
from telegram.ext import ContextTypes

from app.database.models import Base, UTCDateTime

logger = logging.getLogger(__name__)
STOP_WORDS = {"a","an","the","and","or","but","if","to","of","in","on","at","for","from","with","is","am","are","was","were","be","been","being","it","this","that","these","those","i","you","he","she","we","they","me","my","your","our","their","his","her","as","by","do","does","did","so","just","not","no","yes","have","has","had","will","would","can","could","should","what","when","where","who","why","how","very","too","than"}
MATCH_THRESHOLD = 0.40
AUTO_COOLDOWN_SECONDS = 300


class SavedGroupQuote(Base):
    __tablename__ = "saved_group_quotes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    source_message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    author_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    author_name: Mapped[str] = mapped_column(String(255), nullable=False)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quote_text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    last_auto_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class SavedGroupQuoteVote(Base):
    __tablename__ = "saved_group_quote_votes"
    __table_args__ = (UniqueConstraint("quote_id", "user_id", name="uq_group_quote_vote_user"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("saved_group_quotes.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    vote: Mapped[str] = mapped_column(String(4), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class SavedGroupQuoteSticker(Base):
    __tablename__ = "saved_group_quote_stickers"
    __table_args__ = (UniqueConstraint("chat_id", "message_id", name="uq_group_quote_sticker_message"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("saved_group_quotes.id", ondelete="CASCADE"), nullable=False, index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)


async def save_quote_sticker(sessions: async_sessionmaker[AsyncSession], *, quote_id: int, chat_id: int, message_id: int) -> None:
    async with sessions.begin() as session:
        session.add(SavedGroupQuoteSticker(quote_id=quote_id, chat_id=chat_id, message_id=message_id))


def quote_keyboard(quote_id: int, likes: int = 0, dislikes: int = 0, start_url: str | None = None) -> InlineKeyboardMarkup:
    rows = [[
        InlineKeyboardButton(f"👍 {likes}", callback_data=f"qv:{quote_id}:up"),
        InlineKeyboardButton(f"👎 {dislikes}", callback_data=f"qv:{quote_id}:down"),
    ]]
    if start_url:
        rows.append([InlineKeyboardButton("Start XYRON to vote", url=start_url)])
    return InlineKeyboardMarkup(rows)


async def save_group_quote(sessions: async_sessionmaker[AsyncSession], *, chat_id: int, source_message_id: int, author_id: int, author_name: str, username: str | None, quote_text: str) -> int:
    async with sessions.begin() as session:
        quote = SavedGroupQuote(chat_id=chat_id, source_message_id=source_message_id, author_id=author_id, author_name=author_name[:255], username=username, quote_text=quote_text[:10000], created_at=datetime.now(UTC))
        session.add(quote)
        await session.flush()
        return quote.id


async def quote_vote_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query, chat, user = update.callback_query, update.effective_chat, update.effective_user
    if not query or not query.data or not chat or not user:
        return
    if chat.type not in {"group", "supergroup"}:
        await query.answer("Quote voting is available in groups only.", show_alert=True)
        return
    try:
        _, quote_raw, vote = query.data.split(":")
        quote_id = int(quote_raw)
        if vote not in {"up", "down"}:
            raise ValueError
    except (ValueError, TypeError):
        await query.answer("This quote vote is invalid.", show_alert=True)
        return
    try:
        await context.bot.send_chat_action(chat_id=user.id, action="typing")
    except Forbidden:
        try:
            bot = await context.bot.get_me()
            start_url = f"https://t.me/{bot.username}?start=quote_react_{quote_id}"
            await query.edit_message_reply_markup(reply_markup=quote_keyboard(quote_id, start_url=start_url))
        except TelegramError:
            logger.debug("Could not add quote onboarding button", exc_info=True)
        await query.answer("Open XYRON and press Start first. Then return here to vote.", show_alert=True)
        return
    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        await query.answer("Voting is temporarily unavailable.", show_alert=True)
        return
    async with sessions.begin() as session:
        quote = await session.get(SavedGroupQuote, quote_id)
        if not quote or quote.chat_id != chat.id:
            await query.answer("This quote is no longer available.", show_alert=True)
            return
        # Use a database-level upsert: concurrent callbacks from the same
        # user must never race between SELECT and INSERT on the unique key.
        now = datetime.now(UTC)
        vote_insert = sqlite_insert(SavedGroupQuoteVote).values(
            quote_id=quote_id,
            user_id=user.id,
            vote=vote,
            updated_at=now,
        )
        await session.execute(
            vote_insert.on_conflict_do_update(
                index_elements=["quote_id", "user_id"],
                set_={"vote": vote_insert.excluded.vote, "updated_at": now},
            )
        )
        likes = await session.scalar(select(func.count()).select_from(SavedGroupQuoteVote).where(SavedGroupQuoteVote.quote_id == quote_id, SavedGroupQuoteVote.vote == "up")) or 0
        dislikes = await session.scalar(select(func.count()).select_from(SavedGroupQuoteVote).where(SavedGroupQuoteVote.quote_id == quote_id, SavedGroupQuoteVote.vote == "down")) or 0
    try:
        await query.edit_message_reply_markup(reply_markup=quote_keyboard(quote_id, likes, dislikes))
    except Exception:
        logger.debug("Could not refresh quote vote buttons", exc_info=True)
    await query.answer("Vote updated.")


async def quote_delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user:
        return
    if chat.type not in {"group", "supergroup"}:
        await message.reply_text("Use /dq in the group where the quote was sent.")
        return

    # Recovery path for legacy stickers whose original quote ID cannot be
    # recovered from Telegram's old reply metadata.
    if context.args and (context.args[0].casefold() == "list" or context.args[0].isdigit()):
        settings = context.application.bot_data.get("settings")
        owner_ids = set(getattr(settings, "owner_ids", ()) or ())
        is_admin = user.id in owner_ids
        if not is_admin:
            try:
                member = await context.bot.get_chat_member(chat.id, user.id)
                is_admin = member.status in {"administrator", "creator"}
            except TelegramError:
                is_admin = False
        if not is_admin:
            await message.reply_text("Only the XYRON owner or a group admin can use quote recovery.")
            return
        sessions = context.application.bot_data.get("sessions")
        if sessions is None:
            await message.reply_text("Quote storage is temporarily unavailable.")
            return
        if context.args[0].casefold() == "list":
            async with sessions() as session:
                rows = (await session.scalars(
                    select(SavedGroupQuote).where(SavedGroupQuote.chat_id == chat.id)
                    .order_by(SavedGroupQuote.created_at.desc()).limit(30)
                )).all()
            if not rows:
                await message.reply_text("No saved XYRON quotes remain in this group.")
                return
            lines = ["**SAVED XYRON QUOTES**"]
            for row in rows:
                preview = re.sub(r"\s+", " ", row.quote_text).strip()
                if len(preview) > 95:
                    preview = preview[:92] + "..."
                lines.append(f"ID {row.id} — {row.author_name}: {preview}")
            lines.append("\nDelete one with /dq ID")
            await message.reply_text("\n".join(lines), parse_mode="Markdown")
            return
        quote_id = int(context.args[0])
        async with sessions() as session:
            quote = await session.scalar(select(SavedGroupQuote).where(
                SavedGroupQuote.id == quote_id, SavedGroupQuote.chat_id == chat.id
            ))
            sticker_ids = list((await session.scalars(select(SavedGroupQuoteSticker.message_id).where(
                SavedGroupQuoteSticker.quote_id == quote_id, SavedGroupQuoteSticker.chat_id == chat.id
            ))).all())
        if not quote:
            await message.reply_text("No saved quote with that ID exists in this group.")
            return
        async with sessions.begin() as session:
            await session.execute(delete(SavedGroupQuoteVote).where(SavedGroupQuoteVote.quote_id == quote_id))
            await session.execute(delete(SavedGroupQuoteSticker).where(
                SavedGroupQuoteSticker.quote_id == quote_id, SavedGroupQuoteSticker.chat_id == chat.id
            ))
            await session.execute(delete(SavedGroupQuote).where(
                SavedGroupQuote.id == quote_id, SavedGroupQuote.chat_id == chat.id
            ))
        for sticker_id in sticker_ids:
            try:
                await context.bot.delete_message(chat_id=chat.id, message_id=sticker_id)
            except TelegramError:
                logger.info("Could not delete recovered quote sticker chat_id=%s message_id=%s", chat.id, sticker_id, exc_info=True)
        await message.reply_text(f"🗑️ Saved quote ID {quote_id} permanently deleted. It will no longer be auto-matched.")
        return

    target = message.reply_to_message
    if not target or not target.sticker:
        await message.reply_text("Reply to a XYRON quote sticker with /dq.")
        return

    logger.info("Quote delete requested chat_id=%s command_message_id=%s target_message_id=%s target_file_unique_id=%s", chat.id, message.message_id, target.message_id, getattr(target.sticker, "file_unique_id", None))
    settings = context.application.bot_data.get("settings")
    owner_ids = set(getattr(settings, "owner_ids", ()) or ())
    is_owner = user.id in owner_ids
    is_group_admin = False
    if not is_owner:
        try:
            member = await context.bot.get_chat_member(chat.id, user.id)
            is_group_admin = member.status in {"administrator", "creator"}
        except TelegramError:
            is_group_admin = False

    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        await message.reply_text("Quote storage is temporarily unavailable.")
        return

    # Resolve the quote by its persisted sticker mapping first. Auto-generated
    # quote stickers also carry the qv:<quote_id>:<vote> callback data, which
    # lets deletion work even for stickers sent before their mapping was saved.
    quote_id = None
    async with sessions() as session:
        sticker_row = await session.scalar(select(SavedGroupQuoteSticker).where(
            SavedGroupQuoteSticker.chat_id == chat.id,
            SavedGroupQuoteSticker.message_id == target.message_id,
        ))
        if sticker_row:
            quote_id = sticker_row.quote_id

    if quote_id is None and target.reply_markup:
        for row in target.reply_markup.inline_keyboard:
            for button in row:
                callback_data = button.callback_data or ""
                match = re.fullmatch(r"qv:(\d+):(?:up|down)", callback_data)
                if match:
                    quote_id = int(match.group(1))
                    break
            if quote_id is not None:
                break

    if quote_id is None:
        # Older manually-created quote stickers may have no mapping/buttons.
        # Their Telegram reply chain can still point to the original /q command,
        # which in turn replies to the quoted source message.
        replied = getattr(target, "reply_to_message", None)
        original_source = getattr(replied, "reply_to_message", None) if replied else None
        source_message_id = getattr(original_source, "message_id", None)
        if source_message_id:
            async with sessions() as session:
                candidates = list((await session.scalars(
                    select(SavedGroupQuote.id).where(
                        SavedGroupQuote.chat_id == chat.id,
                        SavedGroupQuote.source_message_id == source_message_id,
                    )
                )).all())
            if len(candidates) == 1:
                quote_id = candidates[0]

    logger.info("Quote delete resolution chat_id=%s target_message_id=%s resolved_quote_id=%s", chat.id, target.message_id, quote_id)

    if quote_id is None:
        # No reliable quote record could be associated with this legacy sticker.
        # Admins/owner may still remove the visible bot-authored sticker, but
        # do not guess at a saved quote based on its appearance.
        try:
            bot_user = await context.bot.get_me()
        except TelegramError:
            bot_user = None
        if (bot_user and target.from_user and target.from_user.id == bot_user.id
                and (is_owner or is_group_admin)):
            try:
                await context.bot.delete_message(chat_id=chat.id, message_id=target.message_id)
                await message.reply_text(
                    "🗑️ Sticker deleted, but XYRON couldn't identify its old saved quote record. "
                    "It may still be eligible for auto-matching."
                )
                logger.info(
                    "Deleted legacy untracked quote sticker chat_id=%s message_id=%s by user_id=%s",
                    chat.id, target.message_id, user.id,
                )
            except TelegramError:
                logger.warning(
                    "Could not delete legacy quote sticker chat_id=%s message_id=%s",
                    chat.id, target.message_id, exc_info=True,
                )
                await message.reply_text("I couldn't delete that legacy quote sticker. Check my delete-message permission.")
            return
        await message.reply_text("That sticker isn't a saved XYRON quote.")
        return

    quote = None
    quote_ids = [quote_id]
    sticker_message_ids: list[int] = []
    async with sessions() as session:
        quote = await session.get(SavedGroupQuote, quote_id)
        if quote and quote.chat_id == chat.id:
            # Remove every saved copy of this exact quote in this group, not
            # only the sticker instance that happened to be replied to.
            quote_ids = list((await session.scalars(select(SavedGroupQuote.id).where(
                SavedGroupQuote.chat_id == chat.id,
                SavedGroupQuote.quote_text == quote.quote_text,
            ))).all())
            if quote_id not in quote_ids:
                quote_ids.append(quote_id)
        else:
            quote = None
        sticker_message_ids = list((await session.scalars(
            select(SavedGroupQuoteSticker.message_id).where(
                SavedGroupQuoteSticker.quote_id.in_(quote_ids),
                SavedGroupQuoteSticker.chat_id == chat.id,
            )
        )).all())

    # Keep the original quote-author permission, and additionally allow the
    # XYRON owner plus Telegram group admins and the group owner.
    allowed = is_owner or is_group_admin or bool(quote and user.id == quote.author_id)
    if not allowed:
        await message.reply_text("Only the XYRON owner, the quote's author, or a group admin/owner can delete a quote.")
        return

    async with sessions.begin() as session:
        await session.execute(
            delete(SavedGroupQuoteVote).where(
                SavedGroupQuoteVote.quote_id.in_(quote_ids)
            )
        )
        await session.execute(
            delete(SavedGroupQuoteSticker).where(
                SavedGroupQuoteSticker.quote_id.in_(quote_ids),
                SavedGroupQuoteSticker.chat_id == chat.id,
            )
        )
        deleted_quotes = 0
        if quote:
            result = await session.execute(
                delete(SavedGroupQuote).where(
                    SavedGroupQuote.id.in_(quote_ids),
                    SavedGroupQuote.chat_id == chat.id,
                )
            )
            deleted_quotes = result.rowcount or 0
    logger.info("Quote delete database result chat_id=%s target_message_id=%s quote_ids=%s deleted_quote_rows=%s tracked_stickers=%s", chat.id, target.message_id, quote_ids, deleted_quotes, len(sticker_message_ids))

    # Delete every tracked copy in this group, including the sticker being
    # replied to. Removing SavedGroupQuote prevents future auto-matches.
    for sticker_message_id in set(sticker_message_ids + [target.message_id]):
        try:
            await context.bot.delete_message(chat_id=chat.id, message_id=sticker_message_id)
        except TelegramError:
            logger.info("Could not delete quote sticker chat_id=%s message_id=%s", chat.id, sticker_message_id, exc_info=True)

    if quote:
        await message.reply_text("🗑️ Quote permanently deleted from XYRON. It won't be sent again.")
    else:
        await message.reply_text("🗑️ Quote sticker deleted. Its saved quote record was already missing.")


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[^\W_]+", text.casefold(), flags=re.UNICODE)
    return {word for word in words if len(word) >= 2 and word not in STOP_WORDS}


async def quote_auto_match_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Quote generation was disabled globally. Keep this legacy callback inert
    # in case an older registration or dynamically loaded module still references it.
    return
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user or chat.type not in {"group", "supergroup"}:
        return
    if message.text and message.text.lstrip().startswith("/"):
        return
    incoming = _tokens(message.text or message.caption or "")
    if len(incoming) < 2:
        return
    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        return
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=AUTO_COOLDOWN_SECONDS)
    async with sessions() as session:
        quotes = (await session.scalars(select(SavedGroupQuote).where(SavedGroupQuote.chat_id == chat.id).order_by(SavedGroupQuote.created_at.desc()).limit(500))).all()
    best = None
    best_score = 0.0
    for quote in quotes:
        quote_terms = _tokens(quote.quote_text)
        if len(quote_terms) < 2:
            continue
        shared = incoming & quote_terms
        if len(shared) < 2:
            continue
        score = len(shared) / min(len(incoming), len(quote_terms))
        if score >= MATCH_THRESHOLD and score > best_score and not (quote.last_auto_sent_at and quote.last_auto_sent_at > cutoff):
            best, best_score = quote, score
    if best is None:
        return
    logger.info("Quote auto-match selected chat_id=%s incoming_message_id=%s quote_id=%s author=%r score=%.3f quote_text=%r", chat.id, message.message_id, best.id, best.author_name, best_score, best.quote_text[:180])
    async with sessions.begin() as session:
        current = await session.get(SavedGroupQuote, best.id)
        if not current or (current.last_auto_sent_at and current.last_auto_sent_at > cutoff):
            return
        current.last_auto_sent_at = now
        data = {"id": current.id, "author_id": current.author_id, "author_name": current.author_name, "username": current.username, "text": current.quote_text}
    try:
        from app.modules.quote_generator import _render_sticker, _user_avatar
        avatar_data = await _user_avatar(context, data["author_id"])
        sticker = _render_sticker(data["text"], data["author_name"], data["username"], avatar_data, 0)
        sent = await context.bot.send_sticker(chat_id=chat.id, sticker=sticker, reply_to_message_id=message.message_id, allow_sending_without_reply=True, reply_markup=quote_keyboard(data["id"]))
        await save_quote_sticker(sessions, quote_id=data["id"], chat_id=chat.id, message_id=sent.message_id)
        logger.info("Quote auto-match sticker sent chat_id=%s quote_id=%s sticker_message_id=%s", chat.id, data["id"], sent.message_id)
    except Exception:
        logger.exception("Automatic saved-quote response failed for chat_id=%s", chat.id)
