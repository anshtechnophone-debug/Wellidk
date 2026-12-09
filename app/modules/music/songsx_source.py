"""Songsx-backed music search with durable Telegram-channel audio caching."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import unicodedata
from pathlib import Path
from urllib.parse import urlparse

from telethon.errors import FloodWaitError, UserAlreadyParticipantError
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import (
    GetBotCallbackAnswerRequest,
    ImportChatInviteRequest,
)
from telethon.tl.types import PeerChannel

log = logging.getLogger("xyron.music.songsx")


class SongsxSource:
    def __init__(self, bot_username: str, cache_channel_id: int | str, media_dir: Path, legacy_index: Path | None = None):
        self.bot_username = (bot_username or "Songsx_bot").lstrip("@")
        self.raw_cache_channel_id = int(cache_channel_id or 0)
        self.media_dir = Path(media_dir)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.playback_dir = self.media_dir / ".playback_tmp"
        self.playback_dir.mkdir(parents=True, exist_ok=True)
        for stale_file in self.playback_dir.iterdir():
            if stale_file.is_file():
                try:
                    stale_file.unlink()
                except OSError:
                    log.warning("Could not remove stale playback file %s", stale_file, exc_info=True)
        self._upload_tasks: dict[str, asyncio.Task] = {}
        self.index_path = self.media_dir / "songsx_cache.json"
        self.legacy_index = Path(legacy_index) if legacy_index else None
        self.index = self._load_index()
        self.pending: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._client_locks = {}
        self._peer_cache = {}
        self._background_uploads = set()
        self._cache_upload_locks: dict[str, asyncio.Lock] = {}

    def _load_index(self) -> dict:
        try:
            payload = json.loads(self.index_path.read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else {}
        except (OSError, json.JSONDecodeError):
            if self.legacy_index and self.legacy_index.is_file():
                try:
                    payload = json.loads(self.legacy_index.read_text(encoding="utf-8"))
                    if isinstance(payload, dict):
                        log.info("Loaded legacy Songsx cache index from %s", self.legacy_index)
                        return payload
                except (OSError, json.JSONDecodeError):
                    log.exception("Could not read legacy Songsx cache index")
                    raise
            log.warning("Songsx cache index is unavailable; starting with an empty index")
            return {}

    def _save_index(self) -> None:
        temporary = self.index_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(self.index, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary.replace(self.index_path)

    @staticmethod
    def _key(value: str) -> str:
        value = unicodedata.normalize("NFKC", str(value or "")).casefold()
        return re.sub(r"[^\w]+", " ", value, flags=re.UNICODE).strip()

    @staticmethod
    def _is_audio(message) -> bool:
        if getattr(message, "audio", None) or getattr(message, "voice", None):
            return True
        document = getattr(message, "document", None)
        mime = getattr(document, "mime_type", "") if document else ""
        return bool(mime and mime.lower().startswith("audio/"))

    async def _cache_peer(self, client):
        if not self.raw_cache_channel_id:
            raise RuntimeError("MUSIC_CACHE_CHANNEL_ID is not configured.")
        cache_key = (id(client), self.raw_cache_channel_id)
        if cache_key in self._peer_cache:
            return self._peer_cache[cache_key]
        marked_id = self.raw_cache_channel_id
        if marked_id <= -1000000000000:
            raw_id = -marked_id - 1000000000000
        else:
            raw_id = abs(marked_id)
            if marked_id > 0:
                marked_id = int("-100" + str(raw_id))
        try:
            peer = await client.get_input_entity(marked_id)
        except Exception:
            dialogs = await client.get_dialogs()
            entity = next(
                (d.entity for d in dialogs if getattr(d.entity, "id", None) == raw_id),
                None,
            )
            peer = await client.get_input_entity(entity or PeerChannel(raw_id))
        self._peer_cache[cache_key] = peer
        return peer

    async def _wait_for_keyboard(self, client, peer, after_id: int, timeout: float = 20):
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            messages = await client.get_messages(peer, limit=12)
            for message in sorted(messages, key=lambda item: item.id):
                if message.id > after_id and message.buttons:
                    return message
            await asyncio.sleep(0.35)
        raise TimeoutError("Songsx did not return selectable tracks in time.")

    async def _restore_from_channel(self, client, record: dict) -> str | None:
        """Download a temporary playback copy from the permanent Telegram cache."""
        message_id = record.get("cache_message_id")
        if not message_id:
            return None
        temporary = None
        try:
            peer = await self._cache_peer(client)
            message = await client.get_messages(peer, ids=int(message_id))
            if not message or not self._is_audio(message):
                return None
            safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", record.get("title", "track"))[:45] or "track"
            ext = getattr(getattr(message, "file", None), "ext", None) or ".mp3"
            destination = self.playback_dir / f"playback_{message_id}_{secrets.token_hex(5)}_{safe_name}{ext}"
            temporary = destination.with_suffix(destination.suffix + ".part")
            downloaded = await client.download_media(message, file=str(temporary))
            if not downloaded or not temporary.is_file() or temporary.stat().st_size < 10_000:
                temporary.unlink(missing_ok=True)
                return None
            temporary.replace(destination)
            return str(destination)
        except Exception:
            if temporary:
                temporary.unlink(missing_ok=True)
            log.exception("Could not restore cached track from the music cache channel")
            return None

    async def cleanup_legacy_cache(self, client) -> tuple[int, int]:
        """Delete old persistent audio only after verifying its Telegram copy."""
        checked = removed = 0
        seen = set()
        peer = await self._cache_peer(client)
        for record in self.index.values():
            old_path = record.get("path")
            message_id = record.get("cache_message_id")
            if not old_path or not message_id or old_path in seen:
                continue
            seen.add(old_path)
            checked += 1
            try:
                message = await client.get_messages(peer, ids=int(message_id))
                if not message or not self._is_audio(message):
                    continue
                candidate = Path(old_path).resolve()
                if candidate.parent != self.media_dir.resolve():
                    continue
                candidate.unlink(missing_ok=True)
                record.pop("path", None)
                removed += 1
            except Exception:
                log.warning("Could not verify/remove legacy music file %s", old_path, exc_info=True)
        if removed:
            self._save_index()
        log.info("Verified %s Telegram cache entries; removed %s legacy local audio files", checked, removed)
        return checked, removed

    async def cleanup_playback_file(self, path: str | None) -> bool:
        """Wait for any Telegram upload using this file, then delete the temporary copy."""
        if not path:
            return False
        try:
            candidate = Path(path).resolve()
            if candidate.parent != self.playback_dir.resolve():
                log.warning("Refusing to remove non-temporary music path: %s", candidate)
                return False
            task = self._upload_tasks.pop(str(candidate), None)
            if task:
                await asyncio.gather(task, return_exceptions=True)
            candidate.unlink(missing_ok=True)
            candidate.with_suffix(candidate.suffix + ".part").unlink(missing_ok=True)
            return True
        except OSError:
            log.warning("Could not remove temporary playback file %s", path, exc_info=True)
            return False

    async def cleanup_all_playback_files(self):
        """Drain channel uploads before removing all temporary playback files."""
        tasks = list(self._background_uploads)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._upload_tasks.clear()
        for path in self.playback_dir.iterdir():
            if path.is_file():
                try:
                    path.unlink()
                except OSError:
                    log.warning("Could not remove temporary music file %s", path, exc_info=True)

    def _client_lock(self, client):
        return self._client_locks.setdefault(id(client), asyncio.Lock())

    async def _search_one(self, query: str, client):
        """Search from one free account and keep its bot conversation exclusive until selection."""
        lock = self._client_lock(client)
        await lock.acquire()
        try:
            peer = await client.get_entity("@" + self.bot_username)
            sent = await client.send_message(peer, query)
            keyboard = await self._wait_for_keyboard(client, peer, sent.id, timeout=15)
            selected = next(
                (
                    (button, (getattr(button, "text", "") or "").strip())
                    for row in (keyboard.buttons or [])
                    for button in row
                    if getattr(button, "data", None) and (getattr(button, "text", "") or "").strip()
                ),
                None,
            )
            if not selected:
                lock.release()
                return None
            button, label = selected
            if " — " in label:
                title, artist = label.split(" — ", 1)
            elif " - " in label:
                title, artist = label.split(" - ", 1)
            else:
                title, artist = label, "Unknown artist"
            token = secrets.token_urlsafe(9).replace("-", "_")
            self.pending[token] = {
                "client": client,
                "peer": peer,
                "message_id": keyboard.id,
                "button_data": button.data,
                "query": query,
                "title": title.strip(),
                "artist": artist.strip(),
                "lock": lock,
            }
            return {
                "id": token,
                "name": title.strip(),
                "artist_name": artist.strip(),
                "duration": 0,
                "_source": "songsx",
                "_music_client": client,
            }
        except BaseException:
            if lock.locked():
                lock.release()
            raise

    async def _cached_channel_message(self, client, record):
        message_id = record.get("cache_message_id")
        if not message_id:
            return None
        try:
            peer = await self._cache_peer(client)
            message = await client.get_messages(peer, ids=int(message_id))
            return message if message and self._is_audio(message) else None
        except Exception:
            log.debug("Cached channel track could not be opened", exc_info=True)
            return None

    async def _find_cached_channel_track(self, client, query: str):
        """Find an exact title match in the cache channel even if the local index is missing."""
        try:
            peer = await self._cache_peer(client)
            query_key = self._key(query)
            async for message in client.iter_messages(peer, search=query, limit=30):
                if not self._is_audio(message):
                    continue
                caption = (getattr(message, "message", "") or "").strip()
                first_line = caption.splitlines()[0] if caption else ""
                if " — " in first_line:
                    title, artist = first_line.split(" — ", 1)
                elif " - " in first_line:
                    title, artist = first_line.split(" - ", 1)
                else:
                    title, artist = first_line, "Unknown artist"
                title_key = self._key(title)
                full_key = self._key(f"{title} {artist}")
                if query_key not in {title_key, full_key}:
                    continue
                duration = int(
                    getattr(getattr(message, "audio", None), "duration", 0) or 0
                )
                return {
                    "id": "cache_" + secrets.token_hex(5),
                    "name": title or query,
                    "artist_name": artist or "Unknown artist",
                    "duration": duration,
                    "_source": "cache",
                    "_audio_message": message,
                    "_music_client": client,
                    "_stream_context": {
                        "title": title or query,
                        "artist": artist or "Unknown artist",
                        "query": "cache",
                        "cache_message_id": int(message.id),
                    },
                }
        except Exception:
            log.debug("Cache-channel search failed for a free account", exc_info=True)
        return None

    async def search_first(self, query: str, clients: list) -> dict | None:
        """Race the channel cache lookup against Songsx search; never serialize them."""
        if not clients:
            raise RuntimeError("No free voice-player account is currently available.")

        cache_tasks = [
            asyncio.create_task(self._find_cached_channel_track(client, query))
            for client in clients
        ]
        search_tasks = [
            asyncio.create_task(self._search_one(query, client))
            for client in clients
        ]
        winner = None
        try:
            pending = set(cache_tasks + search_tasks)
            while pending:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                # Prefer a cache hit from this batch before considering a new
                # Songsx result. Cache lookup and Songsx search are concurrent.
                for task in done:
                    if task in cache_tasks:
                        try:
                            cached = task.result()
                        except Exception:
                            cached = None
                        if cached:
                            winner = cached
                            return winner
                for task in done:
                    if task in search_tasks:
                        try:
                            result = task.result()
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            log.debug("A music account search did not return a result", exc_info=True)
                            continue
                        if result:
                            winner = result
                            return winner
            return None
        finally:
            for task in cache_tasks + search_tasks:
                if not task.done():
                    task.cancel()
            results = await asyncio.gather(
                *(cache_tasks + search_tasks), return_exceptions=True
            )
            for task, result in zip(cache_tasks + search_tasks, results):
                if task in search_tasks and isinstance(result, dict) and result is not winner:
                    context = self.pending.pop(str(result.get("id", "")), None)
                    if context:
                        lock = context.get("lock")
                        if lock and lock.locked():
                            lock.release()

    async def _upload_to_cache(self, client, destination: Path, record: dict, context: dict):
        key = self._key(f"{context['title']} {context['artist']}")
        lock = self._cache_upload_locks.setdefault(key, asyncio.Lock())
        async with lock:
            try:
                # A second request may have uploaded this track while the first
                # request was downloading. Reuse that message instead of posting
                # a duplicate to the cache channel.
                existing = await self._find_cached_channel_track(
                    client, f"{context['title']} {context['artist']}"
                )
                if existing:
                    record["cache_message_id"] = existing.get("_stream_context", {}).get("cache_message_id")
                    self._save_index()
                    return
                cache_peer = await self._cache_peer(client)
                cache_message = await client.send_file(
                    cache_peer,
                    str(destination),
                    caption=f"{context['title']} — {context['artist']}"[:900],
                    force_document=False,
                )
                record["cache_message_id"] = getattr(cache_message, "id", None)
                self._save_index()
            except Exception:
                log.info("Background music cache upload failed", exc_info=True)

    async def _download_audio_to_cache(
        self, client, audio_message, destination: Path, temporary: Path,
        context: dict, duration: int,
    ) -> str:
        """Download a complete Telegram audio file before handing it to FFmpeg.

        PyTgCalls/FFmpeg can close FIFO inputs while probing or reconnecting.
        A completed local file gives FFmpeg a seekable, stable input and avoids
        starting a voice call against a producer that may still be opening.
        """
        try:
            # Never trust an old FIFO-era cache file as a complete source.
            # Telegram media downloads can fail transiently during DC migration
            # or when a file reference expires. Retry once with a freshly fetched
            # message so Telethon receives an up-to-date file reference.
            last_error = None
            for attempt in range(2):
                temporary.unlink(missing_ok=True)
                try:
                    downloaded = await client.download_media(
                        audio_message, file=str(temporary)
                    )
                    if (
                        not downloaded
                        or not temporary.is_file()
                        or temporary.stat().st_size < 10_000
                    ):
                        raise RuntimeError(
                            "Telegram returned an incomplete audio download."
                        )
                    break
                except FloodWaitError:
                    raise
                except Exception as exc:
                    last_error = exc
                    temporary.unlink(missing_ok=True)
                    if attempt:
                        raise
                    log.warning(
                        "Telegram music download failed on attempt 1; refreshing "
                        "the media message and retrying (%s)",
                        type(exc).__name__,
                        exc_info=True,
                    )
                    try:
                        peer_id = getattr(audio_message, "peer_id", None)
                        message_id = getattr(audio_message, "id", None)
                        if peer_id is not None and message_id is not None:
                            refreshed = await client.get_messages(
                                peer_id, ids=message_id
                            )
                            if refreshed and self._is_audio(refreshed):
                                audio_message = refreshed
                    except Exception:
                        log.debug(
                            "Could not refresh the Songsx audio message before retry",
                            exc_info=True,
                        )
                    await asyncio.sleep(1)
            if last_error is not None and (
                not temporary.is_file() or temporary.stat().st_size < 10_000
            ):
                raise last_error
            temporary.replace(destination)

            record = {
                "title": context["title"],
                "artist": context["artist"],
                "duration": duration,
                "cache_message_id": context.get("cache_message_id"),
            }
            for alias in (
                context["title"],
                f"{context['title']} {context['artist']}",
            ):
                alias_key = self._key(alias)
                if alias_key:
                    self.index[alias_key] = record
            self._save_index()

            if not record["cache_message_id"]:
                upload_task = asyncio.create_task(
                    self._upload_to_cache(client, destination, record, context),
                    name=f"xyron-music-cache-upload-{destination.stem}",
                )
                self._background_uploads.add(upload_task)
                self._upload_tasks[str(destination.resolve())] = upload_task
                upload_task.add_done_callback(self._background_uploads.discard)
            return str(destination)
        finally:
            temporary.unlink(missing_ok=True)

    def discard_selection(self, track: dict | None):
        """Release an unconsumed search result if the requesting command is cancelled."""
        if not track:
            return
        context = self.pending.pop(str(track.get("id", "")), None)
        if context:
            lock = context.get("lock")
            if lock and lock.locked():
                lock.release()

    @staticmethod
    def _channel_invite_target(url: str) -> tuple[str, str] | None:
        """Accept only Telegram channel invite/public-channel links from Songsx."""
        try:
            parsed = urlparse(str(url or "").strip())
        except ValueError:
            return None
        if (parsed.hostname or "").lower() not in {"t.me", "www.t.me", "telegram.me"}:
            return None
        path = parsed.path.strip("/")
        if path.startswith("+") and len(path) > 1:
            return "invite", path[1:]
        if path.startswith("joinchat/"):
            invite_hash = path.split("/", 1)[1].strip("/")
            return ("invite", invite_hash) if invite_hash else None
        parts = [part for part in path.split("/") if part]
        if len(parts) == 1 and parts[0].lower() not in {"c", "s", "share"}:
            username = parts[0].lstrip("@")
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,}", username):
                return "public", username
        return None

    async def _join_required_channel(self, client, url: str) -> bool:
        """Join a public or invite-only Telegram channel, with one short flood-wait retry."""
        target = self._channel_invite_target(url)
        if not target:
            return False
        kind, value = target
        request = (
            ImportChatInviteRequest(value)
            if kind == "invite"
            else JoinChannelRequest(value)
        )
        for attempt in range(2):
            try:
                await client(request)
                log.info("Joined a Songsx-required Telegram channel (%s)", kind)
                return True
            except UserAlreadyParticipantError:
                return True
            except FloodWaitError as exc:
                wait_seconds = int(getattr(exc, "seconds", 0) or 0)
                if attempt or wait_seconds > 8:
                    log.warning(
                        "Songsx channel join deferred by Telegram flood wait (%ss)",
                        wait_seconds,
                    )
                    return False
                await asyncio.sleep(max(1, wait_seconds))
            except Exception:
                log.info("Could not join a Songsx-required Telegram channel", exc_info=True)
                return False
        return False

    async def resolve_selected(self, track: dict) -> dict:
        """Resolve Songsx selection while checking the channel cache concurrently."""
        if track.get("_cached_path") or track.get("_audio_message"):
            return track
        token = str(track.get("id", ""))
        context = self.pending.get(token)
        if not context:
            raise RuntimeError("The selected track is no longer available. Please try again.")

        client, peer = context["client"], context["peer"]
        lock = context.get("lock")

        async def resolve_songsx():
            active_lock = lock or self._client_lock(client)
            acquired_here = False
            if lock is None:
                await active_lock.acquire()
                acquired_here = True
            try:
                baseline = await client.get_messages(peer, limit=1)
                baseline_id = baseline[0].id if baseline else context["message_id"]
                initial_key = (context["message_id"], context["button_data"])
                action_attempts = {initial_key: 1}
                await client(GetBotCallbackAnswerRequest(
                    peer=peer, msg_id=context["message_id"], data=context["button_data"]
                ))

                # Songsx can answer with an audio message, a channel-join URL,
                # or a "check subscription" callback. Advance that flow using
                # the first actionable button only; never join arbitrary sites.
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 40
                last_progress = loop.time()
                interactions = 1
                joined_channels = 0
                audio_message = None

                while loop.time() < deadline and interactions < 10:
                    recent = await client.get_messages(peer, limit=20)
                    recent = sorted(recent, key=lambda item: item.id)

                    for item in reversed(recent):
                        if item.id != context["message_id"] and item.id <= baseline_id:
                            continue
                        if self._is_audio(item):
                            audio_message = item
                            break
                    if audio_message:
                        break

                    action = None
                    now = loop.time()
                    for item in reversed(recent):
                        if item.id != context["message_id"] and item.id <= baseline_id:
                            continue
                        for row in (item.buttons or []):
                            for button in row:
                                label = (getattr(button, "text", "") or "").strip()
                                data = getattr(button, "data", None)
                                url = getattr(button, "url", None)

                                if data:
                                    key = (item.id, data)
                                    attempts = action_attempts.get(key, 0)
                                    is_verification = bool(re.search(
                                        r"(check|verify|subscr|confirm|continue)",
                                        label,
                                        re.IGNORECASE,
                                    ))
                                    max_attempts = 3 if key == initial_key else (2 if is_verification else 1)
                                    if attempts >= max_attempts:
                                        continue
                                    if attempts and now - last_progress < 4:
                                        continue
                                    # The original results keyboard may still be
                                    # visible after selection. Never select a
                                    # second track from that old results list.
                                    if (
                                        item.id == context["message_id"]
                                        and key != initial_key
                                        and not is_verification
                                    ):
                                        continue
                                    action = ("callback", item, data, key)
                                    break

                                if url and joined_channels < 3:
                                    key = ("url", item.id, url)
                                    if key in action_attempts:
                                        continue
                                    if (
                                        re.search(r"(join|channel|subscr)", label, re.IGNORECASE)
                                        and self._channel_invite_target(url)
                                    ):
                                        action = ("join", item, url, key)
                                        break
                            if action:
                                break
                        if action:
                            break

                    if action:
                        kind, item, value, key = action
                        action_attempts[key] = action_attempts.get(key, 0) + 1
                        interactions += 1
                        if kind == "callback":
                            try:
                                await client(GetBotCallbackAnswerRequest(
                                    peer=peer, msg_id=item.id, data=value
                                ))
                            except FloodWaitError as exc:
                                wait_seconds = int(getattr(exc, "seconds", 0) or 0)
                                if wait_seconds > 8:
                                    log.warning(
                                        "Songsx callback deferred by Telegram flood wait (%ss)",
                                        wait_seconds,
                                    )
                                    break
                                await asyncio.sleep(max(1, wait_seconds))
                            except Exception:
                                log.info(
                                    "Songsx verification button click failed",
                                    exc_info=True,
                                )
                        else:
                            if await self._join_required_channel(client, value):
                                joined_channels += 1
                        last_progress = loop.time()
                        continue

                    # If Songsx did not advance after the first selection, retry
                    # that same first-track button once, not the second result.
                    if (
                        action_attempts.get(initial_key, 0) < 3
                        and now - last_progress >= 4
                    ):
                        action_attempts[initial_key] += 1
                        interactions += 1
                        try:
                            await client(GetBotCallbackAnswerRequest(
                                peer=peer,
                                msg_id=context["message_id"],
                                data=context["button_data"],
                            ))
                        except FloodWaitError as exc:
                            wait_seconds = int(getattr(exc, "seconds", 0) or 0)
                            if wait_seconds > 8:
                                break
                            await asyncio.sleep(max(1, wait_seconds))
                        except Exception:
                            log.info("Songsx first-track retry failed", exc_info=True)
                        last_progress = loop.time()
                        continue

                    await asyncio.sleep(0.45)

                if not audio_message:
                    raise TimeoutError("The selected track could not be prepared.")
                return audio_message
            finally:
                if lock is not None and lock.locked():
                    lock.release()
                elif acquired_here and active_lock.locked():
                    active_lock.release()

        cache_task = asyncio.create_task(
            self._find_cached_channel_track(
                client, f"{context['title']} {context['artist']}"
            )
        )
        resolve_task = asyncio.create_task(resolve_songsx())
        try:
            done, _ = await asyncio.wait(
                {cache_task, resolve_task}, return_when=asyncio.FIRST_COMPLETED
            )
            cached = None
            if cache_task in done:
                try:
                    cached = cache_task.result()
                except Exception:
                    cached = None
            if cached:
                resolve_task.cancel()
                await asyncio.gather(resolve_task, return_exceptions=True)
                self.pending.pop(token, None)
                track.update(cached)
                return track

            # Songsx resolution and cache lookup have already been running
            # together. If Songsx wins, let the cache lookup finish before
            # deciding whether a new channel upload is needed.
            audio_message = await resolve_task
            if not cache_task.done():
                try:
                    cached = await cache_task
                except Exception:
                    cached = None
            if cached:
                self.pending.pop(token, None)
                track.update(cached)
                return track
        finally:
            for task in (cache_task, resolve_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(cache_task, resolve_task, return_exceptions=True)
            self.pending.pop(token, None)

        track["_audio_message"] = audio_message
        track["_music_client"] = client
        track["_stream_context"] = {
            "title": context["title"],
            "artist": context["artist"],
            "query": context.get("query", ""),
        }
        track["name"] = context["title"]
        track["artist_name"] = context["artist"]
        track["duration"] = int(
            getattr(getattr(audio_message, "audio", None), "duration", 0) or 0
        )
        return track

    async def prepare_selected_stream(self, track: dict) -> dict:
        """Return a complete, seekable local audio file ready for PyTgCalls."""
        cached_path = track.get("_cached_path")
        if cached_path and Path(cached_path).is_file():
            return {
                "path": str(cached_path),
                "duration": int(track.get("duration", 0) or 0),
                "task": None,
                "final_path": str(cached_path),
            }

        await self.resolve_selected(track)
        audio_message = track["_audio_message"]
        client = track["_music_client"]
        context = track["_stream_context"]
        file_info = getattr(audio_message, "file", None)
        size = getattr(file_info, "size", 0) or 0
        if size > 100 * 1024 * 1024:
            raise RuntimeError("The selected audio is too large to play.")

        duration = int(track.get("duration", 0) or 0)
        safe_name = re.sub(
            r"[^a-zA-Z0-9_-]+", "_", context["title"]
        )[:55] or "track"
        message_id = getattr(audio_message, "id", None) or secrets.token_hex(8)
        extension = getattr(file_info, "ext", None) or ".mp3"
        destination = self.playback_dir / (
            f"playback_{message_id}_{secrets.token_hex(5)}_{safe_name}{extension}"
        )
        temporary = destination.with_suffix(destination.suffix + ".part")
        final_path = await self._download_audio_to_cache(
            client, audio_message, destination, temporary, context, duration
        )
        return {
            "path": final_path,
            "duration": duration,
            "task": None,
            "final_path": final_path,
        }

    async def search(self, query: str, clients: list) -> list[dict]:
        if not clients:
            raise RuntimeError("No voice-player account is connected. Use /addaccount first.")
        key = self._key(query)
        async with self._lock:
            cached = self.index.get(key)
            if cached:
                # Only reuse an exact title/title+artist cache hit. A raw search
                # phrase must never become a global shortcut to another user's choice.
                if key != self._key(
                    f"{cached.get('title', '')} {cached.get('artist', '')}"
                ):
                    cached = None
            if cached:
                restored = await self._restore_from_channel(clients[0], cached)
                if restored:
                    return [{
                        "id": "cache_" + secrets.token_hex(5),
                        "name": cached.get("title", query),
                        "artist_name": cached.get("artist", "Unknown artist"),
                        "duration": int(cached.get("duration", 0) or 0),
                        "_source": "songsx",
                        "_cached_path": restored,
                        "source_url": f"https://t.me/{self.bot_username}",
                    }]

            client = clients[0]
            peer = await client.get_entity("@" + self.bot_username)
            sent = await client.send_message(peer, query)
            keyboard = await self._wait_for_keyboard(client, peer, sent.id)
            choices = []
            for row in keyboard.buttons or []:
                for button in row:
                    data = getattr(button, "data", None)
                    label = (getattr(button, "text", "") or "").strip()
                    if not data or not label:
                        continue
                    if " — " in label:
                        title, artist = label.split(" — ", 1)
                    elif " - " in label:
                        title, artist = label.split(" - ", 1)
                    else:
                        title, artist = label, "Unknown artist"
                    token = secrets.token_urlsafe(7).replace("-", "_")
                    self.pending[token] = {
                        "client": client, "peer": peer, "message_id": keyboard.id,
                        "button_data": data, "query": query,
                        "title": title.strip(), "artist": artist.strip(),
                    }
                    choices.append({
                        "id": token, "name": title.strip(),
                        "artist_name": artist.strip(), "duration": 0,
                        "_source": "songsx",
                        "_music_client": client,
                        "source_url": f"https://t.me/{self.bot_username}",
                    })
                    if len(choices) >= 7:
                        break
                if len(choices) >= 7:
                    break
            if not choices:
                raise RuntimeError("Songsx returned no selectable song buttons.")
            return choices

    async def download_selected(self, track: dict) -> str:
        cached_path = track.get("_cached_path")
        if cached_path and Path(cached_path).is_file():
            return str(cached_path)
        token = str(track.get("id", ""))
        context = self.pending.get(token)
        if not context:
            raise RuntimeError("This song selection expired. Run /play again.")
        async with self._lock:
            client, peer = context["client"], context["peer"]
            baseline = await client.get_messages(peer, limit=1)
            baseline_id = baseline[0].id if baseline else context["message_id"]
            await client(GetBotCallbackAnswerRequest(
                peer=peer, msg_id=context["message_id"], data=context["button_data"]
            ))
            deadline = asyncio.get_running_loop().time() + 30
            audio_message = None
            while asyncio.get_running_loop().time() < deadline:
                selected = await client.get_messages(peer, ids=context["message_id"])
                if selected and self._is_audio(selected):
                    audio_message = selected
                    break
                recent = await client.get_messages(peer, limit=15)
                audio_message = next(
                    (item for item in sorted(recent, key=lambda item: item.id)
                     if item.id > baseline_id and self._is_audio(item)),
                    None,
                )
                if audio_message:
                    break
                await asyncio.sleep(0.35)
            if not audio_message:
                raise TimeoutError("Songsx did not send the selected audio in time.")
            file_info = getattr(audio_message, "file", None)
            size = getattr(file_info, "size", 0) or 0
            if size > 100 * 1024 * 1024:
                raise RuntimeError("The selected audio exceeds the 100 MB safety limit.")
            ext = getattr(file_info, "ext", None) or ".mp3"
            safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", context["title"])[:55] or "track"
            destination = self.media_dir / f"songsx_{audio_message.id}_{safe_name}{ext}"
            temporary = destination.with_suffix(destination.suffix + ".part")
            temporary.unlink(missing_ok=True)
            downloaded = await client.download_media(audio_message, file=str(temporary))
            if not downloaded or not temporary.is_file() or temporary.stat().st_size < 10_000:
                temporary.unlink(missing_ok=True)
                raise RuntimeError("Audio download was incomplete.")
            temporary.replace(destination)

            duration = int(getattr(getattr(audio_message, "audio", None), "duration", 0) or 0)
            cache_message = None
            try:
                cache_peer = await self._cache_peer(client)
                cache_message = await client.send_file(
                    cache_peer, str(destination),
                    caption=(
                        f"{context['title']} — {context['artist']}\n"
                        f"Search: {context['query']}\n"
                        f"Source: @{self.bot_username}"
                    )[:900],
                    force_document=False,
                )
            except Exception:
                log.exception("Track played, but saving it to the cache channel failed")

            record = {
                "path": str(destination), "title": context["title"],
                "artist": context["artist"], "duration": duration,
                "cache_message_id": getattr(cache_message, "id", None),
            }
            # Cache by the resolved track identity, not the user's broad search phrase.
            # Per-user search preferences live separately in the Telegram cache channel. 
            for alias in (context["title"], f"{context['title']} {context['artist']}"):
                alias_key = self._key(alias)
                if alias_key:
                    self.index[alias_key] = record
            self._save_index()
            self.pending.pop(token, None)
            track["duration"] = duration
            track["name"] = context["title"]
            track["artist_name"] = context["artist"]
            return str(destination)
