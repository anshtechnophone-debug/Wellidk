"""Owner-only per-group silent mute using automatic message deletion."""

from __future__ import annotations

import logging

from sqlalchemy import select
from telegram import Chat, ChatMember
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from app.database.models import SilentMute

logger = logging.getLogger(__name__)

COMMANDS = {".mute", ".unmute", ".mutelist"}


async def _reply(message, text: str) -> None:
    try:
        await message.reply_text(text)
    except TelegramError:
        logger.debug("Could not send silent-mute response", exc_info=True)


async def _is_silently_muted(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        return False
    async with sessions() as session:
        return await session.scalar(
            select(SilentMute.user_id)
            .where(SilentMute.chat_id == chat_id, SilentMute.user_id == user_id)
            .limit(1)
        ) is not None


async def _activate(update, context: ContextTypes.DEFAULT_TYPE, message) -> None:
    target_message = message.reply_to_message
    target = target_message.from_user if target_message else None
    if target_message is None or target is None:
        await _reply(message, "Reply to a member's message with .mute.")
        return
    settings = context.application.bot_data["settings"]
    if target.id == settings.owner_id:
        await _reply(message, "The configured bot owner cannot be silently muted.")
        return

    try:
        bot_member = await context.bot.get_chat_member(update.effective_chat.id, context.bot.id)
    except TelegramError:
        await _reply(message, "I couldn't verify my group permissions. Try again after checking my admin status.")
        return
    if (
        bot_member.status != ChatMember.ADMINISTRATOR
        or not getattr(bot_member, "can_delete_messages", False)
    ):
        await _reply(message, "I need the Telegram admin permission 'Delete Messages' before silent mute can be activated.")
        return

    sessions = context.application.bot_data["sessions"]
    async with sessions.begin() as session:
        existing = await session.get(SilentMute, (update.effective_chat.id, target.id))
        if existing is None:
            session.add(SilentMute(
                chat_id=update.effective_chat.id,
                user_id=target.id,
                created_by=settings.owner_id,
            ))

    # Remove the message used to activate the rule as well as future messages.
    initial_deleted = True
    try:
        await target_message.delete()
    except (BadRequest, Forbidden):
        initial_deleted = False
    except TelegramError:
        initial_deleted = False
        logger.warning(
            "Silent-mute initial delete failed: chat_id=%s user_id=%s message_id=%s",
            update.effective_chat.id, target.id, target_message.message_id,
            exc_info=True,
        )

    status = "activated" if initial_deleted else "activated, but Telegram did not allow deleting the replied-to message"
    await _reply(
        message,
        f"🔇 Silent mute {status}.\nUser ID: {target.id}\nNew messages will be deleted automatically.",
    )


async def _deactivate(update, context: ContextTypes.DEFAULT_TYPE, message) -> None:
    target_message = message.reply_to_message
    target = target_message.from_user if target_message else None
    if target_message is None or target is None:
        await _reply(message, "Reply to the user's message with .unmute.")
        return
    sessions = context.application.bot_data["sessions"]
    async with sessions.begin() as session:
        existing = await session.get(SilentMute, (update.effective_chat.id, target.id))
        if existing is not None:
            await session.delete(existing)
    await _reply(message, f"🔊 Silent mute removed for user {target.id}.")


async def _list_muted(update, context: ContextTypes.DEFAULT_TYPE, message) -> None:
    sessions = context.application.bot_data["sessions"]
    async with sessions() as session:
        rows = list((await session.scalars(
            select(SilentMute.user_id)
            .where(SilentMute.chat_id == update.effective_chat.id)
            .order_by(SilentMute.created_at.asc())
        )).all())
    if not rows:
        await _reply(message, "No silently muted users in this group.")
        return
    lines = "\n".join(f"• <code>{user_id}</code>" for user_id in rows)
    try:
        await message.reply_text(
            f"🔇 <b>Silent mute list</b> ({len(rows)})\n\n{lines}",
            parse_mode="HTML",
        )
    except TelegramError:
        logger.debug("Could not send silent-mute list", exc_info=True)


async def silent_mute_router(update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Process dot commands and delete messages from users on this group's list."""
    message = update.effective_message
    chat = update.effective_chat
    actor = update.effective_user
    if (
        message is None
        or chat is None
        or chat.type not in {Chat.GROUP, Chat.SUPERGROUP}
        or actor is None
    ):
        return

    settings = context.application.bot_data.get("settings")
    if settings is None:
        return

    raw = (message.text or "").strip()
    command = raw.split(maxsplit=1)[0].casefold() if raw else ""

    if command in COMMANDS:
        # This feature is intentionally limited to the primary OWNER_ID only.
        if actor.id != settings.owner_id:
            return
        if command == ".mute":
            await _activate(update, context, message)
        elif command == ".unmute":
            await _deactivate(update, context, message)
        else:
            await _list_muted(update, context, message)
        return

    # Do not let a stored rule delete the primary owner's own messages.
    if actor.id == settings.owner_id:
        return
    if await _is_silently_muted(context, chat.id, actor.id):
        try:
            await message.delete()
        except (BadRequest, Forbidden):
            logger.info(
                "Telegram refused silent-mute deletion: chat_id=%s user_id=%s message_id=%s",
                chat.id, actor.id, message.message_id,
            )
        except TelegramError:
            logger.warning(
                "Silent-mute deletion failed: chat_id=%s user_id=%s message_id=%s",
                chat.id, actor.id, message.message_id,
                exc_info=True,
            )
