"""Atomic chunked file staging, subfolder management, mutagen validation, and library scanning."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import mutagen

from ppc_radio.config import StorageConfig
from ppc_radio.domain.models import Playlist, Track
from ppc_radio.storage.db import Database, NotFoundError, utc_now_iso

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
    imported_tracks: int
    quarantined_corrupt_files: int
    skipped_invalid_files: int = 0
    removed_track_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "removed_staging_files": self.removed_staging_files,
            "removed_stale_db_rows": self.removed_stale_db_rows,
            "imported_tracks": self.imported_tracks,
            "quarantined_corrupt_files": self.quarantined_corrupt_files,
            "skipped_invalid_files": self.skipped_invalid_files,
        }


@dataclass(frozen=True, slots=True)
class ParsedAudioMeta:
    title: str
    artist: str
    album: str
    duration_sec: float
    mime_type: str
    extension: str


def normalize_folder(raw: str | None) -> str:
    """Validate and normalize a relative audio subfolder path to POSIX form ('' for root)."""
    if raw is None:
        return ""
    cleaned = raw.replace("\\", "/").strip()
    if not cleaned or cleaned == "/":
        return ""
    if "\x00" in cleaned:
        raise ValueError("Folder path contains invalid characters.")

    raw_parts = cleaned.strip("/").split("/")
    parts: list[str] = []
    for part in raw_parts:
        seg = part.strip()
        if not seg or seg in {".", ".."}:
            raise ValueError(f"Invalid folder path segment in {raw!r}.")
        if seg.startswith("."):
            raise ValueError("Hidden folder names starting with '.' are not allowed.")
        if any(ord(ch) < 32 for ch in seg):
            raise ValueError("Folder path contains control characters.")
        parts.append(seg)
    return "/".join(parts)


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
    """Coordinates SQLite metadata with atomic on-disk audio file and subfolder management."""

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
        return self.reconcile(sweep_staging=True, quarantine_corrupt=True)

    def close(self) -> None:
        self._db.close()

    def _safe_audio_path(self, rel_posix: str) -> Path:
        root = self._config.audio_dir.resolve()
        candidate = (root / PurePosixPath(rel_posix)).resolve()
        if not candidate.is_relative_to(root):
            raise ValueError(f"Path escapes audio directory: {rel_posix!r}")
        return candidate

    def track_path(self, track: Track) -> Path:
        return self._safe_audio_path(track.filename)

    def reconcile(
        self,
        *,
        sweep_staging: bool = True,
        quarantine_corrupt: bool = True,
    ) -> ReconciliationReport:
        """Sync SQLite with audio_dir recursively: import manual files, prune missing rows."""
        removed_staging = 0
        if sweep_staging:
            for entry in self._config.staging_dir.iterdir():
                if entry.is_file():
                    _safe_unlink(entry)
                    removed_staging += 1
            if removed_staging:
                fsync_dir(self._config.staging_dir)
                logger.warning(
                    "Reconciliation removed %d incomplete staging file(s).", removed_staging
                )

        tracks = self._db.list_tracks()
        known_rel_paths: set[str] = set()
        removed_stale = 0
        removed_ids: list[str] = []
        for track in tracks:
            try:
                expected_path = self.track_path(track)
            except ValueError:
                expected_path = None
            if expected_path is None or not expected_path.is_file():
                logger.warning(
                    "Reconciliation removing stale DB track %s (%s): file missing on disk.",
                    track.id,
                    track.filename,
                )
                self._db.delete_track(track.id)
                removed_stale += 1
                removed_ids.append(track.id)
            else:
                known_rel_paths.add(track.filename)

        imported = 0
        quarantined = 0
        skipped_invalid = 0
        audio_root = self._config.audio_dir.resolve()
        quarantined_dirs: set[Path] = set()

        for dirpath_str, dirnames, filenames in os.walk(audio_root):
            # Skip hidden directories (e.g., .Trash, .AppleDouble)
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            dirpath = Path(dirpath_str)
            rel_dir = dirpath.relative_to(audio_root)
            folder = "" if rel_dir == Path(".") else rel_dir.as_posix()

            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                entry = dirpath / fname
                rel_posix = f"{folder}/{fname}" if folder else fname
                if rel_posix in known_rel_paths:
                    continue
                if entry.suffix.lower() not in ALLOWED_EXTENSIONS:
                    # Leave non-audio companion files (e.g. cover.jpg, notes.txt) untouched
                    continue

                try:
                    meta = _parse_audio_file(entry, fname)
                except InvalidAudioError as exc:
                    if quarantine_corrupt:
                        target = self._config.quarantine_dir / fname
                        if target.exists():
                            target = self._config.quarantine_dir / f"{uuid.uuid4().hex}_{fname}"
                        logger.warning(
                            "Reconciliation quarantining corrupt audio file %s (%s) -> %s",
                            rel_posix,
                            exc,
                            target.name,
                        )
                        os.replace(entry, target)
                        quarantined += 1
                        quarantined_dirs.add(dirpath)
                    else:
                        logger.warning(
                            "Library scan skipping unreadable audio file %s: %s",
                            rel_posix,
                            exc,
                        )
                        skipped_invalid += 1
                    continue

                track = Track(
                    id=uuid.uuid4().hex,
                    title=meta.title,
                    artist=meta.artist,
                    album=meta.album,
                    filename=rel_posix,
                    folder=folder,
                    original_filename=fname,
                    mime_type=meta.mime_type,
                    duration_sec=meta.duration_sec,
                    size_bytes=entry.stat().st_size,
                    created_at=utc_now_iso(),
                )
                self._db.add_track(track)
                known_rel_paths.add(rel_posix)
                imported += 1

        if quarantined:
            for d in quarantined_dirs:
                fsync_dir(d)
            fsync_dir(self._config.quarantine_dir)

        report = ReconciliationReport(
            removed_staging_files=removed_staging,
            removed_stale_db_rows=removed_stale,
            imported_tracks=imported,
            quarantined_corrupt_files=quarantined,
            skipped_invalid_files=skipped_invalid,
            removed_track_ids=tuple(removed_ids),
        )
        logger.info(
            "Library reconciliation complete: staging_cleaned=%d stale_rows=%d imported=%d quarantined=%d skipped=%d",
            report.removed_staging_files,
            report.removed_stale_db_rows,
            report.imported_tracks,
            report.quarantined_corrupt_files,
            report.skipped_invalid_files,
        )
        return report

    async def scan_library(self) -> ReconciliationReport:
        """On-demand live scan of audio_dir (safe while uploads are in progress)."""
        return await asyncio.to_thread(
            self.reconcile, sweep_staging=False, quarantine_corrupt=False
        )

    # ------------------------------------------------------------------
    # Folders
    # ------------------------------------------------------------------

    def _create_folder_sync(self, folder: str) -> str:
        norm = normalize_folder(folder)
        if not norm:
            raise ValueError("Folder name cannot be empty.")
        target = self._safe_audio_path(norm)
        target.mkdir(parents=True, exist_ok=True)
        fsync_dir(target)
        if target.parent != target:
            fsync_dir(target.parent)
        return norm

    async def create_folder(self, folder: str) -> str:
        return await asyncio.to_thread(self._create_folder_sync, folder)

    def _list_folders_sync(self) -> list[dict[str, Any]]:
        tracks = self._db.list_tracks()
        counts = Counter(t.folder for t in tracks)

        folder_set: set[str] = {""}
        folder_set.update(counts.keys())

        audio_root = self._config.audio_dir.resolve()
        if audio_root.exists():
            for dirpath_str, dirnames, _ in os.walk(audio_root):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                rel_dir = Path(dirpath_str).relative_to(audio_root)
                if rel_dir != Path("."):
                    folder_set.add(rel_dir.as_posix())

        ordered = [""] + sorted(f for f in folder_set if f)
        return [{"path": path, "track_count": counts.get(path, 0)} for path in ordered]

    async def list_folders(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_folders_sync)

    # ------------------------------------------------------------------
    # Atomic Streaming Uploads & Track Mutations
    # ------------------------------------------------------------------

    async def ingest_stream(
        self,
        chunks: AsyncIterator[bytes],
        original_filename: str,
        *,
        title_override: str | None = None,
        folder: str = "",
    ) -> Track:
        """Stream upload chunks directly to staging, validate, fsync, replace, and insert DB row."""
        norm_folder = normalize_folder(folder)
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
                norm_folder,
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
        folder: str,
    ) -> Track:
        meta = _parse_audio_file(part_path, original_filename, title_override=title_override)
        basename = f"{track_id}{meta.extension}"
        rel_posix = f"{folder}/{basename}" if folder else basename
        final_path = self._safe_audio_path(rel_posix)
        final_path.parent.mkdir(parents=True, exist_ok=True)

        os.replace(part_path, final_path)
        fsync_dir(final_path.parent)

        track = Track(
            id=track_id,
            title=meta.title,
            artist=meta.artist,
            album=meta.album,
            filename=rel_posix,
            folder=folder,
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
            fsync_dir(final_path.parent)
            raise
        return track

    def _update_track_sync(
        self,
        track_id: str,
        *,
        folder: str | None = None,
        title: str | None = None,
    ) -> Track:
        existing = self._db.get_track(track_id)
        if existing is None:
            raise NotFoundError(f"Track not found: {track_id}")

        clean_title: str | None = None
        if title is not None:
            clean_title = title.strip()
            if not clean_title:
                raise ValueError("Track title cannot be empty.")

        new_folder = existing.folder
        new_rel_posix = existing.filename
        if folder is not None:
            target_folder = normalize_folder(folder)
            if target_folder != existing.folder:
                src_path = self.track_path(existing)
                basename = PurePosixPath(existing.filename).name
                candidate_rel = f"{target_folder}/{basename}" if target_folder else basename
                dst_path = self._safe_audio_path(candidate_rel)
                if dst_path.exists():
                    stem = Path(basename).stem
                    suffix = Path(basename).suffix
                    basename = f"{stem}_{uuid.uuid4().hex[:8]}{suffix}"
                    candidate_rel = f"{target_folder}/{basename}" if target_folder else basename
                    dst_path = self._safe_audio_path(candidate_rel)

                dst_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src_path, dst_path)
                fsync_dir(dst_path.parent)
                if src_path.parent != dst_path.parent and src_path.parent.exists():
                    fsync_dir(src_path.parent)
                new_folder = target_folder
                new_rel_posix = candidate_rel

        return self._db.update_track(
            track_id,
            title=clean_title,
            folder=new_folder,
            filename=new_rel_posix,
        )

    async def update_track(
        self,
        track_id: str,
        *,
        folder: str | None = None,
        title: str | None = None,
    ) -> Track:
        return await asyncio.to_thread(
            self._update_track_sync, track_id, folder=folder, title=title
        )

    async def delete_track(self, track_id: str) -> Track | None:
        return await asyncio.to_thread(self._delete_track_sync, track_id)

    def _delete_track_sync(self, track_id: str) -> Track | None:
        deleted = self._db.delete_track(track_id)
        if deleted is None:
            return None
        target = self.track_path(deleted)
        _safe_unlink(target)
        if target.parent.exists():
            fsync_dir(target.parent)
        return deleted

    # Async convenience wrappers around DB methods so event loop stays responsive
    async def list_tracks(self, *, folder: str | None = None) -> list[Track]:
        norm = normalize_folder(folder) if folder is not None else None
        return await asyncio.to_thread(self._db.list_tracks, folder=norm)

    async def get_track(self, track_id: str) -> Track | None:
        return await asyncio.to_thread(self._db.get_track, track_id)

    async def list_playlists(self) -> list[Playlist]:
        return await asyncio.to_thread(self._db.list_playlists)

    async def list_channels(self) -> list[Playlist]:
        return await asyncio.to_thread(self._db.list_channels)

    async def get_channel(self, channel_slot: int) -> Playlist | None:
        return await asyncio.to_thread(self._db.get_channel, channel_slot)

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

    async def add_folder_to_playlist(
        self, playlist_id: str, folder: str, *, recursive: bool = True
    ) -> tuple[Playlist, int]:
        norm = normalize_folder(folder)
        tracks = await asyncio.to_thread(
            self._db.list_tracks, folder=norm, recursive=(recursive and bool(norm))
        )
        track_ids = [t.id for t in tracks]
        playlist = await asyncio.to_thread(
            self._db.add_tracks_to_playlist, playlist_id, track_ids
        )
        return playlist, len(track_ids)

    async def clear_playlist_tracks(self, playlist_id: str) -> Playlist:
        return await asyncio.to_thread(self._db.clear_playlist_tracks, playlist_id)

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
