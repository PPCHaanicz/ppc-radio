"""Shared pytest fixtures and synthetic WAV audio generator."""

from __future__ import annotations

import io
import wave
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from ppc_radio.config import (
    AppConfig,
    AudioConfig,
    HardwareConfig,
    PlaybackConfig,
    ServerConfig,
    StorageConfig,
)


def make_wav_bytes(duration_sec: float = 2.0, sample_rate: int = 8000) -> bytes:
    """Generate a valid silent PCM WAV file in memory (readable by mutagen)."""
    buf = io.BytesIO()
    n_frames = max(1, int(duration_sec * sample_rate))
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_frames)
    return buf.getvalue()


async def bytes_to_chunks(data: bytes, chunk_size: int = 4096) -> AsyncIterator[bytes]:
    for i in range(0, len(data), chunk_size):
        yield data[i : i + chunk_size]


@pytest.fixture
def app_config(tmp_path: Path) -> AppConfig:
    data_dir = tmp_path / "data"
    return AppConfig(
        server=ServerConfig(host="127.0.0.1", port=8000),
        storage=StorageConfig(data_dir=data_dir, max_upload_mb=5),
        audio=AudioConfig(
            backend="mock",
            ipc_socket=data_dir / "run" / "mpv.sock",
            default_volume=70,
            priority_min_volume=80,
            volume_max=100,
        ),
        hardware=HardwareConfig(power_controller="noop", idle_standby_seconds=10.0),
        playback=PlaybackConfig(
            sync_interval_seconds=60.0,
            volume_persist_debounce_seconds=0.05,
        ),
    )
