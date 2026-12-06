"""Group-scoped 7-day giveaway and Top 10 leaderboard."""

from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from html import escape
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont, ImageOps
from sqlalchemy import select
from telegram import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.core.permissions import AuthorizationError, require_admin_access
from app.database.models import GroupPolicy
from app.services.group_policy import GroupPolicyRepository, _POLICY_CACHE
from app.services.image_fonts import font_for_text

DURATION = timedelta(days=7)
PRIZE_LABELS = ("1 Month Premium", "₹150", "50 Telegram Stars")
logger = logging.getLogger(__name__)


def _repo(context):
    return GroupPolicyRepository(context.application.bot_data["sessions"])


def _now():
    return datetime.now(UTC)


def _parse_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (TypeError, ValueError):
        return None


def _remaining(end):
    seconds = max(0, int((end - _now()).total_seconds()))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    return f"{days}d {hours}h {seconds // 60}m"


def _score(entry):
    try:
        return max(0.0, float(entry.get("score", 0)))
    except (TypeError, ValueError):
        return 0.0


def _leaderboard(state):
    members = state.get("members", {})
    if not isinstance(members, dict):
        return []
    rows = []
    for uid, data in members.items():
        if isinstance(data, dict):
            try:
                rows.append((int(uid), data))
            except (TypeError, ValueError):
                continue
    return sorted(rows, key=lambda item: (-_score(item[1]), str(item[1].get("name", "")).casefold(), item[0]))


def _display_name(value):
    name = unicodedata.normalize("NFKC", str(value or "")).strip()
    name = "".join(c for c in name if c.isprintable() and unicodedata.category(c) not in {"So", "Cs"})
    return name or "Member"


def _font(size, bold=False):
    return font_for_text("XYRON", size, bold)


def _fit(draw, value, width, size, bold=True):
    while size > 12:
        font = _font(size, bold)
        if draw.textbbox((0, 0), value, font=font)[2] <= width:
            return font
        size -= 1
    return _font(12, bold)


async def _profile_photo_bytes(context, user_id):
    try:
        photos = await context.bot.get_user_profile_photos(user_id=user_id, limit=1)
        if not photos.photos:
            return None
        file = await context.bot.get_file(photos.photos[0][-1].file_id)
        return bytes(await file.download_as_bytearray())
    except (TelegramError, OSError, ValueError):
        logger.debug("Unable to fetch giveaway avatar for %s", user_id, exc_info=True)
        return None


def _avatar(image, box, name, raw, rank):
    x1, y1, x2, y2 = box
    size = x2 - x1
    avatar = None
    if raw:
        try:
            avatar = ImageOps.fit(Image.open(BytesIO(raw)).convert("RGB"), (size, size), method=Image.Resampling.LANCZOS)
        except (OSError, ValueError):
            pass
    if avatar is None:
        avatar = Image.new("RGB", (size, size), ((235, 190, 80), (170, 190, 215), (195, 135, 95))[min(rank - 1, 2)])
        d = ImageDraw.Draw(avatar)
        initials = "".join(p[0] for p in name.split()[:2] if p)[:2].upper() or "?"
        f = _font(28, True)
        b = d.textbbox((0, 0), initials, font=f)
        d.text(((size - b[2]) / 2, (size - (b[3] - b[1])) / 2 - b[1]), initials, fill=(20, 25, 42), font=f)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    image.paste(avatar, (x1, y1), mask)
    ImageDraw.Draw(image).ellipse(box, outline=((255, 208, 91), (205, 216, 235), (205, 143, 94))[min(rank - 1, 2)], width=5)


def _render_leaderboard(group_title, state, entries, ends_at, active, avatars):
    width, height = 1080, 1900
    image = Image.new("RGB", (width, height), (12, 16, 34))
    px = image.load()
    for y in range(height):
        t = y / (height - 1)
        color = (int(12 + 13*t), int(16 + 5*t), int(34 + 28*t))
        for x in range(width):
            px[x, y] = color
    d = ImageDraw.Draw(image)
    white, muted = (247, 247, 250), (171, 181, 204)
    gold, silver, bronze = (255, 218, 133), (221, 231, 246), (224, 166, 126)
    d.text((540, 65), "XYRON", font=_font(27, True), fill=(151, 164, 205), anchor="mm")
    d.text((540, 130), "WEEKLY GIVEAWAY", font=_font(54, True), fill=white, anchor="mm")
    d.text((540, 183), _remaining(ends_at) + " LEFT" if active else "GIVEAWAY ENDED · FINAL RESULTS", font=_font(23, True), fill=(123, 239, 183) if active else gold, anchor="mm")
    d.text((540, 222), group_title[:55], font=_fit(d, group_title[:55], 900, 22, True), fill=muted, anchor="mm")
    # Three prize panels.
    cards = [
        ((80, 260, 1000, 390), gold, "1ST PRIZE", "1 MONTH TELEGRAM PREMIUM"),
        ((80, 410, 520, 535), silver, "2ND PRIZE", "₹150"),
        ((560, 410, 1000, 535), bronze, "3RD PRIZE", "50 TELEGRAM STARS"),
    ]
    for box, accent, label, prize in cards:
        d.rounded_rectangle(box, radius=25, fill=(27, 32, 54), outline=accent, width=3)
        x1, y1, x2, y2 = box
        d.text((x1 + 25, y1 + 30), label, font=_font(19, True), fill=accent)
        d.text(((x1+x2)//2, y1 + 82), prize, font=_fit(d, prize, x2-x1-45, 29, True), fill=white, anchor="mm")
    d.text((540, 590), "TOP 3 · PODIUM", font=_font(30, True), fill=white, anchor="mm")
    podium = [(70, 635, 370, 1050), (390, 635, 690, 1050), (710, 635, 1010, 1050)]
    accents = (gold, silver, bronze)
    for i, box in enumerate(podium):
        x1, y1, x2, y2 = box
        rank = i + 1
        d.rounded_rectangle(box, radius=25, fill=(34, 34, 52), outline=accents[i], width=3)
        d.text(((x1+x2)//2, y1+38), ("1ST", "2ND", "3RD")[i], font=_font(28, True), fill=accents[i], anchor="mm")
        if i < len(entries):
            uid, data = entries[i]
            name, score, raw = _display_name(data.get("name")), _score(data), avatars.get(uid)
        else:
            uid, name, score, raw = None, "OPEN SPOT", 0, None
        _avatar(image, ((x1+x2-132)//2, y1+75, (x1+x2-132)//2+132, y1+207), name, raw, rank)
        d = ImageDraw.Draw(image)
        d.text(((x1+x2)//2, y1+255), name[:25], font=_fit(d, name[:25], 260, 22), fill=white, anchor="mm")
        d.text(((x1+x2)//2, y1+315), f"{score:,.1f}" if uid else "—", font=_font(35, True), fill=accents[i], anchor="mm")
        d.text(((x1+x2)//2, y1+355), "POINTS", font=_font(16, True), fill=muted, anchor="mm")
    d.text((540, 1110), "TOP 10 LEADERBOARD", font=_font(29, True), fill=white, anchor="mm")
    for rank in range(4, 11):
        y = 1150 + (rank-4)*91
        d.rounded_rectangle((80, y, 1000, y+75), radius=17, fill=(25, 31, 50), outline=(63, 73, 103), width=1)
        d.text((112, y+38), f"#{rank}", font=_font(22, True), fill=muted, anchor="lm")
        if rank-1 < len(entries):
            uid, data = entries[rank-1]
            name, score = _display_name(data.get("name")), _score(data)
            raw = avatars.get(uid)
        else:
            name, score, raw = "OPEN SPOT", 0, None
        _avatar(image, (180, y+10, 235, y+65), name, raw, rank)
        d = ImageDraw.Draw(image)
        d.text((260, y+38), name[:32], font=_fit(d, name[:32], 500, 20), fill=white, anchor="lm")
        d.text((965, y+38), f"{score:,.1f} pts" if rank-1 < len(entries) else "—", font=_font(19, True), fill=muted, anchor="rm")
    d.text((540, 1810), "REPLY +1 POINT  ·  STANDALONE TEXT +0.5 POINT", font=_font(18, True), fill=muted, anchor="mm")
    d.text((540, 1850), "Only messages in this group count · Join first", font=_font(18, True), fill=(137, 150, 178), anchor="mm")
    out = BytesIO()
    image.save(out, format="PNG", optimize=True)
    out.seek(0)
    out.name = "xyron-weekly-giveaway.png"
    return out


async def _state(context, chat_id):
    value = (await _repo(context).get(chat_id)).get("giveaway", {})
    if not isinstance(value, dict):
        return {}

    # Shorten any already-running 30-day event to the new seven-day limit.
    # This makes the duration change apply to existing active giveaways too.
    if value.get("active"):
        started = _parse_time(value.get("started_at"))
        current_end = _parse_time(value.get("ends_at"))
        if started:
            seven_day_end = started + DURATION
            if current_end is None or current_end > seven_day_end:
                value["ends_at"] = seven_day_end.isoformat()
                if _now() >= seven_day_end:
                    value["active"] = False
                    value["ended_at"] = seven_day_end.isoformat()
                await _save(context, chat_id, value)
    return value


async def _save(context, chat_id, state):
    await _repo(context).set_value(chat_id, "giveaway", state)


async def _clear_legacy_giveaways(context):
    """Run the one-time legacy cleanup without wiping later independent group events."""
    repo = _repo(context)
    marker = (await repo.get(0)).get("giveaway_v2_migrated")
    if marker:
        return
    sessions = context.application.bot_data["sessions"]
    async with sessions.begin() as session:
        rows = (await session.execute(select(GroupPolicy))).scalars().all()
        for row in rows:
            policy = dict(row.policy or {})
            changed = False
            for key in ("giveaway", "global_giveaway"):
                if key in policy:
                    policy.pop(key, None)
                    changed = True
            if changed:
                row.policy = policy
                row.updated_at = _now()
    _POLICY_CACHE.clear()
    await repo.set_value(0, "giveaway_v2_migrated", True)


async def _fetch_channel_membership(context, channel, user_id):
    """Return (is_member, request_succeeded), with a hard upper bound on API wait."""
    try:
        member = await asyncio.wait_for(
            context.bot.get_chat_member(channel, user_id),
            timeout=10.0,
        )
    except (TelegramError, TimeoutError):
        logger.warning("Giveaway channel membership lookup failed for user %s", user_id)
        return False, False
    return (
        member.status in {"member", "administrator", "creator"}
        or bool(getattr(member, "is_member", False)),
        True,
    )


async def _channel_member(context, user_id, *, force_refresh=False):
    """Cache Telegram membership checks and coalesce concurrent lookups per user."""
    channel = getattr(context.application.bot_data["settings"], "music_channel", "@xyronschannel")
    key = (str(channel).casefold(), int(user_id))
    bot_data = context.application.bot_data
    cache = bot_data.setdefault("giveaway_channel_membership_cache", {})
    inflight = bot_data.setdefault("giveaway_channel_membership_inflight", {})
    now = time.monotonic()

    cached = cache.get(key)
    if not force_refresh and cached and cached[0] > now:
        return bool(cached[1])

    task = inflight.get(key)
    if task is None or task.done():
        task = asyncio.create_task(_fetch_channel_membership(context, channel, user_id))
        inflight[key] = task

    try:
        is_member, request_succeeded = await asyncio.shield(task)

        # Successful membership results are safe to reuse briefly. A negative
        # result has a shorter TTL so newly joined users are recognized quickly.
        # Transient API failures are cached for only 2 seconds to avoid request storms.
        ttl = 300.0 if is_member else (15.0 if request_succeeded else 3.0)
        cache[key] = (time.monotonic() + ttl, is_member)

        if len(cache) > 5000:
            expired = [item for item, value in cache.items() if value[0] <= time.monotonic()]
            for item in expired[:1000]:
                cache.pop(item, None)
            while len(cache) > 5000:
                cache.pop(next(iter(cache)))

        return is_member
    finally:
        if task.done() and inflight.get(key) is task:
            inflight.pop(key, None)


async def _eligible_group(context, chat):
    cache = context.application.bot_data.setdefault("giveaway_group_cache", {})
    now = _now().timestamp()
    cached = cache.get(chat.id)
    if cached and now - cached[0] < 300:
        return bool(cached[1])
    try:
        count = await context.bot.get_chat_member_count(chat.id)
        bot_member = await context.bot.get_chat_member(chat.id, context.bot.id)
        ok = count >= 30 and bot_member.status in {"member", "administrator", "creator"}
    except TelegramError:
        ok = False
    cache[chat.id] = (now, ok)
    return ok


def _join_keyboard(context, chat_id):
    channel = getattr(context.application.bot_data["settings"], "music_channel", "@xyronschannel")
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 Join XYRON Channel", url="https://t.me/" + str(channel).lstrip("@"))],
        [InlineKeyboardButton("✅ Joined — Confirm", callback_data=f"giveaway:join:{chat_id}")],
    ])


async def _prompt_channel(context, user_id, chat_id):
    await context.bot.send_message(
        user_id,
        "⚠️ Join @xyronschannel, then tap Joined — Confirm to activate your points.",
        reply_markup=_join_keyboard(context, chat_id),
    )


async def _send_board(message, context, chat, state):
    ends = _parse_time(state.get("ends_at")) or _now()
    active = bool(state.get("active")) and _now() < ends
    entries = _leaderboard(state)[:10]
    avatars = {uid: await _profile_photo_bytes(context, uid) for uid, _ in entries}
    await message.reply_photo(
        photo=_render_leaderboard(chat.title or "XYRON group", state, entries, ends, active, avatars),
        caption=f"🎁 {escape(chat.title or 'Group')} — GIVEAWAY LEADERBOARD\n🏆 1 Month Premium · ₹150 · 50 Telegram Stars",
        parse_mode="HTML",
    )


async def giveaway_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query, user = update.callback_query, update.effective_user
    if not query or not user:
        return
    match = re.fullmatch(r"giveaway:join:(-?\d+)", query.data or "")
    if not match:
        return
    chat_id = int(match.group(1))
    state = await _state(context, chat_id)
    ends = _parse_time(state.get("ends_at"))
    if not state.get("active") or not ends or _now() >= ends:
        await query.answer("This giveaway has ended.", show_alert=True)
        return
    if not await _channel_member(context, user.id, force_refresh=True):
        await query.answer("Join XYRON's channel first.", show_alert=True)
        try:
            await _prompt_channel(context, user.id, chat_id)
        except TelegramError:
            pass
        return
    members = state.setdefault("members", {})
    key = str(user.id)
    entry = members.get(key)
    if not isinstance(entry, dict):
        entry = {"name": user.full_name, "username": user.username, "score": 0.0,
                 "joined_at": _now().isoformat(), "groups": [chat_id], "risk": 0,
                 "flags": [], "recent": [], "last_text": "", "last_at": 0,
                 "messages": 0, "replies": 0, "distinct_replies": [], "alerted": False}
        members[key] = entry
        confirmation = "✅ You're registered for this group's 7-day giveaway!"
    else:
        confirmation = "✅ Membership confirmed. Your existing points are active."
    entry.update(channel_ok=True, channel_checked_at=_now().timestamp(), channel_prompted=False,
                 name=user.full_name, username=user.username)
    await _save(context, chat_id, state)
    await query.answer("Registered. Point counting is active.", show_alert=True)
    try:
        await query.edit_message_text(confirmation)
    except TelegramError:
        pass


async def global_giveaway_dm_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message, user = update.effective_message, update.effective_user
    if not message or not user:
        return
    await message.reply_text("Giveaways are now group-specific. Use /gw start in the group where you want to run one, and /prize in that same group.")


async def giveaway_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or chat.type not in {Chat.GROUP, Chat.SUPERGROUP} or not user or user.is_bot:
        return
    text = (message.text or "").strip()
    if not text:
        return
    command = re.sub(r"\s+", " ", text.casefold()).strip()
    command = re.sub(r"^/(gw|prize)(?:@\w+)?", lambda m: "/" + m.group(1), command)

    if command.startswith("/gw"):
        if command == "/gw start":
            settings = context.application.bot_data["settings"]
            if not settings.is_owner(user.id):
                await message.reply_text("🔒 Only the XYRON owner can start or end a giveaway.")
                return
            if not await _eligible_group(context, chat):
                await message.reply_text("This group must have at least 30 members and XYRON must be present.")
                return
            # Clear all historical giveaway blobs, including the old global scores.
            # Daily leaderboard state and all other policy data remain untouched.
            await _clear_legacy_giveaways(context)
            started = _now()
            state = {"active": True, "scope": "group", "chat_id": chat.id,
                     "group_title": chat.title or "Group", "started_at": started.isoformat(),
                     "ends_at": (started + DURATION).isoformat(), "members": {}}
            await _save(context, chat.id, state)
            await message.reply_text(
                "🎉 GROUP GIVEAWAY STARTED\nDuration: 7 days\n"
                "Prizes: 1 Month Premium · ₹150 · 50 Telegram Stars\n"
                "Scoring: reply +1 · standalone text +0.5\n"
                "Only messages in this group count. Old giveaway scores have been permanently cleared; daily leaderboard data is untouched."
            )
            return
        if command == "/gw end":
            if not context.application.bot_data["settings"].is_owner(user.id):
                await message.reply_text("🔒 Only the XYRON owner can end this giveaway.")
                return
            state = await _state(context, chat.id)
            if not state.get("active"):
                await message.reply_text("There is no active giveaway in this group.")
                return
            state["active"] = False
            state["ended_at"] = _now().isoformat()
            await _save(context, chat.id, state)
            await message.reply_text("🏁 This group's giveaway has ended.")
            return
        state = await _state(context, chat.id)
        action = command.partition(" ")[2].strip()
        if action == "reset":
            if not context.application.bot_data["settings"].is_owner(user.id):
                await message.reply_text("🔒 Only the XYRON owner can reset giveaway points.")
                return
            if not state:
                await message.reply_text("There is no giveaway ranking in this group.")
                return
            for entry in state.get("members", {}).values():
                if isinstance(entry, dict):
                    entry["score"] = 0.0
            await _save(context, chat.id, state)
            await message.reply_text("✅ This group's giveaway points have been reset. Participants and giveaway status are unchanged.")
            return
        if action == "suspicious":
            if not context.application.bot_data["settings"].is_owner(user.id):
                await message.reply_text("🔒 Giveaway review is owner-only.")
                return
            flagged = [
                (uid, data) for uid, data in state.get("members", {}).items()
                if isinstance(data, dict) and int(data.get("risk", 0)) >= 20
            ]
            flagged.sort(key=lambda item: -int(item[1].get("risk", 0)))
            if not flagged:
                await message.reply_text("No participants currently meet the suspicious-activity review threshold.")
                return
            lines = ["🔎 GROUP GIVEAWAY REVIEW"]
            for uid, data in flagged[:15]:
                lines.append(
                    f"\\n{data.get('name', uid)} · ID {uid}\\n"
                    f"Risk {data.get('risk', 0)}/100 · Messages {data.get('messages', 0)}\\n"
                    f"Signals: {', '.join(data.get('flags', [])[-4:])}"
                )
            await message.reply_text("\\n".join(lines))
            return
        if action == "status":
            ends = _parse_time(state.get("ends_at")) or _now()
            live = bool(state.get("active")) and _now() < ends
            await message.reply_text(
                f"GROUP GIVEAWAY: {'LIVE' if live else 'ENDED'}\\n"
                f"Participants: {len(state.get('members', {}))}\\n"
                f"Ends: {ends:%d %b %Y, %H:%M UTC}\\n"
                "Commands: /gw start, /gw end, /gw suspicious, /gw reset, /prize"
            )
            return
        if not state.get("active"):
            await message.reply_text("🎁 No giveaway is live in this group. The owner can start one with /gw start.")
        elif str(user.id) in state.get("members", {}):
            await message.reply_text("✅ You're registered. Only this group's messages count.")
        else:
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🎁 Join This Group Giveaway", callback_data=f"giveaway:join:{chat.id}")]])
            await message.reply_text(
                "🎁 <b>XYRON GROUP GIVEAWAY</b>\nJoin once; only messages in this group count. "
                "XYRON channel membership is required.",
                parse_mode="HTML", reply_markup=keyboard,
            )
        return

    if command == "/prize":
        state = await _state(context, chat.id)
        if not state:
            await message.reply_text("No giveaway has been started in this group yet.")
            return
        await _send_board(message, context, chat, state)
        return

    if text.startswith("/") or not await _eligible_group(context, chat):
        return
    state = await _state(context, chat.id)
    if not state.get("active"):
        return
    ends = _parse_time(state.get("ends_at"))
    if not ends or _now() >= ends:
        state["active"] = False
        state["ended_at"] = _now().isoformat()
        await _save(context, chat.id, state)
        return
    entry = state.get("members", {}).get(str(user.id))
    if not isinstance(entry, dict) or entry.get("disqualified"):
        return
    now = _now().timestamp()
    channel_ok = await _channel_member(context, user.id)
    entry["channel_checked_at"] = now
    entry["channel_ok"] = channel_ok
    if not channel_ok:
        if not entry.get("channel_prompted"):
            entry["channel_prompted"] = True
            await _save(context, chat.id, state)
            try:
                await _prompt_channel(context, user.id, chat.id)
            except TelegramError:
                logger.info("Unable to DM giveaway channel reminder for user %s", user.id)
        else:
            await _save(context, chat.id, state)
        return

    normalized = re.sub(r"\s+", " ", text).casefold()
    recent = [x for x in entry.get("recent", []) if now - float(x.get("at", 0)) <= 120]
    flags = list(entry.get("flags", []))
    risk = int(entry.get("risk", 0))
    repeated = normalized == entry.get("last_text") and now - float(entry.get("last_at", 0)) < 120
    if repeated:
        risk = min(100, risk + 12)
        flags.append("Repeated identical messages")
    if len(recent) >= 12:
        risk = min(100, risk + 8)
        flags.append("High message rate")
    reply = message.reply_to_message
    genuine_reply = bool(reply and reply.from_user and not reply.from_user.is_bot and reply.from_user.id != user.id)
    if genuine_reply:
        entry["replies"] = int(entry.get("replies", 0)) + 1
        peers = list(entry.get("distinct_replies", []))
        if reply.from_user.id not in peers:
            peers.append(reply.from_user.id)
        entry["distinct_replies"] = peers[-50:]
    if int(entry.get("messages", 0)) >= 18 and int(entry.get("replies", 0)) == 0:
        risk = min(100, risk + 10)
        flags.append("Extended activity without replying to others")
    if int(entry.get("messages", 0)) >= 30 and len(entry.get("distinct_replies", [])) < 2:
        risk = min(100, risk + 5)
        flags.append("Conversation limited to fewer than two other members")
    isolated = int(entry.get("messages", 0)) >= 18 and int(entry.get("replies", 0)) == 0
    rapid_unanswered = len(recent) >= 12 and not genuine_reply
    increment = 0.0 if (repeated or isolated or rapid_unanswered) else (1.0 if genuine_reply else 0.5)
    entry["score"] = round(_score(entry) + increment, 1)
    entry["messages"] = int(entry.get("messages", 0)) + 1
    entry["groups"] = [chat.id]
    entry["recent"] = (recent + [{"at": now, "text": normalized[:160], "group": chat.id}])[-30:]
    entry["last_text"], entry["last_at"] = normalized[:500], now
    entry["name"], entry["username"], entry["risk"] = user.full_name, user.username, risk
    entry["flags"] = list(dict.fromkeys(flags))[-12:]

    fraud = risk >= 90 and int(entry.get("messages", 0)) >= 40 and repeated and rapid_unanswered and isolated and len(entry.get("distinct_replies", [])) < 2
    if fraud:
        entry["disqualified"] = True
        entry["disqualified_at"] = _now().isoformat()
        entry["disqualification_reason"] = "Repeated identical messages, sustained rapid unanswered activity, and no genuine conversation."
        entry["score"] = 0.0
        await _save(context, chat.id, state)
        for owner_id in context.application.bot_data["settings"].owner_ids:
            try:
                await context.bot.send_message(owner_id, f"🚫 GROUP GIVEAWAY DISQUALIFICATION\nUser: {user.full_name} · ID {user.id}\nGroup: {chat.title} ({chat.id})\nRisk: {risk}/100")
            except TelegramError:
                logger.exception("Unable to notify owner about giveaway disqualification")
        return
    notify_review = risk >= 30 and not entry.get("alerted")
    if notify_review:
        entry["alerted"] = True
    await _save(context, chat.id, state)
    if notify_review:
        for owner_id in context.application.bot_data["settings"].owner_ids:
            try:
                await context.bot.send_message(owner_id, f"⚠️ GROUP GIVEAWAY REVIEW\nUser: {user.full_name} · ID {user.id}\nGroup: {chat.title} ({chat.id})\nRisk: {risk}/100\nSignals: {', '.join(entry['flags'][-4:])}")
            except TelegramError:
                logger.exception("Unable to notify owner about suspicious giveaway activity")
