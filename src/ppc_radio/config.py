"""Application configuration loaded from TOML using stdlib tomllib."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG_PATH = Path("config/dev.toml")
CONFIG_ENV_VAR = "PPC_RADIO_CONFIG"


@dataclass(frozen=True, slots=True)
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8000


@dataclass(frozen=True, slots=True)
class StorageConfig:
    data_dir: Path = Path("./data")
    max_upload_mb: int = 200

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def audio_dir(self) -> Path:
        return self.data_dir / "audio"

    @property
    def staging_dir(self) -> Path:
        return self.data_dir / "staging"

    @property
    def quarantine_dir(self) -> Path:
        return self.data_dir / "quarantine"

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024


@dataclass(frozen=True, slots=True)
class AudioConfig:
    backend: str = "mpv"  # "mpv" or "mock"
    mpv_binary: str = "mpv"
    ipc_socket: Path = Path("./data/run/mpv.sock")
    ao: str = "auto"
    audio_device: str = ""
    volume_max: int = 100
    default_volume: int = 70
    priority_min_volume: int = 60
    extra_args: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HardwareConfig:
    power_controller: str = "noop"  # "noop" or "pi_amp"
    idle_standby_seconds: float = 30.0
    amp_standby_gpio_pin: int | None = None
    # Optional mapping of radio channel slot (1, 2, 3) -> BCM GPIO pin for Pi buttons
    channel_gpio_pins: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True, slots=True)
class PlaybackConfig:
    sync_interval_seconds: float = 5.0
    volume_persist_debounce_seconds: float = 2.0


@dataclass(frozen=True, slots=True)
class AppConfig:
    server: ServerConfig = ServerConfig()
    storage: StorageConfig = StorageConfig()
    audio: AudioConfig = AudioConfig()
    hardware: HardwareConfig = HardwareConfig()
    playback: PlaybackConfig = PlaybackConfig()


def _resolve_path(raw: str, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path
    return (base_dir / path).resolve()


def load_config(path: str | Path | None = None) -> AppConfig:
    """Load AppConfig from an explicit path, PPC_RADIO_CONFIG, or config/dev.toml."""
    selected = path or os.environ.get(CONFIG_ENV_VAR) or DEFAULT_CONFIG_PATH
    config_path = Path(selected)
    if not config_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    with config_path.open("rb") as f:
        raw = tomllib.load(f)

    # Resolve relative paths relative to current working directory so dev ./data works predictably
    base_dir = Path.cwd()

    server_raw = raw.get("server", {})
    storage_raw = raw.get("storage", {})
    audio_raw = raw.get("audio", {})
    hardware_raw = raw.get("hardware", {})
    playback_raw = raw.get("playback", {})

    server = ServerConfig(
        host=str(server_raw.get("host", "0.0.0.0")),
        port=int(server_raw.get("port", 8000)),
    )

    storage = StorageConfig(
        data_dir=_resolve_path(str(storage_raw.get("data_dir", "./data")), base_dir),
        max_upload_mb=int(storage_raw.get("max_upload_mb", 200)),
    )

    audio = AudioConfig(
        backend=str(audio_raw.get("backend", "mpv")),
        mpv_binary=str(audio_raw.get("mpv_binary", "mpv")),
        ipc_socket=_resolve_path(
            str(audio_raw.get("ipc_socket", "./data/run/mpv.sock")), base_dir
        ),
        ao=str(audio_raw.get("ao", "auto")),
        audio_device=str(audio_raw.get("audio_device", "")),
        volume_max=int(audio_raw.get("volume_max", 100)),
        default_volume=int(audio_raw.get("default_volume", 70)),
        priority_min_volume=int(audio_raw.get("priority_min_volume", 60)),
        extra_args=tuple(str(a) for a in audio_raw.get("extra_args", ())),
    )

    pin_raw = hardware_raw.get("amp_standby_gpio_pin")
    ch_pins_raw = hardware_raw.get("channel_gpio_pins", {})
    channel_gpio_pins = tuple(
        sorted((int(slot), int(pin)) for slot, pin in ch_pins_raw.items())
    )
    hardware = HardwareConfig(
        power_controller=str(hardware_raw.get("power_controller", "noop")),
        idle_standby_seconds=float(hardware_raw.get("idle_standby_seconds", 30.0)),
        amp_standby_gpio_pin=int(pin_raw) if pin_raw is not None else None,
        channel_gpio_pins=channel_gpio_pins,
    )

    playback = PlaybackConfig(
        sync_interval_seconds=float(playback_raw.get("sync_interval_seconds", 5.0)),
        volume_persist_debounce_seconds=float(
            playback_raw.get("volume_persist_debounce_seconds", 2.0)
        ),
    )

    return AppConfig(
        server=server,
        storage=storage,
        audio=audio,
        hardware=hardware,
        playback=playback,
    )
