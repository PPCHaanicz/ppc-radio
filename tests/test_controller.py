"""Tests for PlaybackController: queue transitions, priority interrupts, and debounced volume."""

from __future__ import annotations

import asyncio

import pytest

from conftest import bytes_to_chunks, make_wav_bytes
from ppc_radio.audio.base import MockAudioBackend
from ppc_radio.config import AppConfig
from ppc_radio.domain.controller import PlaybackController
from ppc_radio.domain.events import EventBus
from ppc_radio.domain.models import PlaybackStatus, QueueTier
from ppc_radio.hardware.noop import NoopPowerController
from ppc_radio.storage.db import Database
from ppc_radio.storage.files import MediaStore


async def _setup_controller(app_config: AppConfig):
    store = MediaStore(app_config.storage, Database(app_config.storage.db_path))
    store.initialize()
    audio = MockAudioBackend(auto_eof=False)
    power = NoopPowerController()
    bus = EventBus()
    await power.start()
    await audio.start()
    ctrl = PlaybackController(
        audio=audio,
        media_store=store,
        power=power,
        event_bus=bus,
        audio_config=app_config.audio,
        playback_config=app_config.playback,
    )
    await ctrl.start()
    return store, audio, power, bus, ctrl


async def _teardown(store: MediaStore, audio: MockAudioBackend, power: NoopPowerController, bus: EventBus, ctrl: PlaybackController):
    await ctrl.stop()
    await audio.stop()
    await power.stop()
    bus.close()
    store.close()


def test_normal_queue_autoplay_skip_and_eof(app_config: AppConfig) -> None:
    async def run() -> None:
        store, audio, power, bus, ctrl = await _setup_controller(app_config)
        try:
            t1 = await store.ingest_stream(bytes_to_chunks(make_wav_bytes(10.0)), "song1.wav")
            t2 = await store.ingest_stream(bytes_to_chunks(make_wav_bytes(12.0)), "song2.wav")

            snap = await ctrl.enqueue(t1.id)
            assert snap.status == PlaybackStatus.PLAYING
            assert snap.current_item is not None
            assert snap.current_item.track.id == t1.id
            assert power.awake is True

            snap = await ctrl.enqueue(t2.id)
            assert len(snap.normal_queue) == 1

            # Natural EOF advances to t2
            await audio.simulate_eof()
            snap = await ctrl.get_snapshot()
            assert snap.current_item is not None
            assert snap.current_item.track.id == t2.id
            assert len(snap.normal_queue) == 0

            # Skip drains queue and stops
            snap = await ctrl.skip()
            assert snap.status == PlaybackStatus.STOPPED
            assert snap.current_item is None
            assert power.awake is False
        finally:
            await _teardown(store, audio, power, bus, ctrl)

    asyncio.run(run())


def test_priority_interrupt_drops_current_song_and_advances_to_next_in_queue(
    app_config: AppConfig,
) -> None:
    async def run() -> None:
        store, audio, power, bus, ctrl = await _setup_controller(app_config)
        try:
            song1 = await store.ingest_stream(bytes_to_chunks(make_wav_bytes(120.0)), "song1.wav")
            song2 = await store.ingest_stream(bytes_to_chunks(make_wav_bytes(90.0)), "song2.wav")
            alert1 = await store.ingest_stream(bytes_to_chunks(make_wav_bytes(5.0)), "alert1.wav")
            alert2 = await store.ingest_stream(bytes_to_chunks(make_wav_bytes(4.0)), "alert2.wav")

            # Lower normal volume below priority_min_volume (80)
            await ctrl.set_volume(40)
            await ctrl.enqueue(song1.id)
            await ctrl.enqueue(song2.id)
            audio.set_simulated_position(42.5)

            # Trigger first priority interrupt mid-song1
            snap = await ctrl.play_priority(alert1.id)
            assert snap.active_tier == QueueTier.PRIORITY
            assert snap.current_item is not None
            assert snap.current_item.track.id == alert1.id
            # Priority floor raised volume from 40 -> 80
            assert snap.volume == 80
            assert audio.volume == 80

            # Queue a second priority interrupt while first is playing (FIFO)
            snap = await ctrl.play_priority(alert2.id)
            assert snap.current_item is not None
            assert snap.current_item.track.id == alert1.id
            assert len(snap.priority_queue) == 1
            assert snap.priority_queue[0].track.id == alert2.id

            # First priority finishes -> plays second priority
            await audio.simulate_eof()
            snap = await ctrl.get_snapshot()
            assert snap.active_tier == QueueTier.PRIORITY
            assert snap.current_item is not None
            assert snap.current_item.track.id == alert2.id
            assert snap.volume == 80

            # Second priority finishes -> skips dropped song1, goes straight to song2 at 0.0s, restores volume to 40
            await audio.simulate_eof()
            snap = await ctrl.get_snapshot()
            assert snap.active_tier == QueueTier.NORMAL
            assert snap.status == PlaybackStatus.PLAYING
            assert snap.current_item is not None
            assert snap.current_item.track.id == song2.id
            assert snap.volume == 40
            assert audio.volume == 40

            last_path, last_start, last_paused = audio.load_history[-1]
            assert last_path == store.track_path(song2)
            assert last_start == 0.0
            assert last_paused is False
        finally:
            await _teardown(store, audio, power, bus, ctrl)

    asyncio.run(run())


def test_priority_interrupt_with_empty_queue_stops_on_skip(app_config: AppConfig) -> None:
    async def run() -> None:
        store, audio, power, bus, ctrl = await _setup_controller(app_config)
        try:
            song = await store.ingest_stream(bytes_to_chunks(make_wav_bytes(60.0)), "song.wav")
            alert = await store.ingest_stream(bytes_to_chunks(make_wav_bytes(5.0)), "alert.wav")

            await ctrl.play_track(song.id)
            audio.set_simulated_position(15.0)

            snap = await ctrl.play_priority(alert.id)
            assert snap.status == PlaybackStatus.PLAYING
            assert snap.active_tier == QueueTier.PRIORITY

            # Skipping priority alert with nothing left in normal_queue stops cleanly (does NOT resume song)
            snap = await ctrl.skip()
            assert snap.status == PlaybackStatus.STOPPED
            assert snap.current_item is None
        finally:
            await _teardown(store, audio, power, bus, ctrl)

    asyncio.run(run())


def test_switch_channel_stops_clears_shuffles_and_plays(app_config: AppConfig) -> None:
    import random

    async def run() -> None:
        store, audio, power, bus, ctrl = await _setup_controller(app_config)
        try:
            ch1 = await store.get_channel(1)
            ch2 = await store.get_channel(2)
            assert ch1 is not None and ch2 is not None

            ch1_tracks = []
            for i in range(6):
                t = await store.ingest_stream(
                    bytes_to_chunks(make_wav_bytes(10.0)), f"ch1_{i}.wav"
                )
                ch1_tracks.append(t)
                await store.add_track_to_playlist(ch1.id, t.id)

            ch2_track = await store.ingest_stream(
                bytes_to_chunks(make_wav_bytes(10.0)), "ch2_0.wav"
            )
            await store.add_track_to_playlist(ch2.id, ch2_track.id)

            alert = await store.ingest_stream(bytes_to_chunks(make_wav_bytes(5.0)), "alert.wav")
            await ctrl.play_priority(alert.id)

            # Switching to Channel 1 clears active priority, shuffles ch1, and plays immediately
            random.seed(42)
            snap = await ctrl.switch_channel(1)
            assert snap.active_channel == 1
            assert snap.status == PlaybackStatus.PLAYING
            assert snap.active_tier == QueueTier.NORMAL
            assert len(snap.priority_queue) == 0
            assert snap.current_item is not None
            queued_ids = [snap.current_item.track.id] + [
                item.track.id for item in snap.normal_queue
            ]
            assert sorted(queued_ids) == sorted(t.id for t in ch1_tracks)
            assert queued_ids != [t.id for t in ch1_tracks]

            # Switching to Channel 2 replaces queue completely with ch2
            snap2 = await ctrl.switch_channel(2)
            assert snap2.active_channel == 2
            assert snap2.current_item is not None
            assert snap2.current_item.track.id == ch2_track.id
            assert len(snap2.normal_queue) == 0

            # Switching to empty Channel 3 stops playback cleanly
            snap3 = await ctrl.switch_channel(3)
            assert snap3.active_channel == 3
            assert snap3.status == PlaybackStatus.STOPPED
            assert snap3.current_item is None
        finally:
            await _teardown(store, audio, power, bus, ctrl)

    asyncio.run(run())


def test_debounced_volume_persistence(app_config: AppConfig) -> None:
    async def run() -> None:
        store, audio, power, bus, ctrl = await _setup_controller(app_config)
        try:
            await ctrl.set_volume(55)
            await ctrl.set_volume(62)
            await ctrl.set_volume(77)
            await asyncio.sleep(0.12)
            assert await store.get_setting("volume") == "77"
        finally:
            await _teardown(store, audio, power, bus, ctrl)

    asyncio.run(run())


def test_playlist_shuffle_and_queue_shuffle(app_config: AppConfig) -> None:
    import random

    async def run() -> None:
        store, audio, power, bus, ctrl = await _setup_controller(app_config)
        try:
            tracks = []
            for i in range(8):
                t = await store.ingest_stream(
                    bytes_to_chunks(make_wav_bytes(10.0)), f"track_{i}.wav"
                )
                tracks.append(t)

            pl = await store.create_playlist("Mix")
            for t in tracks:
                await store.add_track_to_playlist(pl.id, t.id)

            original_ids = [t.id for t in tracks]

            random.seed(12345)
            snap = await ctrl.enqueue_playlist(pl.id, replace=True, shuffle=True)
            assert snap.current_item is not None
            shuffled_ids = [snap.current_item.track.id] + [
                item.track.id for item in snap.normal_queue
            ]
            # Exact same set of tracks, randomized order, saved playlist order untouched
            assert sorted(shuffled_ids) == sorted(original_ids)
            assert shuffled_ids != original_ids

            saved_pl = await store.get_playlist(pl.id)
            assert saved_pl is not None
            assert [t.id for t in saved_pl.tracks] == original_ids

            # Shuffling upcoming queue keeps active track playing and shuffles remaining items
            current_before = snap.current_item.track.id
            upcoming_before = [item.track.id for item in snap.normal_queue]
            random.seed(999)
            snap_after = await ctrl.shuffle_queue()
            assert snap_after.current_item is not None
            assert snap_after.current_item.track.id == current_before
            upcoming_after = [item.track.id for item in snap_after.normal_queue]
            assert sorted(upcoming_after) == sorted(upcoming_before)
            assert upcoming_after != upcoming_before
        finally:
            await _teardown(store, audio, power, bus, ctrl)

    asyncio.run(run())
