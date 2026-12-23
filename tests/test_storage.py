"""Tests for crash-safe SQLite storage, atomic streaming uploads, and boot reconciliation."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from conftest import bytes_to_chunks, make_wav_bytes
from ppc_radio.config import StorageConfig
from ppc_radio.storage.db import Database, DuplicatePlaylistError, PermanentPlaylistError
from ppc_radio.storage.files import (
    InvalidAudioError,
    MediaStore,
    UploadTooLargeError,
    normalize_folder,
)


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


def test_boot_reconciliation_imports_manual_files_and_quarantines_corrupt(tmp_path: Path) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", max_upload_mb=5)
    store = MediaStore(cfg, Database(cfg.db_path))
    store.initialize()
    try:
        # 1. Valid uploaded track stays intact
        valid = asyncio.run(
            store.ingest_stream(bytes_to_chunks(make_wav_bytes(1.5)), "keep.wav")
        )
        # 2. Track whose backing file vanished (simulate manual removal or torn write)
        missing = asyncio.run(
            store.ingest_stream(bytes_to_chunks(make_wav_bytes(1.5)), "gone.wav")
        )
        store.track_path(missing).unlink()

        # 3. Incomplete staged .part file
        (cfg.staging_dir / "aborted.part").write_bytes(b"partial upload")

        # 4. Manually placed valid audio file in a nested subfolder -> auto-imported
        nested = cfg.audio_dir / "ambient" / "rain"
        nested.mkdir(parents=True)
        (nested / "storm.wav").write_bytes(make_wav_bytes(2.5))
        # Non-audio companion file -> left untouched
        (nested / "cover.jpg").write_bytes(b"jpegbytes")

        # 5. Corrupt audio file -> quarantined on boot reconciliation
        (cfg.audio_dir / "corrupt.wav").write_bytes(b"not valid wav")

        report = store.reconcile(sweep_staging=True, quarantine_corrupt=True)
        assert report.removed_staging_files == 1
        assert report.removed_stale_db_rows == 1
        assert report.imported_tracks == 1
        assert report.quarantined_corrupt_files == 1

        remaining_tracks = asyncio.run(store.list_tracks())
        by_filename = {t.filename: t for t in remaining_tracks}
        assert valid.filename in by_filename
        assert "ambient/rain/storm.wav" in by_filename
        assert by_filename["ambient/rain/storm.wav"].folder == "ambient/rain"
        assert (nested / "cover.jpg").is_file()
        assert list(cfg.staging_dir.iterdir()) == []
        assert (cfg.quarantine_dir / "corrupt.wav").is_file()
    finally:
        store.close()


def test_subfolder_upload_move_and_path_validation(tmp_path: Path) -> None:
    assert normalize_folder("") == ""
    assert normalize_folder("  /ambient\\rain/ ") == "ambient/rain"
    for bad in ("../escape", "a/../b", ".hidden", "a/.secret"):
        with pytest.raises(ValueError):
            normalize_folder(bad)

    cfg = StorageConfig(data_dir=tmp_path / "data", max_upload_mb=5)
    store = MediaStore(cfg, Database(cfg.db_path))
    store.initialize()
    try:
        asyncio.run(store.create_folder("chill/lofi"))
        track = asyncio.run(
            store.ingest_stream(
                bytes_to_chunks(make_wav_bytes(2.0)),
                original_filename="beats.wav",
                folder="chill/lofi",
            )
        )
        assert track.folder == "chill/lofi"
        assert track.filename.startswith("chill/lofi/")
        assert store.track_path(track).is_file()

        # Move to root folder
        moved = asyncio.run(store.update_track(track.id, folder="", title="Renamed Beats"))
        assert moved.folder == ""
        assert "/" not in moved.filename
        assert moved.title == "Renamed Beats"
        assert store.track_path(moved).is_file()
        assert not (cfg.audio_dir / track.filename).exists()

        folders = asyncio.run(store.list_folders())
        paths = [f["path"] for f in folders]
        assert "" in paths
        assert "chill" in paths
        assert "chill/lofi" in paths
    finally:
        store.close()


def test_v1_to_v3_database_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE tracks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            artist TEXT NOT NULL DEFAULT '',
            album TEXT NOT NULL DEFAULT '',
            filename TEXT NOT NULL UNIQUE,
            original_filename TEXT NOT NULL,
            mime_type TEXT NOT NULL DEFAULT '',
            duration_sec REAL NOT NULL,
            size_bytes INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE playlists (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL
        );
        CREATE TABLE playlist_tracks (
            playlist_id TEXT NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
            PRIMARY KEY (playlist_id, position)
        );
        CREATE TABLE settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        INSERT INTO tracks VALUES (
            't1', 'Legacy Song', '', '', 'legacy.wav', 'legacy.wav',
            'audio/wav', 10.0, 1024, '2026-01-01T00:00:00+00:00'
        );
        INSERT INTO playlists VALUES (
            'p1', 'Channel 1', '2026-01-01T00:00:00+00:00'
        );
        PRAGMA user_version = 1;
        """
    )
    conn.close()

    db = Database(db_path)
    db.open()
    try:
        track = db.get_track("t1")
        assert track is not None
        assert track.folder == ""
        assert track.title == "Legacy Song"

        # Existing custom playlist preserved AND 3 permanent channels seeded without name collision
        channels = db.list_channels()
        assert [c.channel_slot for c in channels] == [1, 2, 3]
        assert db.get_playlist("p1") is not None
    finally:
        db.close()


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


def test_permanent_radio_channels_clear_and_add_folder(tmp_path: Path) -> None:
    cfg = StorageConfig(data_dir=tmp_path / "data", max_upload_mb=5)
    store = MediaStore(cfg, Database(cfg.db_path))
    store.initialize()
    try:
        # Three permanent channels are always created on open
        channels = asyncio.run(store.list_channels())
        assert [c.channel_slot for c in channels] == [1, 2, 3]
        assert all(c.is_permanent for c in channels)

        # Permanent channels cannot be deleted, but can be renamed
        with pytest.raises(PermanentPlaylistError):
            asyncio.run(store.delete_playlist(channels[0].id))

        renamed = asyncio.run(store.rename_playlist(channels[0].id, "Synthwave FM"))
        assert renamed.name == "Synthwave FM"
        assert renamed.channel_slot == 1

        # Upload tracks into nested subfolders and bulk-add whole folder to Channel 1
        t_root = asyncio.run(
            store.ingest_stream(bytes_to_chunks(make_wav_bytes(1.0)), "root.wav", folder="")
        )
        t_sub1 = asyncio.run(
            store.ingest_stream(bytes_to_chunks(make_wav_bytes(1.0)), "s1.wav", folder="synth")
        )
        t_sub2 = asyncio.run(
            store.ingest_stream(
                bytes_to_chunks(make_wav_bytes(1.0)), "s2.wav", folder="synth/80s"
            )
        )

        pl, added = asyncio.run(
            store.add_folder_to_playlist(channels[0].id, "synth", recursive=True)
        )
        assert added == 2
        assert {t.id for t in pl.tracks} == {t_sub1.id, t_sub2.id}
        assert t_root.id not in {t.id for t in pl.tracks}

        # Clear all tracks without deleting the channel
        cleared = asyncio.run(store.clear_playlist_tracks(channels[0].id))
        assert cleared.id == channels[0].id
        assert cleared.tracks == ()
        assert asyncio.run(store.get_channel(1)) is not None
    finally:
        store.close()
