"""Telegram commands and plain-message handling for WordSeek."""

from __future__ import annotations

from html import escape
import logging
import secrets

import httpx

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)
# HTTP request logs include full Bot API URLs, which contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)

from app.modules.games.wordseek import WordGameError, WordSeekRepository
from app.services.group_policy import GroupPolicyRepository


def _games(context: ContextTypes.DEFAULT_TYPE) -> WordSeekRepository:
    return WordSeekRepository(context.application.bot_data["sessions"])


async def _wordseek_enabled(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup"):
        return True
    sessions = context.application.bot_data.get("sessions")
    if sessions is None:
        return True
    policy = await GroupPolicyRepository(sessions).get(chat.id)
    return policy.get("wordseek_enabled", True) is not False


async def wordoff_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    settings = context.application.bot_data.get("settings")
    if (
        not message or not chat or not user
        or chat.type not in ("group", "supergroup")
        or not settings or not settings.is_owner(user.id)
    ):
        return
    await GroupPolicyRepository(context.application.bot_data["sessions"]).set_value(
        chat.id, "wordseek_enabled", False
    )
    await message.reply_text("WordSeek is now disabled in this group.")


async def wordon_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    settings = context.application.bot_data.get("settings")
    if (
        not message or not chat or not user
        or chat.type not in ("group", "supergroup")
        or not settings or not settings.is_owner(user.id)
    ):
        return
    await GroupPolicyRepository(context.application.bot_data["sessions"]).set_value(
        chat.id, "wordseek_enabled", True
    )
    await message.reply_text("WordSeek is now enabled in this group.")


async def _start(update: Update, context: ContextTypes.DEFAULT_TYPE, length: int) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user or not await _wordseek_enabled(update, context):
        return
    try:
        game = await _games(context).start(chat.id, user.id, length)
    except WordGameError as exc:
        await message.reply_text(str(exc))
        return
    await message.reply_text(
        f"<b>{length} LETTERS</b>\n\n"
        "<i>1/30 guesses</i>",
        parse_mode="HTML",
    )


async def wordseek_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _wordseek_enabled(update, context):
        return
    if len(context.args) > 1:
        await update.effective_message.reply_text("Usage: /wordseek [4|5|6]")
        return
    try:
        length = int(context.args[0]) if context.args else 5
    except ValueError:
        await update.effective_message.reply_text("Choose /new4, /new5 or /new6.")
        return
    await _start(update, context, length)


async def new4_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _start(update, context, 4)


async def new5_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _start(update, context, 5)


async def new6_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _start(update, context, 6)


_ZERO_WIDTH_CHARS = ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff")
_TILE_STYLES = {"🟩": "success", "🟨": None, "🟥": "danger"}


def _zero_width_noise(minimum: int = 1, maximum: int = 6) -> str:
    count = secrets.randbelow(maximum - minimum + 1) + minimum
    return "".join(secrets.choice(_ZERO_WIDTH_CHARS) for _ in range(count))


def build_wordseek_rich_feedback(
    length: int,
    guesses: tuple[str, ...],
    feedbacks: tuple[str, ...],
    max_guesses: int = 30,
    ending_text: str = "",
) -> str:
    """Build WordSeek's text-only colored tiles for Telegram Rich Messages."""
    rows = []
    for guess, feedback in zip(guesses, feedbacks):
        buttons = []
        for letter, state in zip(guess.upper(), feedback):
            style = _TILE_STYLES.get(state)
            style_attr = f' style="{style}"' if style else ""
            label = f"{_zero_width_noise()}{escape(letter)}{_zero_width_noise()}"
            buttons.append(f'<tg-button type="disabled"{style_attr}>{label}</tg-button>')
        rows.append(f"<p>{''.join(buttons)}</p>")

    header = (
        f"<h3>{length} LETTERS</h3>"
        f"<p><i>{len(guesses)}/{max_guesses} guesses</i></p>"
    )
    return header + "".join(rows) + (f"<p>{ending_text}</p>" if ending_text else "")


async def _send_wordseek_rich_message(
    message, context: ContextTypes.DEFAULT_TYPE, html_text: str
) -> None:
    """Call the Rich Message endpoint using PTB's token-bearing base_url correctly."""
    payload = {
        "chat_id": message.chat_id,
        "rich_message": {"html": html_text},
        "reply_parameters": {"message_id": message.message_id},
    }
    if message.message_thread_id is not None:
        payload["message_thread_id"] = message.message_thread_id

    # PTB's base_url already includes /bot<TOKEN>; appending the token again
    # creates an invalid URL and causes Telegram to return HTTP 404.
    url = f"{context.bot.base_url}/sendRichMessage"
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()
        result = response.json()
    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram rejected the rich message"))


def build_wordseek_inline_keyboard(
    guesses: tuple[str, ...], feedbacks: tuple[str, ...]
) -> dict[str, list[list[dict[str, object]]]]:
    """Build the colored-tile fallback keyboard."""
    rows: list[list[dict[str, object]]] = []
    styles = {"🟩": "success", "🟥": "danger"}
    for guess, feedback in zip(guesses, feedbacks):
        row: list[dict[str, object]] = []
        for letter, state in zip(guess.upper(), feedback):
            tile: dict[str, object] = {"text": letter, "disabled": {}}
            style = styles.get(state)
            if style:
                tile["style"] = style
            elif state == "🟨":
                tile["text"] = f"🟨 {letter}"
            row.append(tile)
        if row:
            rows.append(row)
    return {"inline_keyboard": rows}


def _plain_wordseek_fallback(
    length: int, guesses: tuple[str, ...], feedbacks: tuple[str, ...], ending_text: str = ""
) -> str:
    lines = [
        f"<b>{length} LETTERS</b>",
        f"<i>{len(guesses)}/30 guesses</i>",
    ]
    if ending_text:
        lines.append(ending_text)
    return "\n".join(lines)


async def _send_wordseek_keyboard_fallback(
    message, context: ContextTypes.DEFAULT_TYPE, text: str,
    guesses: tuple[str, ...], feedbacks: tuple[str, ...],
) -> None:
    payload = {
        "chat_id": message.chat_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": build_wordseek_inline_keyboard(guesses, feedbacks),
        "reply_parameters": {"message_id": message.message_id},
    }
    if message.message_thread_id is not None:
        payload["message_thread_id"] = message.message_thread_id

    url = f"{context.bot.base_url}/sendMessage"
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(url, json=payload)
    try:
        result = response.json()
    except ValueError:
        result = {}
    if not response.is_success or not result.get("ok"):
        # A standard text reply is the final compatibility path if the client
        # or Bot API does not support the styled inline-keyboard properties.
        await context.bot.send_message(
            chat_id=message.chat_id,
            text=text,
            parse_mode="HTML",
            reply_to_message_id=message.message_id,
            message_thread_id=message.message_thread_id,
        )


async def _submit_guess(update: Update, context: ContextTypes.DEFAULT_TYPE, value: str) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user or not await _wordseek_enabled(update, context):
        return
    try:
        result = await _games(context).guess(chat.id, user.id, value)
    except WordGameError as exc:
        if "No active Word Seek game" in str(exc):
            return
        await message.reply_text(str(exc))
        return

    ending_text = ""
    if result.state == "won":
        ending_text = (
            f"<b>Excellent! {escape(user.full_name)} found the word.</b> "
            f"Added {result.points} points to the leaderboard. Start again with /new{len(value)}."
        )
    elif result.state == "lost":
        answer = escape(result.answer.upper() if result.answer else "")
        ending_text = f"Game over. The word was <b>{answer}</b>. Try again with /new{len(value)}."

    rich_html = build_wordseek_rich_feedback(
        len(value), result.guesses, result.feedbacks, max_guesses=30,
        ending_text=ending_text,
    )
    try:
        await _send_wordseek_rich_message(message, context, rich_html)
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        # HTTP exceptions can contain the bot token URL; log only the exception type.
        logger.warning(
            "Telegram Rich Message unavailable (%s); using standard message fallback",
            type(exc).__name__,
        )
        fallback = _plain_wordseek_fallback(
            len(value), result.guesses, result.feedbacks, ending_text=ending_text
        )
        await _send_wordseek_keyboard_fallback(
            message, context, fallback, result.guesses, result.feedbacks
        )


async def guess_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _wordseek_enabled(update, context):
        return
    if len(context.args) != 1:
        await update.effective_message.reply_text("Usage: /guess <word>")
        return
    await _submit_guess(update, context, context.args[0])


async def wordseek_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _wordseek_enabled(update, context):
        return
    message = update.effective_message
    if not message or not message.text or message.text.startswith("/"):
        return
    value = message.text.strip()
    if value.isalpha() and len(value) in (4, 5, 6):
        await _submit_guess(update, context, value)


async def wordcancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user or not await _wordseek_enabled(update, context):
        return
    is_admin = False
    if chat.type in ("group", "supergroup"):
        try:
            member = await context.bot.get_chat_member(chat.id, user.id)
            is_admin = member.status in ("administrator", "creator")
        except Exception:
            is_admin = False
    cancelled = await _games(context).cancel(chat.id, user.id, is_admin=is_admin)
    if cancelled:
        await message.reply_text("Word Seek cancelled.")
    else:
        await message.reply_text("No active game to cancel, or only the starter and group admins can cancel it.")


def _ranking_keyboard(period: str = "all", scope: str = "chat", length: int = 4) -> InlineKeyboardMarkup:
    periods = [("day", "Daily"), ("week", "Weekly"), ("month", "Monthly"), ("all", "All time")]
    scopes = [("chat", "This chat"), ("global", "Global")]
    lengths = [(4, "4 letter"), (5, "5 letter"), (6, "6 letter")]
    def row(items, selected, prefix):
        return [InlineKeyboardButton(("✓ " if value == selected else "") + label,
                                     callback_data=f"wr:{prefix}:{value}") for value, label in items]
    return InlineKeyboardMarkup([
        row(periods, period, "p"),
        row(scopes, scope, "s"),
        row(lengths, length, "l"),
    ])


async def _ranking_name(context, chat_id: int, user_id: int) -> str | None:
    """Resolve global players through scored groups, cached profiles, and music sessions.

    Returns None only when a connected Telegram user session positively identifies
    the account as deleted. An unavailable profile is not treated as deleted.
    """
    from datetime import UTC, datetime
    import time

    from sqlalchemy import delete, func, select
    from app.database.models import GlobalUser, WordGameScore

    bot_data = context.application.bot_data
    cache = bot_data.setdefault("wordseek_profile_cache", {})
    cached = cache.get(user_id)
    now_mono = time.monotonic()
    if cached and cached[0] > now_mono:
        if cached[1] == "deleted":
            return None
        if cached[1]:
            return cached[1]

    sessions = bot_data.get("sessions")

    # The music player accounts are already-authenticated Telethon user
    # sessions. Their entity caches can resolve users that the bot has never
    # seen directly, without logging in another account or scanning all groups.
    plugin = bot_data.get("music_plugin")
    account_manager = getattr(plugin, "accounts", None)
    for client in getattr(account_manager, "clients", ()) or ():
        try:
            if not client.is_connected():
                continue
            entity = await client.get_entity(user_id)
            if int(getattr(entity, "id", 0) or 0) != user_id:
                continue
            if bool(getattr(entity, "deleted", False)):
                cache[user_id] = (now_mono + 86400, "deleted")
                if sessions is not None:
                    async with sessions.begin() as db:
                        await db.execute(delete(WordGameScore).where(WordGameScore.user_id == user_id))
                        await db.execute(delete(GlobalUser).where(GlobalUser.user_id == user_id))
                logger.info("Removed deleted Telegram user %s from WordSeek scores", user_id)
                return None

            first_name = getattr(entity, "first_name", None) or ""
            last_name = getattr(entity, "last_name", None) or ""
            username = getattr(entity, "username", None)
            label = " ".join(part for part in (first_name, last_name) if part).strip()
            if not label:
                label = f"@{username}" if username else None
            if label:
                profile = {
                    "first_name": first_name,
                    "last_name": last_name,
                    "username": username,
                    "label": label,
                }
                cache[user_id] = (now_mono + 60, profile)
                if sessions is not None:
                    current = datetime.now(UTC)
                    async with sessions.begin() as db:
                        saved = await db.get(GlobalUser, user_id)
                        if saved is None:
                            db.add(GlobalUser(
                                user_id=user_id,
                                username=username,
                                first_name=first_name,
                                last_name=last_name,
                                is_bot=bool(getattr(entity, "bot", False)),
                                seen_in_private=False,
                                seen_in_groups=True,
                                first_seen=current,
                                last_seen=current,
                            ))
                        else:
                            saved.username = username
                            saved.first_name = first_name
                            saved.last_name = last_name
                            saved.last_seen = current
                return label
        except (ValueError, TypeError, KeyError):
            # No access hash for this ID in this account's session cache.
            continue
        except Exception:
            logger.debug("Music account could not resolve WordSeek user %s", user_id, exc_info=True)


    # First try the Bot API in every group where this player actually earned
    # WordSeek points, not merely the group where /wordrank was requested.
    if sessions is not None:
        try:
            async with sessions() as db:
                scored_chats = await db.scalars(
                    select(WordGameScore.chat_id)
                    .where(WordGameScore.user_id == user_id)
                    .group_by(WordGameScore.chat_id)
                    .order_by(func.max(WordGameScore.created_at).desc())
                    .limit(12)
                )
                chat_ids = [int(value) for value in scored_chats]
        except Exception:
            logger.debug("Could not load WordSeek score groups for user %s", user_id, exc_info=True)
            chat_ids = []
    else:
        chat_ids = []

    for lookup_chat_id in dict.fromkeys([chat_id, *chat_ids]):
        try:
            member = await context.bot.get_chat_member(lookup_chat_id, user_id)
            user = member.user
            label = user.full_name or getattr(user, "username", None)
            if label:
                profile = {
                    "first_name": getattr(user, "first_name", "") or "",
                    "last_name": getattr(user, "last_name", "") or "",
                    "username": getattr(user, "username", None),
                    "label": label,
                }
                cache[user_id] = (now_mono + 60, profile)
                return label
        except Exception:
            continue

    # Fall back to XYRON's durable profile index and recent group history.
    if sessions is not None:
        try:
            from app.services.group_history import GroupMessage

            async with sessions() as db:
                profile = await db.execute(
                    select(
                        GlobalUser.first_name,
                        GlobalUser.last_name,
                        GlobalUser.username,
                    ).where(GlobalUser.user_id == user_id)
                )
                found = profile.first()
                if found:
                    first_name, last_name, username = found
                    label = " ".join(part for part in (first_name, last_name) if part).strip()
                    if label:
                        cache[user_id] = (now_mono + 60, {"label": label})
                        return label
                    if username:
                        label = f"@{username}"
                        cache[user_id] = (now_mono + 60, {"label": label})
                        return label

                row = await db.execute(
                    select(GroupMessage.display_name, GroupMessage.username)
                    .where(GroupMessage.user_id == user_id)
                    .order_by(GroupMessage.sent_at.desc())
                    .limit(1)
                )
                history_profile = row.first()
            if history_profile:
                display_name, username = history_profile
                label = display_name or (f"@{username}" if username else None)
                if label:
                    cache[user_id] = (now_mono + 60, {"label": label})
                    return label
        except Exception:
            logger.debug("Could not resolve WordSeek leaderboard profile for user %s", user_id, exc_info=True)

    # Telegram profile links still work even when no display name is exposed.
    fallback = f"User {user_id}"
    cache[user_id] = (now_mono + 30, {"label": fallback})
    return fallback

async def _ranking_text(context, chat_id: int, period: str, scope: str, length: int) -> str:
    rows = await _games(context).leaderboard(
        chat_id if scope == "chat" else None, period=period, length=length
    )
    title = (
        f"🏆 <b>WordSeek leaderboard</b>\n"
        f"📅 {dict(day='Daily', week='Weekly', month='Monthly', all='All time')[period]}"
        f"  ·  🌐 {'This chat' if scope == 'chat' else 'Global'}"
        f"  ·  🔤 {length}-letter"
    )
    if not rows:
        return title + "\n\nNo scores for these filters yet."
    names = []
    deleted_found = False
    for user_id, points in rows:
        label = await _ranking_name(context, chat_id, user_id)
        if label is None:
            deleted_found = True
            continue
        position = len(names) + 1
        names.append(
            f'{position}. <a href="tg://user?id={user_id}">{escape(label)}</a> — <b>{points}</b> points'
        )

    # If a deleted account was purged, refill the top ten from the updated scores.
    if deleted_found:
        refreshed = await _games(context).leaderboard(
            chat_id if scope == "chat" else None, period=period, length=length
        )
        names = []
        for user_id, points in refreshed:
            label = await _ranking_name(context, chat_id, user_id)
            if label is None:
                continue
            position = len(names) + 1
            names.append(
                f'{position}. <a href="tg://user?id={user_id}">{escape(label)}</a> — <b>{points}</b> points'
            )
    return title + "\n\n" + ("\n".join(names) if names else "No active players for these filters yet.")


async def _send_wordrank(target, context, period="all", scope="chat", length=4):
    chat = target.chat
    if not chat:
        return
    context.user_data["wordrank_filters"] = (period, scope, length)
    body = await _ranking_text(context, chat.id, period, scope, length)
    await target.reply_text(
        body,
        parse_mode="HTML",
        reply_markup=_ranking_keyboard(period, scope, length),
    )


async def wordstate_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _wordseek_enabled(update, context):
        return
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user:
        return
    state = await _games(context).player_state(None, user.id)
    rank = f"#{state['rank']} of {state['players']}" if state["rank"] is not None else "Unranked"
    await message.reply_text(
        "🧩 <b>YOUR WORDSEEK STATE</b>\n\n"
        f"🏆 Global rank: <b>{rank}</b>\n"
        f"⭐ Total points: <b>{state['points']}</b>\n"
        f"✅ Words solved: <b>{state['wins']}</b>\n\n"
        "Use /wordrank to open the full leaderboard.",
        parse_mode="HTML",
    )


async def wordrank_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _wordseek_enabled(update, context):
        return
    await _send_wordrank(update.effective_message, context)


async def wordrank_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    if not await _wordseek_enabled(update, context):
        await query.answer()
        return
    await query.answer()
    parts = query.data.split(":")
    if len(parts) != 3 or parts[0] != "wr":
        return
    period, scope, length = context.user_data.get("wordrank_filters", ("all", "chat", 4))
    if parts[1] == "p" and parts[2] in {"day", "week", "month", "all"}:
        period = parts[2]
    elif parts[1] == "s" and parts[2] in {"chat", "global"}:
        scope = parts[2]
    elif parts[1] == "l" and parts[2] in {"4", "5", "6"}:
        length = int(parts[2])
    else:
        return
    context.user_data["wordrank_filters"] = (period, scope, length)
    chat = update.effective_chat
    if not chat:
        return
    body = await _ranking_text(context, chat.id, period, scope, length)
    await query.edit_message_text(
        body,
        parse_mode="HTML",
        reply_markup=_ranking_keyboard(period, scope, length),
    )
