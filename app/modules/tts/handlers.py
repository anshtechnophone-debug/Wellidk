"""Free Hindi-first text-to-speech commands and owner-managed sudo access."""

from __future__ import annotations

import asyncio
import logging
import tempfile
from html import escape
from pathlib import Path

import edge_tts
from sqlalchemy.exc import SQLAlchemyError
from telegram import InputFile, Update
from telegram.ext import ContextTypes

from app.database.models import SudoUser

logger = logging.getLogger(__name__)

# Microsoft Edge's free neural Hindi voice; no paid API key or subscription.
HINDI_VOICE = "hi-IN-MadhurNeural"
MAX_TTS_CHARACTERS = 2500


def _sessions(context: ContextTypes.DEFAULT_TYPE):
    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        raise RuntimeError("Database sessions are not initialized.")
    return sessions


async def _is_sudo(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    async with _sessions(context)() as session:
        return await session.get(SudoUser, user_id) is not None


async def sudo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Only the configured bot owner can grant permanent global sudo access."""
    message = update.effective_message
    actor = update.effective_user
    settings = context.application.bot_data.get("settings")
    if not message or not actor or settings is None:
        return
    if not settings.is_owner(actor.id):
        await message.reply_text("Only the XYRON bot owner can grant sudo access.")
        return

    target_message = message.reply_to_message
    target = target_message.from_user if target_message else None
    if target is None:
        await message.reply_text("Reply to a user's message with /sudo to grant access.")
        return
    if target.is_bot or settings.is_owner(target.id):
        await message.reply_text("That account cannot be added as a sudo user.")
        return

    try:
        async with _sessions(context).begin() as session:
            record = await session.get(SudoUser, target.id)
            if record is None:
                session.add(SudoUser(user_id=target.id, granted_by=actor.id))
                added = True
            else:
                added = False
    except SQLAlchemyError:
        logger.exception("Could not save sudo grant for user_id=%s", target.id)
        await message.reply_text("Couldn't save sudo access. Please try again.")
        return

    label = escape(target.full_name)
    if added:
        await message.reply_text(f"✅ <b>{label}</b> is now a permanent XYRON sudo user.", parse_mode="HTML")
    else:
        await message.reply_text(f"<b>{label}</b> already has sudo access.", parse_mode="HTML")


async def unsudo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Only the configured bot owner can revoke a global sudo grant."""
    message = update.effective_message
    actor = update.effective_user
    settings = context.application.bot_data.get("settings")
    if not message or not actor or settings is None:
        return
    if not settings.is_owner(actor.id):
        await message.reply_text("Only the XYRON bot owner can revoke sudo access.")
        return

    target_message = message.reply_to_message
    target = target_message.from_user if target_message else None
    if target is None:
        await message.reply_text("Reply to a sudo user's message with /unsudo.")
        return

    try:
        async with _sessions(context).begin() as session:
            record = await session.get(SudoUser, target.id)
            if record is not None:
                await session.delete(record)
                removed = True
            else:
                removed = False
    except SQLAlchemyError:
        logger.exception("Could not revoke sudo for user_id=%s", target.id)
        await message.reply_text("Couldn't update sudo access. Please try again.")
        return

    label = escape(target.full_name)
    if removed:
        await message.reply_text(f"✅ Sudo access removed from <b>{label}</b>.", parse_mode="HTML")
    else:
        await message.reply_text(f"<b>{label}</b> doesn't have sudo access.", parse_mode="HTML")


async def vn_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Generate a Hindi neural voice note for the owner or a permanently appointed sudo user."""
    message = update.effective_message
    actor = update.effective_user
    chat = update.effective_chat
    settings = context.application.bot_data.get("settings")
    if not message or not actor or not chat or settings is None:
        return

    allowed = settings.is_owner(actor.id)
    if not allowed:
        try:
            allowed = await _is_sudo(context, actor.id)
        except SQLAlchemyError:
            logger.exception("Could not verify sudo access for user_id=%s", actor.id)
            await message.reply_text("Couldn't verify your permissions right now. Try again.")
            return
    if not allowed:
        await message.reply_text("This command is available only to the XYRON owner and sudo users.")
        return

    text = " ".join(context.args).strip()
    source = message.reply_to_message
    if not text and source is not None:
        text = (source.text or source.caption or "").strip()
    if not text:
        await message.reply_text("Usage: /vn <text> — or reply to a text message with /vn.")
        return
    if len(text) > MAX_TTS_CHARACTERS:
        await message.reply_text(f"Please keep the text under {MAX_TTS_CHARACTERS} characters.")
        return

    # Try every known Hindi neural voice, with bounded retries for transient
    # Edge TTS disconnects/rate limits. No external voice is sent to users.
    voices = (HINDI_VOICE, "hi-IN-SwaraNeural")
    retry_delays = (1.5, 3.0, 5.0)
    semaphore = context.application.bot_data.setdefault("_xyron_tts_semaphore", asyncio.Semaphore(2))
    try:
        await context.bot.send_chat_action(chat_id=chat.id, action="record_voice")
        with tempfile.TemporaryDirectory(prefix="xyron-tts-") as directory:
            audio_path = Path(directory) / "xyron-hindi-voice.mp3"
            last_tts_error = None

            async with semaphore:
                generated = False
                for voice in voices:
                    for attempt, delay in enumerate(retry_delays, start=1):
                        try:
                            audio_path.unlink(missing_ok=True)
                            communicator = edge_tts.Communicate(
                                text,
                                voice,
                                rate="-3%",
                                volume="+0%",
                                pitch="+0Hz",
                            )
                            await asyncio.wait_for(
                                communicator.save(str(audio_path)),
                                timeout=45,
                            )
                            if not audio_path.is_file() or audio_path.stat().st_size == 0:
                                raise RuntimeError("The TTS service returned an empty audio file.")

                            logger.info(
                                "Hindi TTS generated successfully voice=%s attempt=%s",
                                voice,
                                attempt,
                            )
                            generated = True
                            break
                        except Exception as exc:
                            last_tts_error = exc
                            logger.warning(
                                "Hindi TTS attempt failed voice=%s attempt=%s/%s error=%s",
                                voice,
                                attempt,
                                len(retry_delays),
                                type(exc).__name__,
                            )
                            if attempt < len(retry_delays):
                                await asyncio.sleep(delay)
                    if generated:
                        break
                    logger.warning("Hindi TTS voice exhausted; switching voice=%s", voice)

            if not generated:
                raise RuntimeError(
                    f"All Hindi TTS voices failed; last_error={type(last_tts_error).__name__}"
                ) from last_tts_error

            # A reply command attaches the voice note to the original message;
            # otherwise the voice note replies to the /vn command itself.
            reply_id = source.message_id if source is not None else message.message_id
            kwargs = {}
            if getattr(message, "message_thread_id", None) is not None:
                kwargs["message_thread_id"] = message.message_thread_id
            with audio_path.open("rb") as audio_file:
                await context.bot.send_voice(
                    chat_id=chat.id,
                    voice=InputFile(audio_file, filename="xyron-hindi-voice.mp3"),
                    reply_to_message_id=reply_id,
                    allow_sending_without_reply=True,
                    **kwargs,
                )
    except Exception:
        logger.exception("Hindi TTS generation/delivery failed for user_id=%s chat_id=%s", actor.id, chat.id)
        await message.reply_text("Hindi voice generation is temporarily unavailable. Please try again shortly.")
