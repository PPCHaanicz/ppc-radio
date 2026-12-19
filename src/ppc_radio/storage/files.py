"""Atomic chunked file staging, mutagen metadata validation, and boot reconciliation."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import mutagen

from ppc_radio.config import StorageConfig
from ppc_radio.domain.models import Playlist, Track
from ppc_radio.storage.db import Database, utc_now_iso

logger = logging.getLogger(__name__)

STREAM_CHUNK_SIZE = 64 * 1024  # 64 KB chunks as specified in architecture.md

ALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {".mp3", ".flac", ".wav", ".ogg", ".opus", ".oga", ".m4a", ".aac", ".aiff", ".aif", ".wma"}
)

MIME_TO_EXT: dict[str, str] = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/aiff": ".aiff",
    "audio/x-aiff": ".aiff",
}


class StorageError(Exception):
    """Base error for storage/upload operations."""


class UploadTooLargeError(StorageError):
    """Raised when an incoming audio stream exceeds max_upload_bytes."""


class InvalidAudioError(StorageError):
    """Raised when an uploaded file cannot be parsed as readable audio."""


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    removed_staging_files: int
    removed_stale_db_rows: int
    quarantined_orphan_files: int


@dataclass(frozen=True, slots=True)
class ParsedAudioMeta:
    title: str
    artist: str
    album: str
    duration_sec: float
    mime_type: str
    extension: str


def fsync_dir(directory: Path) -> None:
    """Flush directory entry metadata to disk for power-loss durability."""
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _first_tag(tags: object, keys: tuple[str, ...]) -> str:
    if tags is None:
        return ""
    for key in keys:
        try:
            value = tags.get(key)  # type: ignore[attr-defined]
        except Exception:
            value = None
        if not value:
            continue
        if isinstance(value, (list, tuple)):
            first = str(value[0]).strip()
            if first:
                return first
        else:
            text = str(value).strip()
            if text:
                return text
    return ""


def _parse_audio_file(
    path: Path,
    original_filename: str,
    title_override: str | None = None,
) -> ParsedAudioMeta:
    """Validate audio readability with mutagen and extract duration & tags."""
    try:
        easy = mutagen.File(path, easy=True)
    except Exception:
        easy = None

    raw = easy
    if raw is None or getattr(raw, "info", None) is None:
        try:
            raw = mutagen.File(path)
        except Exception as exc:
            raise InvalidAudioError(f"Unreadable audio file: {exc}") from exc

    if raw is None or getattr(raw, "info", None) is None:
        raise InvalidAudioError("Uploaded file is not a recognized audio format.")

    duration_sec = float(getattr(raw.info, "length", 0.0) or 0.0)
    if duration_sec <= 0.0:
        raise InvalidAudioError("Uploaded audio file has zero or unreadable duration.")

    mimes = getattr(raw, "mime", None) or []
    mime_type = str(mimes[0]) if mimes else "application/octet-stream"

    orig_ext = Path(original_filename).suffix.lower()
    if orig_ext in ALLOWED_EXTENSIONS:
        extension = orig_ext
    else:
        extension = MIME_TO_EXT.get(mime_type, "")
    if extension not in ALLOWED_EXTENSIONS:
        raise InvalidAudioError(
            f"Unsupported audio format ({orig_ext or mime_type})."
        )

    tags = getattr(easy, "tags", None) if easy is not None else getattr(raw, "tags", None)
    fallback_title = Path(original_filename).stem.strip() or "Untitled"
    title = (
        (title_override or "").strip()
        or _first_tag(tags, ("title", "TIT2", "\xa9nam"))
        or fallback_title
    )
    artist = _first_tag(tags, ("artist", "TPE1", "\xa9ART"))
    album = _first_tag(tags, ("album", "TALB", "\xa9alb"))

    return ParsedAudioMeta(
        title=title,
        artist=artist,
        album=album,
        duration_sec=duration_sec,
        mime_type=mime_type,
        extension=extension,
    )


class MediaStore:
    """Coordinates SQLite metadata with atomic on-disk audio file management."""

    def __init__(self, config: StorageConfig, db: Database) -> None:
        self._config = config
        self._db = db

    @property
    def config(self) -> StorageConfig:
        return self._config

    @property
    def db(self) -> Database:
        return self._db

    def initialize(self) -> ReconciliationReport:
        """Create required directories, open SQLite in WAL mode, and reconcile disk vs DB."""
        self._config.data_dir.mkdir(parents=True, exist_ok=True)
        self._config.audio_dir.mkdir(parents=True, exist_ok=True)
        self._config.staging_dir.mkdir(parents=True, exist_ok=True)
        self._config.quarantine_dir.mkdir(parents=True, exist_ok=True)
        self._db.open()
        return self.reconcile()

    def close(self) -> None:
        self._db.close()

    def track_path(self, track: Track) -> Path:
        return self._config.audio_dir / track.filename

    def reconcile(self) -> ReconciliationReport:
        """Boot-time integrity check: sweep staging, drop missing DB rows, quarantine orphans."""
        removed_staging = 0
        for entry in self._config.staging_dir.iterdir():
            if entry.is_file():
                _safe_unlink(entry)
                removed_staging += 1
        if removed_staging:
            fsync_dir(self._config.staging_dir)
            logger.warning("Reconciliation removed %d incomplete staging file(s).", removed_staging)

        tracks = self._db.list_tracks()
        known_filenames: set[str] = set()
        removed_stale = 0
        for track in tracks:
            expected_path = self.track_path(track)
            if not expected_path.is_file():
                logger.warning(
                    "Reconciliation removing stale DB track %s (%s): file missing on disk.",
                    track.id,
                    track.filename,
                )
                self._db.delete_track(track.id)
                removed_stale += 1
            else:
                known_filenames.add(track.filename)

        quarantined = 0
        for entry in self._config.audio_dir.iterdir():
            if entry.is_file() and entry.name not in known_filenames:
                target = self._config.quarantine_dir / entry.name
                if target.exists():
                    target = self._config.quarantine_dir / f"{uuid.uuid4().hex}_{entry.name}"
                logger.warning(
                    "Reconciliation quarantining orphaned audio file %s -> %s",
                    entry.name,
                    target.name,
                )
                os.replace(entry, target)
                quarantined += 1
        if quarantined:
            fsync_dir(self._config.audio_dir)
            fsync_dir(self._config.quarantine_dir)

        report = ReconciliationReport(
            removed_staging_files=removed_staging,
            removed_stale_db_rows=removed_stale,
            quarantined_orphan_files=quarantined,
        )
        logger.info(
            "Storage reconciliation complete: staging_cleaned=%d stale_rows=%d quarantined=%d",
            report.removed_staging_files,
            report.removed_stale_db_rows,
            report.quarantined_orphan_files,
        )
        return report

    async def ingest_stream(
        self,
        chunks: AsyncIterator[bytes],
        original_filename: str,
        *,
        title_override: str | None = None,
    ) -> Track:
        """Stream upload chunks directly to staging, validate, fsync, replace, and insert DB row."""
        clean_orig = Path(original_filename or "upload").name
        track_id = uuid.uuid4().hex
        part_path = self._config.staging_dir / f"{track_id}.part"
        max_bytes = self._config.max_upload_bytes
        total_bytes = 0

        try:
            with part_path.open("wb") as f:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise UploadTooLargeError(
                            f"Upload exceeds maximum allowed size of {self._config.max_upload_mb} MB."
                        )
                    await asyncio.to_thread(f.write, chunk)
                if total_bytes == 0:
                    raise InvalidAudioError("Uploaded file is empty.")
                await asyncio.to_thread(self._flush_and_fsync_file, f)

            return await asyncio.to_thread(
                self._finalize_staged_upload,
                track_id,
                part_path,
                clean_orig,
                total_bytes,
                title_override,
            )
        except Exception:
            _safe_unlink(part_path)
            raise

    @staticmethod
    def _flush_and_fsync_file(file_obj: object) -> None:
        file_obj.flush()  # type: ignore[attr-defined]
        os.fsync(file_obj.fileno())  # type: ignore[attr-defined]

    def _finalize_staged_upload(
        self,
        track_id: str,
        part_path: Path,
        original_filename: str,
        size_bytes: int,
        title_override: str | None,
    ) -> Track:
        meta = _parse_audio_file(part_path, original_filename, title_override=title_override)
        final_filename = f"{track_id}{meta.extension}"
        final_path = self._config.audio_dir / final_filename

        os.replace(part_path, final_path)
        fsync_dir(self._config.audio_dir)

        track = Track(
            id=track_id,
            title=meta.title,
            artist=meta.artist,
            album=meta.album,
            filename=final_filename,
            original_filename=original_filename,
            mime_type=meta.mime_type,
            duration_sec=meta.duration_sec,
            size_bytes=size_bytes,
            created_at=utc_now_iso(),
        )
        try:
            self._db.add_track(track)
        except Exception:
            _safe_unlink(final_path)
            fsync_dir(self._config.audio_dir)
            raise
        return track

    async def delete_track(self, track_id: str) -> Track | None:
        return await asyncio.to_thread(self._delete_track_sync, track_id)

    def _delete_track_sync(self, track_id: str) -> Track | None:
        deleted = self._db.delete_track(track_id)
        if deleted is None:
            return None
        _safe_unlink(self.track_path(deleted))
        fsync_dir(self._config.audio_dir)
        return deleted

    # Async convenience wrappers around DB methods so event loop stays responsive
    async def list_tracks(self) -> list[Track]:
        return await asyncio.to_thread(self._db.list_tracks)

    async def get_track(self, track_id: str) -> Track | None:
        return await asyncio.to_thread(self._db.get_track, track_id)

    async def list_playlists(self) -> list[Playlist]:
        return await asyncio.to_thread(self._db.list_playlists)

    async def get_playlist(self, playlist_id: str) -> Playlist | None:
        return await asyncio.to_thread(self._db.get_playlist, playlist_id)

    async def create_playlist(self, name: str) -> Playlist:
        return await asyncio.to_thread(self._db.create_playlist, name)

    async def rename_playlist(self, playlist_id: str, new_name: str) -> Playlist:
        return await asyncio.to_thread(self._db.rename_playlist, playlist_id, new_name)

    async def delete_playlist(self, playlist_id: str) -> bool:
        return await asyncio.to_thread(self._db.delete_playlist, playlist_id)

    async def add_track_to_playlist(self, playlist_id: str, track_id: str) -> Playlist:
        return await asyncio.to_thread(self._db.add_track_to_playlist, playlist_id, track_id)

    async def remove_track_from_playlist(self, playlist_id: str, position: int) -> Playlist:
        return await asyncio.to_thread(
            self._db.remove_track_from_playlist, playlist_id, position
        )

    async def set_playlist_tracks(self, playlist_id: str, track_ids: list[str]) -> Playlist:
        return await asyncio.to_thread(self._db.set_playlist_tracks, playlist_id, track_ids)

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        return await asyncio.to_thread(self._db.get_setting, key, default)

    async def set_setting(self, key: str, value: str) -> None:
        await asyncio.to_thread(self._db.set_setting, key, value)
