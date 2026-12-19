"""Core domain models for ppc-radio (zero HTTP or hardware dependencies)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class PlaybackStatus(StrEnum):
    STOPPED = "stopped"
    PLAYING = "playing"
    PAUSED = "paused"


class QueueTier(StrEnum):
    NORMAL = "normal"
    PRIORITY = "priority"


@dataclass(frozen=True, slots=True)
class Track:
    id: str
    title: str
    artist: str
    album: str
    filename: str
    original_filename: str
    mime_type: str
    duration_sec: float
    size_bytes: int
    created_at: str
    folder: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "filename": self.filename,
            "folder": self.folder,
            "original_filename": self.original_filename,
            "mime_type": self.mime_type,
            "duration_sec": round(self.duration_sec, 3),
            "size_bytes": self.size_bytes,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class Playlist:
    id: str
    name: str
    created_at: str
    tracks: tuple[Track, ...] = ()

    def to_dict(self, *, include_tracks: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "created_at": self.created_at,
            "track_count": len(self.tracks),
        }
        if include_tracks:
            data["tracks"] = [t.to_dict() for t in self.tracks]
        return data


@dataclass(frozen=True, slots=True)
class QueueItem:
    uid: str
    track: Track
    tier: QueueTier

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "tier": str(self.tier),
            "track": self.track.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class InterruptedState:
    queue_item: QueueItem
    position_sec: float
    was_playing: bool
    previous_volume: int | None = None


@dataclass(frozen=True, slots=True)
class PlaybackSnapshot:
    status: PlaybackStatus
    current_item: QueueItem | None
    active_tier: QueueTier | None
    position_sec: float
    duration_sec: float
    volume: int
    muted: bool
    normal_queue: tuple[QueueItem, ...]
    priority_queue: tuple[QueueItem, ...]
    interrupted: bool
    interrupted_track: Track | None
    server_timestamp: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": str(self.status),
            "track_id": self.current_item.track.id if self.current_item else None,
            "current_item": self.current_item.to_dict() if self.current_item else None,
            "active_tier": str(self.active_tier) if self.active_tier else None,
            "position_sec": round(self.position_sec, 3),
            "duration_sec": round(self.duration_sec, 3),
            "volume": self.volume,
            "muted": self.muted,
            "normal_queue": [item.to_dict() for item in self.normal_queue],
            "priority_queue": [item.to_dict() for item in self.priority_queue],
            "interrupted": self.interrupted,
            "interrupted_track": (
                self.interrupted_track.to_dict() if self.interrupted_track else None
            ),
            "server_timestamp": self.server_timestamp,
        }
