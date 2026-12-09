"""Multi-account PyTgCalls pool; one Telethon session per active voice chat."""

from __future__ import annotations

import asyncio

from telethon.errors import UserAlreadyParticipantError, UserNotParticipantError
from telethon.tl.functions.messages import ImportChatInviteRequest
from pytgcalls import PyTgCalls
from pytgcalls.types import AudioQuality, MediaStream


class MultiCallPool:
    def __init__(self, clients=None):
        self.clients = list(clients or [])
        self.instances = [PyTgCalls(client) for client in self.clients]
        self.chat_to_slot = {}
        self.slot_to_chat = {}
        self._allocation_lock = asyncio.Lock()
        self._client_lock = asyncio.Lock()
        self._update_handlers = []
        self._started = False
        self._handoff_handler = None
        self._searching_clients = set()
        self._search_released = asyncio.Event()
        self._search_released.set()
        self._membership_locks = {}

    def set_handoff_handler(self, handler):
        self._handoff_handler = handler

    async def claim_search_clients(self):
        """Reserve all free accounts; wait only when another search temporarily owns them."""
        while True:
            async with self._allocation_lock:
                # Slot 0 is permanently reserved for the priority music group.
                clients = [
                    client for index, client in enumerate(self.clients)
                    if index > 0
                    and index not in self.slot_to_chat
                    and client not in self._searching_clients
                ]
                if clients:
                    self._searching_clients.update(clients)
                    return clients
                if not self._searching_clients:
                    return []
                self._search_released.clear()
            await self._search_released.wait()

    async def release_search_clients(self, clients):
        async with self._allocation_lock:
            for client in clients or ():
                self._searching_clients.discard(client)
            self._search_released.set()

    async def release_slot(self, chat_id):
        """Release an account mapping after Telegram reports that the VC ended externally."""
        async with self._allocation_lock:
            slot = self.chat_to_slot.pop(chat_id, None)
            if slot is not None:
                self.slot_to_chat.pop(slot, None)
            self._search_released.set()

    def is_client_busy(self, client):
        try:
            return self.clients.index(client) in self.slot_to_chat
        except ValueError:
            return True

    def _register_update_handler(self, instance, update_filter, handler):
        async def wrapped(_, update, _handler=handler):
            await _handler(self, update)
        instance.on_update(update_filter)(wrapped)

    def on_update(self, update_filter):
        def decorator(handler):
            self._update_handlers.append((update_filter, handler))
            for instance in self.instances:
                self._register_update_handler(instance, update_filter, handler)
            return handler
        return decorator

    async def add_client(self, client):
        async with self._client_lock:
            if client in self.clients:
                return self.instances[self.clients.index(client)]
            instance = PyTgCalls(client)
            for update_filter, handler in self._update_handlers:
                self._register_update_handler(instance, update_filter, handler)
            if self._started:
                await instance.start()
            self.clients.append(client)
            self.instances.append(instance)
            return instance

    async def remove_client(self, client):
        """Remove a just-added account safely if its persistent save fails."""
        async with self._client_lock:
            if client not in self.clients:
                return
            index = self.clients.index(client)
            chat_id = self.slot_to_chat.pop(index, None)
            if chat_id is not None:
                self.chat_to_slot.pop(chat_id, None)
                try:
                    await self.instances[index].leave_call(chat_id)
                except Exception:
                    pass
            instance = self.instances.pop(index)
            self.clients.pop(index)
            self._searching_clients.discard(client)
            self._search_released.set()
            if self._started:
                try:
                    await instance.stop()
                except Exception:
                    pass
            self.chat_to_slot = {
                chat: slot - 1 if slot > index else slot
                for chat, slot in self.chat_to_slot.items()
            }
            self.slot_to_chat = {
                slot - 1 if slot > index else slot: chat
                for slot, chat in self.slot_to_chat.items()
            }

    async def start(self):
        started = []
        try:
            for instance in self.instances:
                await instance.start()
                started.append(instance)
            self._started = True
        except Exception:
            for instance in reversed(started):
                try:
                    await instance.stop()
                except Exception:
                    pass
            raise

    async def stop(self):
        for instance in reversed(self.instances):
            try:
                await instance.stop()
            except Exception:
                pass
        self._started = False
        self.chat_to_slot.clear()
        self.slot_to_chat.clear()
        self._searching_clients.clear()
        self._search_released.set()

    async def _instance_for(self, chat_id, allocate=False, preferred_client=None):
        slot = self.chat_to_slot.get(chat_id)
        if slot is not None:
            return self.instances[slot]
        if not allocate:
            raise RuntimeError("No voice-player session is assigned to this group.")
        async with self._allocation_lock:
            slot = self.chat_to_slot.get(chat_id)
            if slot is not None:
                return self.instances[slot]
            if preferred_client in self.clients:
                preferred = self.clients.index(preferred_client)
                if (preferred not in self.slot_to_chat
                        and (chat_id == -1003801913218 or preferred > 0)):
                    self.chat_to_slot[chat_id] = preferred
                    self.slot_to_chat[preferred] = chat_id
                    self._searching_clients.discard(preferred_client)
                    self._search_released.set()
                    return self.instances[preferred]
            for index, instance in enumerate(self.instances):
                client = self.clients[index]
                if (index not in self.slot_to_chat
                        and (chat_id == -1003801913218 or index > 0)
                        and client not in self._searching_clients):
                    self.chat_to_slot[chat_id] = index
                    self.slot_to_chat[index] = chat_id
                    return instance
        raise RuntimeError("All voice-player accounts are currently busy. Please try again shortly.")

    async def _resolve_chat_entity(self, client, chat_id):
        """Resolve a group's full Telethon entity from the account's dialog list."""
        from telethon.utils import get_peer_id

        target_chat_id = int(chat_id)
        try:
            dialogs = await client.get_dialogs(limit=None)
        except Exception:
            dialogs = []
        for dialog in dialogs:
            entity = getattr(dialog, "entity", None)
            if entity is None:
                continue
            try:
                # Prefer Telethon's canonical signed peer ID.
                if get_peer_id(entity) == target_chat_id:
                    return entity
            except (TypeError, ValueError):
                # Lightweight test doubles and some custom dialog wrappers
                # may not expose a Telethon entity; fall back to Dialog.id.
                pass
            try:
                if int(getattr(dialog, "id", 0)) == target_chat_id:
                    return entity
            except (TypeError, ValueError):
                continue
        # A previous request may already have populated Telethon's entity cache.
        try:
            return await client.get_entity(chat_id)
        except (ValueError, TypeError):
            return None

    async def ensure_member(self, chat_id, invite_link=None, preferred_client=None):
        """Check membership with a resolved entity; join only when an invite is supplied."""
        await self._instance_for(chat_id, allocate=True, preferred_client=preferred_client)
        client = self.clients[self.chat_to_slot[chat_id]]
        lock_key = (id(client), int(chat_id))
        lock = self._membership_locks.setdefault(lock_key, asyncio.Lock())

        async with lock:
            me = await client.get_me()
            entity = await self._resolve_chat_entity(client, chat_id)
            if entity is not None:
                try:
                    await client.get_permissions(entity, me)
                    return me
                except UserNotParticipantError:
                    pass
            if not invite_link:
                return None

            invite_hash = invite_link.rstrip("/").split("/")[-1].split("?")[0].lstrip("+")
            if not invite_hash or invite_hash.lower() == "joinchat":
                raise RuntimeError("Telegram returned an invalid group invite link.")

            try:
                updates = await client(ImportChatInviteRequest(invite_hash))
            except UserAlreadyParticipantError:
                updates = None

            # Telegram often returns the joined channel entity in Updates.chats.
            if updates is not None:
                from telethon.utils import get_peer_id
                for joined_chat in getattr(updates, "chats", ()):
                    try:
                        if get_peer_id(joined_chat) == int(chat_id):
                            entity = joined_chat
                            break
                    except (TypeError, ValueError):
                        continue

            if entity is None:
                entity = await self._resolve_chat_entity(client, chat_id)
            if entity is None:
                raise RuntimeError(
                    "The voice-player account could not resolve the group after joining. "
                    "Check that the account is still a member and can access the group."
                )

            # Never pass a bare -100... ID to get_permissions: Telethon needs an access hash.
            await client.get_permissions(entity, me)
            return me

    @staticmethod
    def _build_media_stream(source, volume=100, start_at=0):
        """Build an audio-only stream with local FFmpeg gain (no Telegram admin rights)."""
        volume = max(0, min(200, int(volume)))
        start_at = max(0.0, float(start_at or 0))
        gain = volume / 100
        ffmpeg_parameters = (
            f"--audio -instart -ss {start_at:.3f} "
            f"-inmid -af volume={gain:.2f}"
        )
        return MediaStream(
            source,
            AudioQuality.STUDIO,
            audio_flags=MediaStream.Flags.REQUIRED,
            video_flags=MediaStream.Flags.IGNORE,
            ffmpeg_parameters=ffmpeg_parameters,
        )

    async def play(self, chat_id, source, volume=100, start_at=0):
        instance = await self._instance_for(chat_id, allocate=True)
        try:
            await instance.play(
                chat_id, self._build_media_stream(source, volume, start_at)
            )
        except Exception:
            await self.leave_call(chat_id)
            raise

    async def pause(self, chat_id):
        await (await self._instance_for(chat_id)).pause(chat_id)

    async def resume(self, chat_id):
        await (await self._instance_for(chat_id)).resume(chat_id)

    async def change_volume_call(self, chat_id, volume, source, position=0):
        """Change playback gain locally and seek back to the current position.

        PyTgCalls' Telegram participant-volume API requires call-management
        privileges. Replacing the FFmpeg-backed stream avoids that permission
        requirement and changes only XYRON's outgoing audio.
        """
        await self.play(chat_id, source, volume=volume, start_at=position)

    async def leave_call(self, chat_id):
        slot = self.chat_to_slot.get(chat_id)
        if slot is None:
            return
        try:
            await self.instances[slot].leave_call(chat_id)
        finally:
            self.chat_to_slot.pop(chat_id, None)
            self.slot_to_chat.pop(slot, None)
