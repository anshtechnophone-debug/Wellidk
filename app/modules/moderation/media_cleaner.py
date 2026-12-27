"""Five-minute media cleanup controlled by Smart GC."""

from __future__ import annotations

import asyncio
import logging

from telegram import Chat, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.services.group_policy import GroupPolicyRepository
from app.modules.moderation.smart_gc import feature_enabled

logger = logging.getLogger(__name__)
MEDIA_DELETE_DELAY_SECONDS = 300
_MEDIA_FIELDS = (
    "photo",
    "video",
    "animation",
    "document",
    "audio",
    "video_note",
    "paid_media",
    "sticker",
)


def _is_media_message(message) -> bool:
    return any(getattr(message, field, None) for field in _MEDIA_FIELDS)


async def _delete_after_delay(bot, sessions, chat_id: int, message_id: int, *, is_sticker: bool = False) -> None:
    await asyncio.sleep(MEDIA_DELETE_DELAY_SECONDS)
    if is_sticker:
        policy = await GroupPolicyRepository(sessions).get(chat_id)
        locks = policy.get("locks", [])
        if not isinstance(locks, (list, tuple, set)) or "stickers" not in locks:
            logger.info(
                "MEDIA_CLEANER stage=delete result=skipped reason=stickers_unlocked "
                "chat_id=%s message_id=%s",
                chat_id, message_id,
            )
            return
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        logger.info(
            "Deleted media message after %s seconds: chat=%s message=%s",
            MEDIA_DELETE_DELAY_SECONDS,
            chat_id,
            message_id,
        )
    except TelegramError:
        # This can happen if an admin already deleted it, or XYRON lacks
        # delete_messages permission. Do not let one failure stop other jobs.
        logger.warning(
            "Could not delete scheduled media message: chat=%s message=%s",
            chat_id,
            message_id,
            exc_info=True,
        )


async def delayed_media_delete_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Schedule Smart GC media cleanup, excluding voice notes and approved users."""
    message, chat = update.effective_message, update.effective_chat
    if (
        not message
        or not chat
        or chat.type not in {Chat.GROUP, Chat.SUPERGROUP}
        or not _is_media_message(message)
    ):
        return

    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        return
    policy = await GroupPolicyRepository(sessions).get(chat.id)
    is_sticker = bool(getattr(message, "sticker", None))
    locks = policy.get("locks", [])
    if is_sticker and (
        not isinstance(locks, (list, tuple, set)) or "stickers" not in locks
    ):
        logger.info(
            "MEDIA_CLEANER stage=schedule result=skipped reason=stickers_unlocked "
            "chat_id=%s message_id=%s",
            chat.id, message.message_id,
        )
        return
    smart_gc = policy.get("smart_gc", {})
    approved = {int(value) for value in policy.get("approved_users", [])}
    if (
        not isinstance(smart_gc, dict)
        or not smart_gc.get("enabled")
        or not feature_enabled(smart_gc, "media_cleanup")
    ):
        return
    if (
        feature_enabled(smart_gc, "approved_exemption")
        and message.from_user and message.from_user.id in approved
    ):
        return

    context.application.create_task(
        _delete_after_delay(
            context.bot, sessions, chat.id, message.message_id, is_sticker=is_sticker
        ),
        update=update,
        name=f"xyron-media-delete-{chat.id}-{message.message_id}",
    )
