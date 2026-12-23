"""Crash-safe SQLite database setup, schema migrations, and repositories."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

from ppc_radio.domain.models import RADIO_CHANNEL_SLOTS, Playlist, Track

SCHEMA_VERSION = 3

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS tracks (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        artist TEXT NOT NULL DEFAULT '',
        album TEXT NOT NULL DEFAULT '',
        filename TEXT NOT NULL UNIQUE,
        folder TEXT NOT NULL DEFAULT '',
        original_filename TEXT NOT NULL,
        mime_type TEXT NOT NULL DEFAULT '',
        duration_sec REAL NOT NULL,
        size_bytes INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_tracks_folder
        ON tracks(folder)
    """,
    """
    CREATE TABLE IF NOT EXISTS playlists (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        channel_slot INTEGER UNIQUE,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS playlist_tracks (
        playlist_id TEXT NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
        position INTEGER NOT NULL,
        track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
        PRIMARY KEY (playlist_id, position)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_playlist_tracks_track_id
        ON playlist_tracks(track_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
)


class DuplicatePlaylistError(ValueError):
    """Raised when creating or renaming a playlist to a name that already exists."""


class PermanentPlaylistError(ValueError):
    """Raised when attempting to delete a permanent radio channel playlist."""


class NotFoundError(LookupError):
    """Raised when a requested track or playlist does not exist."""


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Database:
    """Thread-safe SQLite wrapper configured for flash-media power-loss safety."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    @property
    def db_path(self) -> Path:
        return self._db_path

    def open(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self._db_path,
                check_same_thread=False,
                isolation_level=None,  # Explicit transaction control
            )
            conn.row_factory = sqlite3.Row
            self._apply_pragmas(conn)
            self._migrate(conn)
            self._ensure_radio_channels(conn)
            self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Database has not been opened. Call open() first.")
        return self._conn

    @staticmethod
    def _apply_pragmas(conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        current_version = conn.execute("PRAGMA user_version;").fetchone()[0]
        if current_version < 1:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for stmt in SCHEMA_STATEMENTS:
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            return

        if current_version < 2:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(tracks);").fetchall()
                }
                if "folder" not in cols:
                    conn.execute(
                        "ALTER TABLE tracks ADD COLUMN folder TEXT NOT NULL DEFAULT '';"
                    )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tracks_folder ON tracks(folder);"
                )
                conn.execute("PRAGMA user_version = 2;")
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

        if current_version < 3:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                pl_cols = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(playlists);").fetchall()
                }
                if "channel_slot" not in pl_cols:
                    # SQLite cannot add a UNIQUE column directly via ALTER TABLE; add column + unique index
                    conn.execute(
                        "ALTER TABLE playlists ADD COLUMN channel_slot INTEGER;"
                    )
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_playlists_channel_slot "
                    "ON playlists(channel_slot) WHERE channel_slot IS NOT NULL;"
                )
                conn.execute("PRAGMA user_version = 3;")
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    @staticmethod
    def _ensure_radio_channels(conn: sqlite3.Connection) -> None:
        """Guarantee that the permanent radio channel playlists (1..3) always exist."""
        conn.execute("BEGIN IMMEDIATE;")
        try:
            for slot in RADIO_CHANNEL_SLOTS:
                existing = conn.execute(
                    "SELECT 1 FROM playlists WHERE channel_slot = ?", (slot,)
                ).fetchone()
                if existing:
                    continue

                base_name = f"Channel {slot}"
                name = base_name
                suffix = 1
                while conn.execute(
                    "SELECT 1 FROM playlists WHERE name = ?", (name,)
                ).fetchone():
                    suffix += 1
                    name = f"{base_name} ({suffix})"

                conn.execute(
                    "INSERT INTO playlists (id, name, channel_slot, created_at) VALUES (?, ?, ?, ?)",
                    (f"channel-{slot}", name, slot, utc_now_iso()),
                )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    # ------------------------------------------------------------------
    # Tracks
    # ------------------------------------------------------------------

    def add_track(self, track: Track) -> Track:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO tracks (
                        id, title, artist, album, filename, folder, original_filename,
                        mime_type, duration_sec, size_bytes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        track.id,
                        track.title,
                        track.artist,
                        track.album,
                        track.filename,
                        track.folder,
                        track.original_filename,
                        track.mime_type,
                        track.duration_sec,
                        track.size_bytes,
                        track.created_at,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            return track

    def get_track(self, track_id: str) -> Track | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT * FROM tracks WHERE id = ?", (track_id,)
            ).fetchone()
            return self._row_to_track(row) if row else None

    def list_tracks(
        self, *, folder: str | None = None, recursive: bool = False
    ) -> list[Track]:
        with self._lock:
            conn = self._require_conn()
            if folder is None:
                rows = conn.execute(
                    "SELECT * FROM tracks ORDER BY folder ASC, created_at DESC, title ASC"
                ).fetchall()
            elif recursive and folder:
                rows = conn.execute(
                    """
                    SELECT * FROM tracks
                    WHERE folder = ? OR folder LIKE ?
                    ORDER BY folder ASC, title ASC
                    """,
                    (folder, f"{folder}/%"),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tracks WHERE folder = ? ORDER BY created_at DESC, title ASC",
                    (folder,),
                ).fetchall()
            return [self._row_to_track(r) for r in rows]

    def update_track(
        self,
        track_id: str,
        *,
        title: str | None = None,
        folder: str | None = None,
        filename: str | None = None,
    ) -> Track:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT * FROM tracks WHERE id = ?", (track_id,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK;")
                    raise NotFoundError(f"Track not found: {track_id}")

                new_title = title if title is not None else row["title"]
                new_folder = folder if folder is not None else row["folder"]
                new_filename = filename if filename is not None else row["filename"]

                conn.execute(
                    "UPDATE tracks SET title = ?, folder = ?, filename = ? WHERE id = ?",
                    (new_title, new_folder, new_filename, track_id),
                )
                conn.execute("COMMIT;")
                updated = conn.execute(
                    "SELECT * FROM tracks WHERE id = ?", (track_id,)
                ).fetchone()
                assert updated is not None
                return self._row_to_track(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def delete_track(self, track_id: str) -> Track | None:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT * FROM tracks WHERE id = ?", (track_id,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK;")
                    return None
                # Find affected playlists so we can compact positions after CASCADE delete
                affected_playlists = [
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT playlist_id FROM playlist_tracks WHERE track_id = ?",
                        (track_id,),
                    ).fetchall()
                ]
                conn.execute("DELETE FROM tracks WHERE id = ?", (track_id,))
                for pl_id in affected_playlists:
                    self._compact_playlist_positions_locked(conn, pl_id)
                conn.execute("COMMIT;")
                return self._row_to_track(row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    # ------------------------------------------------------------------
    # Playlists
    # ------------------------------------------------------------------

    def create_playlist(self, name: str) -> Playlist:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Playlist name cannot be empty.")
        playlist = Playlist(
            id=uuid.uuid4().hex,
            name=clean_name,
            created_at=utc_now_iso(),
            tracks=(),
        )
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    "INSERT INTO playlists (id, name, created_at) VALUES (?, ?, ?)",
                    (playlist.id, playlist.name, playlist.created_at),
                )
                conn.execute("COMMIT;")
            except sqlite3.IntegrityError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise DuplicatePlaylistError(
                    f"Playlist '{clean_name}' already exists."
                ) from exc
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            return playlist

    def list_playlists(self) -> list[Playlist]:
        with self._lock:
            conn = self._require_conn()
            pl_rows = conn.execute(
                """
                SELECT id, name, channel_slot, created_at
                FROM playlists
                ORDER BY CASE WHEN channel_slot IS NULL THEN 1 ELSE 0 END,
                         channel_slot ASC,
                         name ASC
                """
            ).fetchall()
            playlists: list[Playlist] = []
            for pl_row in pl_rows:
                tracks = self._get_playlist_tracks_locked(conn, pl_row["id"])
                playlists.append(
                    Playlist(
                        id=pl_row["id"],
                        name=pl_row["name"],
                        channel_slot=pl_row["channel_slot"],
                        created_at=pl_row["created_at"],
                        tracks=tracks,
                    )
                )
            return playlists

    def list_channels(self) -> list[Playlist]:
        with self._lock:
            conn = self._require_conn()
            pl_rows = conn.execute(
                """
                SELECT id, name, channel_slot, created_at
                FROM playlists
                WHERE channel_slot IS NOT NULL
                ORDER BY channel_slot ASC
                """
            ).fetchall()
            return [
                Playlist(
                    id=r["id"],
                    name=r["name"],
                    channel_slot=r["channel_slot"],
                    created_at=r["created_at"],
                    tracks=self._get_playlist_tracks_locked(conn, r["id"]),
                )
                for r in pl_rows
            ]

    def get_channel(self, channel_slot: int) -> Playlist | None:
        with self._lock:
            conn = self._require_conn()
            pl_row = conn.execute(
                "SELECT id, name, channel_slot, created_at FROM playlists WHERE channel_slot = ?",
                (channel_slot,),
            ).fetchone()
            if pl_row is None:
                return None
            return Playlist(
                id=pl_row["id"],
                name=pl_row["name"],
                channel_slot=pl_row["channel_slot"],
                created_at=pl_row["created_at"],
                tracks=self._get_playlist_tracks_locked(conn, pl_row["id"]),
            )

    def get_playlist(self, playlist_id: str) -> Playlist | None:
        with self._lock:
            conn = self._require_conn()
            pl_row = conn.execute(
                "SELECT id, name, channel_slot, created_at FROM playlists WHERE id = ?",
                (playlist_id,),
            ).fetchone()
            if pl_row is None:
                return None
            tracks = self._get_playlist_tracks_locked(conn, playlist_id)
            return Playlist(
                id=pl_row["id"],
                name=pl_row["name"],
                channel_slot=pl_row["channel_slot"],
                created_at=pl_row["created_at"],
                tracks=tracks,
            )

    def rename_playlist(self, playlist_id: str, new_name: str) -> Playlist:
        clean_name = new_name.strip()
        if not clean_name:
            raise ValueError("Playlist name cannot be empty.")
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    "UPDATE playlists SET name = ? WHERE id = ?",
                    (clean_name, playlist_id),
                )
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK;")
                    raise NotFoundError(f"Playlist not found: {playlist_id}")
                conn.execute("COMMIT;")
            except sqlite3.IntegrityError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise DuplicatePlaylistError(
                    f"Playlist '{clean_name}' already exists."
                ) from exc
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            pl = self.get_playlist(playlist_id)
            assert pl is not None
            return pl

    def delete_playlist(self, playlist_id: str) -> bool:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT channel_slot FROM playlists WHERE id = ?", (playlist_id,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK;")
                    return False
                if row["channel_slot"] is not None:
                    conn.execute("ROLLBACK;")
                    raise PermanentPlaylistError(
                        f"Radio channel {row['channel_slot']} is permanent and cannot be deleted."
                    )
                cur = conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
                conn.execute("COMMIT;")
                return cur.rowcount > 0
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def add_track_to_playlist(self, playlist_id: str, track_id: str) -> Playlist:
        return self.add_tracks_to_playlist(playlist_id, [track_id])

    def add_tracks_to_playlist(
        self, playlist_id: str, track_ids: list[str]
    ) -> Playlist:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if not conn.execute(
                    "SELECT 1 FROM playlists WHERE id = ?", (playlist_id,)
                ).fetchone():
                    conn.execute("ROLLBACK;")
                    raise NotFoundError(f"Playlist not found: {playlist_id}")
                next_pos = conn.execute(
                    "SELECT COALESCE(MAX(position) + 1, 0) FROM playlist_tracks WHERE playlist_id = ?",
                    (playlist_id,),
                ).fetchone()[0]
                for offset, tid in enumerate(track_ids):
                    if not conn.execute(
                        "SELECT 1 FROM tracks WHERE id = ?", (tid,)
                    ).fetchone():
                        conn.execute("ROLLBACK;")
                        raise NotFoundError(f"Track not found: {tid}")
                    conn.execute(
                        "INSERT INTO playlist_tracks (playlist_id, position, track_id) VALUES (?, ?, ?)",
                        (playlist_id, next_pos + offset, tid),
                    )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            pl = self.get_playlist(playlist_id)
            assert pl is not None
            return pl

    def clear_playlist_tracks(self, playlist_id: str) -> Playlist:
        return self.set_playlist_tracks(playlist_id, [])

    def remove_track_from_playlist(self, playlist_id: str, position: int) -> Playlist:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if not conn.execute(
                    "SELECT 1 FROM playlists WHERE id = ?", (playlist_id,)
                ).fetchone():
                    conn.execute("ROLLBACK;")
                    raise NotFoundError(f"Playlist not found: {playlist_id}")
                cur = conn.execute(
                    "DELETE FROM playlist_tracks WHERE playlist_id = ? AND position = ?",
                    (playlist_id, position),
                )
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK;")
                    raise NotFoundError(
                        f"Position {position} not found in playlist {playlist_id}"
                    )
                self._compact_playlist_positions_locked(conn, playlist_id)
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            pl = self.get_playlist(playlist_id)
            assert pl is not None
            return pl

    def set_playlist_tracks(self, playlist_id: str, track_ids: list[str]) -> Playlist:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if not conn.execute(
                    "SELECT 1 FROM playlists WHERE id = ?", (playlist_id,)
                ).fetchone():
                    conn.execute("ROLLBACK;")
                    raise NotFoundError(f"Playlist not found: {playlist_id}")
                conn.execute(
                    "DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,)
                )
                for idx, tid in enumerate(track_ids):
                    if not conn.execute(
                        "SELECT 1 FROM tracks WHERE id = ?", (tid,)
                    ).fetchone():
                        conn.execute("ROLLBACK;")
                        raise NotFoundError(f"Track not found: {tid}")
                    conn.execute(
                        "INSERT INTO playlist_tracks (playlist_id, position, track_id) VALUES (?, ?, ?)",
                        (playlist_id, idx, tid),
                    )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            pl = self.get_playlist(playlist_id)
            assert pl is not None
            return pl

    # ------------------------------------------------------------------
    # Settings (debounced persistence for volume, muted, etc.)
    # ------------------------------------------------------------------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO settings (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, value),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_track(row: sqlite3.Row) -> Track:
        return Track(
            id=row["id"],
            title=row["title"],
            artist=row["artist"],
            album=row["album"],
            filename=row["filename"],
            folder=row["folder"],
            original_filename=row["original_filename"],
            mime_type=row["mime_type"],
            duration_sec=float(row["duration_sec"]),
            size_bytes=int(row["size_bytes"]),
            created_at=row["created_at"],
        )

    def _get_playlist_tracks_locked(
        self, conn: sqlite3.Connection, playlist_id: str
    ) -> tuple[Track, ...]:
        rows = conn.execute(
            """
            SELECT t.*
            FROM playlist_tracks pt
            JOIN tracks t ON t.id = pt.track_id
            WHERE pt.playlist_id = ?
            ORDER BY pt.position ASC
            """,
            (playlist_id,),
        ).fetchall()
        return tuple(self._row_to_track(r) for r in rows)

    @staticmethod
    def _compact_playlist_positions_locked(
        conn: sqlite3.Connection, playlist_id: str
    ) -> None:
        rows = conn.execute(
            "SELECT track_id FROM playlist_tracks WHERE playlist_id = ? ORDER BY position ASC",
            (playlist_id,),
        ).fetchall()
        conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
        for idx, row in enumerate(rows):
            conn.execute(
                "INSERT INTO playlist_tracks (playlist_id, position, track_id) VALUES (?, ?, ?)",
                (playlist_id, idx, row["track_id"]),
            )
