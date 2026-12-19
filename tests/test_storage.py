"""Tests for crash-safe SQLite storage, atomic streaming uploads, and boot reconciliation."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from conftest import bytes_to_chunks, make_wav_bytes
from ppc_radio.config import StorageConfig
from ppc_radio.storage.db import Database, DuplicatePlaylistError
from ppc_radio.storage.files import InvalidAudioError, MediaStore, UploadTooLargeError


def test_sqlite_crash_safe_pragmas(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.open()
    try:
        conn = sqlite3.connect(tmp_path / "app.db")
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        conn.close()
        assert mode.lower() == "wal"

        # Verify active connection pragmas directly
        assert db._conn is not None
        assert db._conn.execute("PRAGMA synchronous;").fetchone()[0] == 2  # FULL
        assert db._conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert db._conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
    finally:
        db.close()


def test_atomic_upload_and_delete(tmp_path: Path) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", max_upload_mb=5)
    store = MediaStore(cfg, Database(cfg.db_path))
    store.initialize()
    try:
        wav = make_wav_bytes(duration_sec=3.0)
        track = asyncio.run(
            store.ingest_stream(bytes_to_chunks(wav), original_filename="morning_chime.wav")
        )
        assert track.title == "morning_chime"
        assert track.duration_sec == pytest.approx(3.0, abs=0.05)
        assert store.track_path(track).is_file()
        assert list(cfg.staging_dir.iterdir()) == []

        # Delete removes both DB row and file on disk
        deleted = asyncio.run(store.delete_track(track.id))
        assert deleted is not None
        assert deleted.id == track.id
        assert not store.track_path(track).exists()
        assert asyncio.run(store.get_track(track.id)) is None
    finally:
        store.close()


def test_invalid_audio_rejected_and_staging_cleaned(tmp_path: Path) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", max_upload_mb=5)
    store = MediaStore(cfg, Database(cfg.db_path))
    store.initialize()
    try:
        with pytest.raises(InvalidAudioError):
            asyncio.run(
                store.ingest_stream(
                    bytes_to_chunks(b"definitely not valid audio"),
                    original_filename="fake.mp3",
                )
            )
        assert list(cfg.staging_dir.iterdir()) == []
        assert list(cfg.audio_dir.iterdir()) == []
        assert asyncio.run(store.list_tracks()) == []
    finally:
        store.close()


def test_upload_size_limit_enforced(tmp_path: Path) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", max_upload_mb=1)
    store = MediaStore(cfg, Database(cfg.db_path))
    store.initialize()
    try:
        oversized = b"\x00" * (1024 * 1024 + 128)
        with pytest.raises(UploadTooLargeError):
            asyncio.run(
                store.ingest_stream(bytes_to_chunks(oversized), original_filename="huge.wav")
            )
        assert list(cfg.staging_dir.iterdir()) == []
    finally:
        store.close()


def test_boot_reconciliation_sweeps_staging_stale_rows_and_orphans(tmp_path: Path) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", max_upload_mb=5)
    store = MediaStore(cfg, Database(cfg.db_path))
    store.initialize()
    try:
        # 1. Valid track stays intact
        valid = asyncio.run(
            store.ingest_stream(bytes_to_chunks(make_wav_bytes(1.5)), "keep.wav")
        )
        # 2. Track whose backing file vanished (simulate torn power loss)
        missing = asyncio.run(
            store.ingest_stream(bytes_to_chunks(make_wav_bytes(1.5)), "gone.wav")
        )
        store.track_path(missing).unlink()

        # 3. Incomplete staged .part file
        (cfg.staging_dir / "aborted.part").write_bytes(b"partial upload")

        # 4. Orphaned file in audio_dir with no DB row
        (cfg.audio_dir / "orphan_file.wav").write_bytes(make_wav_bytes(1.0))

        report = store.reconcile()
        assert report.removed_staging_files == 1
        assert report.removed_stale_db_rows == 1
        assert report.quarantined_orphan_files == 1

        remaining_tracks = asyncio.run(store.list_tracks())
        assert [t.id for t in remaining_tracks] == [valid.id]
        assert list(cfg.staging_dir.iterdir()) == []
        assert (cfg.quarantine_dir / "orphan_file.wav").is_file()
    finally:
        store.close()


def test_playlists_crud_and_position_compaction(tmp_path: Path) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", max_upload_mb=5)
    store = MediaStore(cfg, Database(cfg.db_path))
    store.initialize()
    try:
        t1 = asyncio.run(store.ingest_stream(bytes_to_chunks(make_wav_bytes(1.0)), "one.wav"))
        t2 = asyncio.run(store.ingest_stream(bytes_to_chunks(make_wav_bytes(1.0)), "two.wav"))
        t3 = asyncio.run(store.ingest_stream(bytes_to_chunks(make_wav_bytes(1.0)), "three.wav"))

        pl = asyncio.run(store.create_playlist("Morning"))
        with pytest.raises(DuplicatePlaylistError):
            asyncio.run(store.create_playlist("Morning"))

        asyncio.run(store.add_track_to_playlist(pl.id, t1.id))
        asyncio.run(store.add_track_to_playlist(pl.id, t2.id))
        pl = asyncio.run(store.add_track_to_playlist(pl.id, t3.id))
        assert [t.id for t in pl.tracks] == [t1.id, t2.id, t3.id]

        # Removing middle track compacts positions cleanly
        pl = asyncio.run(store.remove_track_from_playlist(pl.id, 1))
        assert [t.id for t in pl.tracks] == [t1.id, t3.id]

        # Deleting a track cascades and compacts playlist
        asyncio.run(store.delete_track(t1.id))
        pl_after = asyncio.run(store.get_playlist(pl.id))
        assert pl_after is not None
        assert [t.id for t in pl_after.tracks] == [t3.id]
    finally:
        store.close()
