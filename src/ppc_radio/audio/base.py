"""AudioBackend protocol and in-memory mock implementation for dev/testing."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

EofCallback = Callable[[], Awaitable[None]]
ErrorCallback = Callable[[str], Awaitable[None]]


class AudioBackendError(RuntimeError):
    """Raised when the underlying audio backend fails to execute a command."""


class AudioBackend(Protocol):
    """Stateless single-deck audio engine contract (implemented by mpv IPC or mock)."""

    async def start(self) -> None:
        """Start/connect the audio backend."""
        ...

    async def stop(self) -> None:
        """Shut down the audio backend cleanly."""
        ...

    async def load_file(
        self,
        path: Path,
        *,
        start_sec: float = 0.0,
        paused: bool = False,
        duration_sec: float | None = None,
    ) -> None:
        """Replace current playback with `path` starting at `start_sec`."""
        ...

    async def set_paused(self, paused: bool) -> None:
        """Pause or unpause current playback."""
        ...

    async def stop_playback(self) -> None:
        """Stop playback and return deck to idle."""
        ...

    async def seek(self, position_sec: float) -> None:
        """Seek to an absolute position in seconds."""
        ...

    async def set_volume(self, volume: int) -> None:
        """Set software/hardware volume (0..volume_max)."""
        ...

    async def set_muted(self, muted: bool) -> None:
        """Mute or unmute audio output."""
        ...

    async def get_time_pos(self) -> float:
        """Return current playback position in seconds (0.0 if idle)."""
        ...

    def set_event_handlers(
        self,
        on_eof: EofCallback,
        on_error: ErrorCallback | None = None,
    ) -> None:
        """Register async callbacks invoked on natural track EOF or playback error."""
        ...


class MockAudioBackend:
    """In-memory AudioBackend for deterministic unit tests and dev UI work without mpv."""

    def __init__(self, *, auto_eof: bool = False) -> None:
        self._auto_eof = auto_eof
        self.started: bool = False
        self.current_path: Path | None = None
        self.paused: bool = True
        self.volume: int = 70
        self.muted: bool = False
        self.load_history: list[tuple[Path, float, bool]] = []

        self._base_pos: float = 0.0
        self._anchor_monotonic: float | None = None
        self._duration_sec: float | None = None
        self._on_eof: EofCallback | None = None
        self._on_error: ErrorCallback | None = None
        self._eof_task: asyncio.Task[None] | None = None

    def set_event_handlers(
        self,
        on_eof: EofCallback,
        on_error: ErrorCallback | None = None,
    ) -> None:
        self._on_eof = on_eof
        self._on_error = on_error

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self._cancel_eof_timer()
        self.started = False
        self.current_path = None
        self.paused = True
        self._base_pos = 0.0
        self._anchor_monotonic = None

    async def load_file(
        self,
        path: Path,
        *,
        start_sec: float = 0.0,
        paused: bool = False,
        duration_sec: float | None = None,
    ) -> None:
        self._cancel_eof_timer()
        self.current_path = path
        self._base_pos = max(0.0, float(start_sec))
        self.paused = paused
        self._duration_sec = duration_sec
        self._anchor_monotonic = None if paused else time.monotonic()
        self.load_history.append((path, self._base_pos, paused))
        self._schedule_auto_eof()

    async def set_paused(self, paused: bool) -> None:
        if self.current_path is None:
            self.paused = paused
            return
        if paused and not self.paused:
            self._base_pos = await self.get_time_pos()
            self._anchor_monotonic = None
            self.paused = True
            self._cancel_eof_timer()
        elif not paused and self.paused:
            self.paused = False
            self._anchor_monotonic = time.monotonic()
            self._schedule_auto_eof()

    async def stop_playback(self) -> None:
        self._cancel_eof_timer()
        self.current_path = None
        self.paused = True
        self._base_pos = 0.0
        self._anchor_monotonic = None
        self._duration_sec = None

    async def seek(self, position_sec: float) -> None:
        self._base_pos = max(0.0, float(position_sec))
        if not self.paused and self.current_path is not None:
            self._anchor_monotonic = time.monotonic()
            self._schedule_auto_eof()

    async def set_volume(self, volume: int) -> None:
        self.volume = int(volume)

    async def set_muted(self, muted: bool) -> None:
        self.muted = bool(muted)

    async def get_time_pos(self) -> float:
        if self.current_path is None:
            return 0.0
        if self.paused or self._anchor_monotonic is None:
            return self._base_pos
        pos = self._base_pos + (time.monotonic() - self._anchor_monotonic)
        if self._duration_sec is not None:
            return min(pos, self._duration_sec)
        return pos

    def set_simulated_position(self, position_sec: float) -> None:
        """Test helper to jump simulated playback clock deterministically."""
        self._base_pos = max(0.0, float(position_sec))
        if not self.paused and self.current_path is not None:
            self._anchor_monotonic = time.monotonic()

    async def simulate_eof(self) -> None:
        """Test helper to trigger a natural end-of-file event."""
        self._cancel_eof_timer()
        self.current_path = None
        self.paused = True
        self._base_pos = 0.0
        self._anchor_monotonic = None
        if self._on_eof is not None:
            await self._on_eof()

    def _schedule_auto_eof(self) -> None:
        self._cancel_eof_timer()
        if (
            not self._auto_eof
            or self.paused
            or self.current_path is None
            or self._duration_sec is None
        ):
            return
        remaining = max(0.05, self._duration_sec - self._base_pos)
        self._eof_task = asyncio.create_task(self._auto_eof_after(remaining))

    async def _auto_eof_after(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            await self.simulate_eof()
        except asyncio.CancelledError:
            pass

    def _cancel_eof_timer(self) -> None:
        if self._eof_task is not None and not self._eof_task.done():
            self._eof_task.cancel()
        self._eof_task = None
