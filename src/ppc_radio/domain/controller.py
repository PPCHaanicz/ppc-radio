"""PlaybackController: playlists, two-tier queue, priority interrupts, and debounced persistence."""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from collections import deque

from ppc_radio.audio.base import AudioBackend
from ppc_radio.config import AudioConfig, PlaybackConfig
from ppc_radio.domain.events import EventBus
from ppc_radio.domain.models import (
    InterruptedState,
    PlaybackSnapshot,
    PlaybackStatus,
    QueueItem,
    QueueTier,
    Track,
)
from ppc_radio.hardware.base import PowerController
from ppc_radio.storage.db import NotFoundError
from ppc_radio.storage.files import MediaStore

logger = logging.getLogger(__name__)


class PlaybackController:
    """Core domain state machine with zero HTTP or hardware-specific logic."""

    def __init__(
        self,
        *,
        audio: AudioBackend,
        media_store: MediaStore,
        power: PowerController,
        event_bus: EventBus,
        audio_config: AudioConfig,
        playback_config: PlaybackConfig,
    ) -> None:
        self._audio = audio
        self._media_store = media_store
        self._power = power
        self._event_bus = event_bus
        self._audio_config = audio_config
        self._playback_config = playback_config

        self._lock = asyncio.Lock()
        self._normal_queue: deque[QueueItem] = deque()
        self._priority_queue: deque[QueueItem] = deque()
        self._current_item: QueueItem | None = None
        self._interrupted_state: InterruptedState | None = None

        self._status: PlaybackStatus = PlaybackStatus.STOPPED
        self._position_sec: float = 0.0
        self._position_anchor: float = time.time()
        self._volume: int = audio_config.default_volume
        self._muted: bool = False
        self._pre_priority_volume: int | None = None

        self._sync_task: asyncio.Task[None] | None = None
        self._volume_persist_task: asyncio.Task[None] | None = None

        self._audio.set_event_handlers(
            on_eof=self._handle_audio_eof,
            on_error=self._handle_audio_error,
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        saved_vol = await self._media_store.get_setting("volume")
        if saved_vol is not None:
            try:
                self._volume = self._clamp_volume(int(saved_vol))
            except ValueError:
                pass

        saved_muted = await self._media_store.get_setting("muted")
        if saved_muted is not None:
            self._muted = saved_muted.lower() in {"1", "true", "yes"}

        await self._audio.set_volume(self._volume)
        await self._audio.set_muted(self._muted)

        self._sync_task = asyncio.create_task(self._periodic_sync_loop(), name="playback-sync")
        logger.info("PlaybackController started (volume=%d, muted=%s).", self._volume, self._muted)

    async def stop(self) -> None:
        if self._sync_task is not None:
            self._sync_task.cancel()
            try:
                await self._sync_task
            except asyncio.CancelledError:
                pass
            self._sync_task = None

        # Flush any pending debounced volume/muted write cleanly on shutdown
        if self._volume_persist_task is not None and not self._volume_persist_task.done():
            self._volume_persist_task.cancel()
            try:
                await self._volume_persist_task
            except asyncio.CancelledError:
                pass
            await self._persist_volume_now()

        await self._power.notify_idle()

    # ------------------------------------------------------------------
    # Snapshots
    # ------------------------------------------------------------------

    async def get_snapshot(self, *, refresh_position: bool = False) -> PlaybackSnapshot:
        async with self._lock:
            if refresh_position and self._current_item is not None and self._status == PlaybackStatus.PLAYING:
                self._position_sec = self._clamp_position(await self._audio.get_time_pos())
                self._position_anchor = time.time()
            return self._build_snapshot_locked()

    def _build_snapshot_locked(self) -> PlaybackSnapshot:
        now = time.time()
        pos = self._position_sec
        if self._current_item is not None and self._status == PlaybackStatus.PLAYING:
            pos = self._clamp_position(self._position_sec + max(0.0, now - self._position_anchor))
        duration = self._current_item.track.duration_sec if self._current_item else 0.0
        return PlaybackSnapshot(
            status=self._status,
            current_item=self._current_item,
            active_tier=self._current_item.tier if self._current_item else None,
            position_sec=pos,
            duration_sec=duration,
            volume=self._volume,
            muted=self._muted,
            normal_queue=tuple(self._normal_queue),
            priority_queue=tuple(self._priority_queue),
            interrupted=self._interrupted_state is not None,
            interrupted_track=(
                self._interrupted_state.queue_item.track if self._interrupted_state else None
            ),
            server_timestamp=now,
        )

    def _emit_state_locked(self) -> PlaybackSnapshot:
        snap = self._build_snapshot_locked()
        self._event_bus.publish("state", snap.to_dict())
        return snap

    # ------------------------------------------------------------------
    # Playback Commands
    # ------------------------------------------------------------------

    async def play_track(self, track_id: str) -> PlaybackSnapshot:
        """Play a normal track immediately (or queue as next resumed track if priority is active)."""
        track = await self._media_store.get_track(track_id)
        if track is None:
            raise NotFoundError(f"Track not found: {track_id}")

        async with self._lock:
            item = QueueItem(uid=uuid.uuid4().hex, track=track, tier=QueueTier.NORMAL)
            if self._current_item is not None and self._current_item.tier == QueueTier.PRIORITY:
                # Do not cut off an active priority alert; set this track to play once priority ends.
                self._interrupted_state = InterruptedState(
                    queue_item=item,
                    position_sec=0.0,
                    was_playing=True,
                )
            else:
                await self._start_item_locked(item, start_sec=0.0, paused=False)
            return self._emit_state_locked()

    async def enqueue(self, track_id: str) -> PlaybackSnapshot:
        """Append a track to the normal queue; starts playback automatically if stopped."""
        track = await self._media_store.get_track(track_id)
        if track is None:
            raise NotFoundError(f"Track not found: {track_id}")

        async with self._lock:
            item = QueueItem(uid=uuid.uuid4().hex, track=track, tier=QueueTier.NORMAL)
            if self._current_item is None:
                await self._start_item_locked(item, start_sec=0.0, paused=False)
            else:
                self._normal_queue.append(item)
            return self._emit_state_locked()

    async def enqueue_playlist(
        self,
        playlist_id: str,
        *,
        replace: bool = False,
        shuffle: bool = False,
    ) -> PlaybackSnapshot:
        """Load a playlist's tracks into the normal queue (optionally replacing and/or shuffling)."""
        playlist = await self._media_store.get_playlist(playlist_id)
        if playlist is None:
            raise NotFoundError(f"Playlist not found: {playlist_id}")

        tracks = list(playlist.tracks)
        if shuffle and len(tracks) > 1:
            random.shuffle(tracks)

        async with self._lock:
            items = [
                QueueItem(uid=uuid.uuid4().hex, track=t, tier=QueueTier.NORMAL)
                for t in tracks
            ]
            if replace:
                self._normal_queue.clear()
                if not items:
                    if self._current_item is not None and self._current_item.tier == QueueTier.NORMAL:
                        await self._stop_deck_locked()
                    elif self._current_item is not None and self._current_item.tier == QueueTier.PRIORITY:
                        self._interrupted_state = None
                    return self._emit_state_locked()

                first, rest = items[0], items[1:]
                self._normal_queue.extend(rest)
                if self._current_item is not None and self._current_item.tier == QueueTier.PRIORITY:
                    self._interrupted_state = InterruptedState(
                        queue_item=first,
                        position_sec=0.0,
                        was_playing=True,
                    )
                else:
                    await self._start_item_locked(first, start_sec=0.0, paused=False)
            else:
                if not items:
                    return self._emit_state_locked()
                if self._current_item is None:
                    await self._start_item_locked(items[0], start_sec=0.0, paused=False)
                    self._normal_queue.extend(items[1:])
                else:
                    self._normal_queue.extend(items)
            return self._emit_state_locked()

    async def play_priority(self, track_id: str) -> PlaybackSnapshot:
        """Interrupt active normal playback (saving timestamp) and play/queue a priority track."""
        track = await self._media_store.get_track(track_id)
        if track is None:
            raise NotFoundError(f"Track not found: {track_id}")

        async with self._lock:
            priority_item = QueueItem(uid=uuid.uuid4().hex, track=track, tier=QueueTier.PRIORITY)

            # Save currently active normal track so we can resume cleanly after priority drains
            if (
                self._current_item is not None
                and self._current_item.tier == QueueTier.NORMAL
                and self._interrupted_state is None
            ):
                pos = self._clamp_position(await self._audio.get_time_pos())
                self._interrupted_state = InterruptedState(
                    queue_item=self._current_item,
                    position_sec=pos,
                    was_playing=(self._status == PlaybackStatus.PLAYING),
                    previous_volume=self._volume,
                )

            self._priority_queue.append(priority_item)

            # If no priority track is currently playing, dispatch immediately
            if self._current_item is None or self._current_item.tier != QueueTier.PRIORITY:
                next_priority = self._priority_queue.popleft()
                await self._apply_priority_volume_floor_locked()
                await self._start_item_locked(next_priority, start_sec=0.0, paused=False)

            return self._emit_state_locked()

    async def pause(self) -> PlaybackSnapshot:
        async with self._lock:
            if self._current_item is not None and self._status == PlaybackStatus.PLAYING:
                self._position_sec = self._clamp_position(await self._audio.get_time_pos())
                self._position_anchor = time.time()
                await self._audio.set_paused(True)
                self._status = PlaybackStatus.PAUSED
                await self._power.notify_idle()
            return self._emit_state_locked()

    async def resume(self) -> PlaybackSnapshot:
        async with self._lock:
            if self._current_item is not None and self._status == PlaybackStatus.PAUSED:
                await self._power.wake()
                await self._audio.set_paused(False)
                self._position_anchor = time.time()
                self._status = PlaybackStatus.PLAYING
            elif self._current_item is None:
                # If stopped with queued items, start playing
                await self._advance_locked()
            return self._emit_state_locked()

    async def toggle_pause(self) -> PlaybackSnapshot:
        async with self._lock:
            if self._current_item is None:
                await self._advance_locked()
            elif self._status == PlaybackStatus.PLAYING:
                self._position_sec = self._clamp_position(await self._audio.get_time_pos())
                self._position_anchor = time.time()
                await self._audio.set_paused(True)
                self._status = PlaybackStatus.PAUSED
                await self._power.notify_idle()
            else:
                await self._power.wake()
                await self._audio.set_paused(False)
                self._position_anchor = time.time()
                self._status = PlaybackStatus.PLAYING
            return self._emit_state_locked()

    async def stop_playback(self) -> PlaybackSnapshot:
        async with self._lock:
            self._interrupted_state = None
            await self._restore_pre_priority_volume_locked()
            await self._stop_deck_locked()
            return self._emit_state_locked()

    async def seek(self, position_sec: float) -> PlaybackSnapshot:
        async with self._lock:
            if self._current_item is None:
                return self._emit_state_locked()
            target = self._clamp_position(position_sec)
            await self._audio.seek(target)
            self._position_sec = target
            self._position_anchor = time.time()
            return self._emit_state_locked()

    async def skip(self) -> PlaybackSnapshot:
        """Skip active track (priority drops to next priority or resumes interrupted normal track)."""
        async with self._lock:
            await self._advance_locked()
            return self._emit_state_locked()

    async def remove_from_queue(self, uid: str) -> PlaybackSnapshot:
        async with self._lock:
            self._normal_queue = deque(i for i in self._normal_queue if i.uid != uid)
            self._priority_queue = deque(i for i in self._priority_queue if i.uid != uid)
            return self._emit_state_locked()

    async def clear_queue(self, tier: str = "normal") -> PlaybackSnapshot:
        async with self._lock:
            if tier in {"normal", "all"}:
                self._normal_queue.clear()
            if tier in {"priority", "all"}:
                self._priority_queue.clear()
            return self._emit_state_locked()

    async def shuffle_queue(self) -> PlaybackSnapshot:
        """Shuffle upcoming tracks in the normal queue without interrupting current playback."""
        async with self._lock:
            if len(self._normal_queue) > 1:
                items = list(self._normal_queue)
                random.shuffle(items)
                self._normal_queue = deque(items)
            return self._emit_state_locked()

    async def handle_track_updated(self, track: Track) -> PlaybackSnapshot:
        """Keep queued/active Track metadata and paths in sync after a move or rename."""
        async with self._lock:
            self._normal_queue = deque(
                QueueItem(uid=i.uid, track=track, tier=i.tier)
                if i.track.id == track.id
                else i
                for i in self._normal_queue
            )
            self._priority_queue = deque(
                QueueItem(uid=i.uid, track=track, tier=i.tier)
                if i.track.id == track.id
                else i
                for i in self._priority_queue
            )
            if (
                self._current_item is not None
                and self._current_item.track.id == track.id
            ):
                self._current_item = QueueItem(
                    uid=self._current_item.uid,
                    track=track,
                    tier=self._current_item.tier,
                )
            if (
                self._interrupted_state is not None
                and self._interrupted_state.queue_item.track.id == track.id
            ):
                self._interrupted_state = InterruptedState(
                    queue_item=QueueItem(
                        uid=self._interrupted_state.queue_item.uid,
                        track=track,
                        tier=self._interrupted_state.queue_item.tier,
                    ),
                    position_sec=self._interrupted_state.position_sec,
                    was_playing=self._interrupted_state.was_playing,
                    previous_volume=self._interrupted_state.previous_volume,
                )
            return self._emit_state_locked()

    async def set_volume(self, level: int) -> PlaybackSnapshot:
        async with self._lock:
            clamped = self._clamp_volume(level)
            self._volume = clamped
            # User explicitly changed volume; don't overwrite it when priority ends
            self._pre_priority_volume = None
            await self._audio.set_volume(clamped)
            self._schedule_volume_persist()
            return self._emit_state_locked()

    async def set_muted(self, muted: bool) -> PlaybackSnapshot:
        async with self._lock:
            self._muted = bool(muted)
            await self._audio.set_muted(self._muted)
            self._schedule_volume_persist()
            return self._emit_state_locked()

    async def handle_track_deleted(self, track_id: str) -> PlaybackSnapshot:
        """Remove a deleted track from queues/interrupted state, skipping if active."""
        async with self._lock:
            self._normal_queue = deque(
                i for i in self._normal_queue if i.track.id != track_id
            )
            self._priority_queue = deque(
                i for i in self._priority_queue if i.track.id != track_id
            )
            if (
                self._interrupted_state is not None
                and self._interrupted_state.queue_item.track.id == track_id
            ):
                self._interrupted_state = None

            if self._current_item is not None and self._current_item.track.id == track_id:
                await self._advance_locked()
            return self._emit_state_locked()

    # ------------------------------------------------------------------
    # Internal Transitions & Callbacks
    # ------------------------------------------------------------------

    async def _start_item_locked(
        self,
        item: QueueItem,
        *,
        start_sec: float,
        paused: bool,
    ) -> None:
        path = self._media_store.track_path(item.track)
        if not paused:
            await self._power.wake()
        else:
            await self._power.notify_idle()

        await self._audio.load_file(
            path,
            start_sec=start_sec,
            paused=paused,
            duration_sec=item.track.duration_sec,
        )
        self._current_item = item
        self._position_sec = max(0.0, min(start_sec, item.track.duration_sec))
        self._position_anchor = time.time()
        self._status = PlaybackStatus.PAUSED if paused else PlaybackStatus.PLAYING

    async def _stop_deck_locked(self) -> None:
        await self._audio.stop_playback()
        self._current_item = None
        self._status = PlaybackStatus.STOPPED
        self._position_sec = 0.0
        self._position_anchor = time.time()
        await self._power.notify_idle()

    async def _advance_locked(self) -> None:
        """Deterministic transition when current track ends or is skipped."""
        # 1. Drain priority queue first
        if self._priority_queue:
            next_priority = self._priority_queue.popleft()
            await self._apply_priority_volume_floor_locked()
            await self._start_item_locked(next_priority, start_sec=0.0, paused=False)
            return

        # 2. Priority queue is empty: restore any temporary priority volume boost
        await self._restore_pre_priority_volume_locked()

        # 3. Resume interrupted normal track at its saved timestamp and play/pause state
        if self._interrupted_state is not None:
            interrupted = self._interrupted_state
            self._interrupted_state = None
            await self._start_item_locked(
                interrupted.queue_item,
                start_sec=interrupted.position_sec,
                paused=not interrupted.was_playing,
            )
            return

        # 4. Otherwise advance normal queue
        if self._normal_queue:
            next_normal = self._normal_queue.popleft()
            await self._start_item_locked(next_normal, start_sec=0.0, paused=False)
            return

        # 5. Nothing left to play
        await self._stop_deck_locked()

    async def _apply_priority_volume_floor_locked(self) -> None:
        floor = self._clamp_volume(self._audio_config.priority_min_volume)
        if floor > 0 and self._volume < floor:
            if self._pre_priority_volume is None:
                self._pre_priority_volume = self._volume
            self._volume = floor
            await self._audio.set_volume(floor)

    async def _restore_pre_priority_volume_locked(self) -> None:
        if self._pre_priority_volume is not None:
            restored = self._clamp_volume(self._pre_priority_volume)
            self._pre_priority_volume = None
            self._volume = restored
            await self._audio.set_volume(restored)

    async def _handle_audio_eof(self) -> None:
        async with self._lock:
            if self._current_item is None:
                return
            logger.debug(
                "Track finished (tier=%s, title=%s); advancing queue.",
                self._current_item.tier,
                self._current_item.track.title,
            )
            await self._advance_locked()
            self._emit_state_locked()

    async def _handle_audio_error(self, detail: str) -> None:
        logger.error("Audio backend reported playback error: %s", detail)
        async with self._lock:
            if self._current_item is not None:
                await self._advance_locked()
                self._emit_state_locked()

    # ------------------------------------------------------------------
    # Background Sync (Active Client Gating) & Debounced Persistence
    # ------------------------------------------------------------------

    async def _periodic_sync_loop(self) -> None:
        interval = max(0.5, self._playback_config.sync_interval_seconds)
        try:
            while True:
                await asyncio.sleep(interval)
                # Active Client Gating: zero work when paused/stopped or no browser is connected
                if (
                    self._status != PlaybackStatus.PLAYING
                    or self._event_bus.subscriber_count == 0
                ):
                    continue
                async with self._lock:
                    if (
                        self._current_item is None
                        or self._status != PlaybackStatus.PLAYING
                        or self._event_bus.subscriber_count == 0
                    ):
                        continue
                    self._position_sec = self._clamp_position(await self._audio.get_time_pos())
                    self._position_anchor = time.time()
                    self._emit_state_locked()
        except asyncio.CancelledError:
            pass

    def _schedule_volume_persist(self) -> None:
        if self._volume_persist_task is not None and not self._volume_persist_task.done():
            self._volume_persist_task.cancel()
        self._volume_persist_task = asyncio.create_task(self._debounced_volume_persist())

    async def _debounced_volume_persist(self) -> None:
        try:
            await asyncio.sleep(self._playback_config.volume_persist_debounce_seconds)
            await self._persist_volume_now()
        except asyncio.CancelledError:
            pass

    async def _persist_volume_now(self) -> None:
        await self._media_store.set_setting("volume", str(self._volume))
        await self._media_store.set_setting("muted", "true" if self._muted else "false")

    def _clamp_volume(self, value: int) -> int:
        return max(0, min(self._audio_config.volume_max, int(value)))

    def _clamp_position(self, pos: float) -> float:
        if self._current_item is None:
            return 0.0
        return max(0.0, min(float(pos), self._current_item.track.duration_sec))
