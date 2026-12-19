"""Application entrypoint, dependency injection wiring, and CLI runner."""

from __future__ import annotations

import argparse
import logging
from dataclasses import replace

import uvicorn
from starlette.applications import Starlette

from ppc_radio.audio.base import AudioBackend, MockAudioBackend
from ppc_radio.audio.mpv_ipc import MpvAudioBackend
from ppc_radio.config import AppConfig, load_config
from ppc_radio.domain.controller import PlaybackController
from ppc_radio.domain.events import EventBus
from ppc_radio.hardware.base import PowerController
from ppc_radio.hardware.noop import NoopPowerController
from ppc_radio.hardware.pi_amp import PiAmpPowerController
from ppc_radio.storage.db import Database
from ppc_radio.storage.files import MediaStore
from ppc_radio.web.app import AppContext, create_app


def build_audio_backend(config: AppConfig, *, mock_auto_eof: bool = True) -> AudioBackend:
    if config.audio.backend == "mock":
        return MockAudioBackend(auto_eof=mock_auto_eof)
    if config.audio.backend == "mpv":
        return MpvAudioBackend(config.audio)
    raise ValueError(f"Unsupported audio backend: {config.audio.backend!r}")


def build_power_controller(config: AppConfig) -> PowerController:
    if config.hardware.power_controller == "noop":
        return NoopPowerController()
    if config.hardware.power_controller == "pi_amp":
        return PiAmpPowerController(
            gpio_pin=config.hardware.amp_standby_gpio_pin,
            idle_standby_seconds=config.hardware.idle_standby_seconds,
        )
    raise ValueError(f"Unsupported power controller: {config.hardware.power_controller!r}")


def build_app(
    config: AppConfig,
    *,
    audio: AudioBackend | None = None,
    power: PowerController | None = None,
    mock_auto_eof: bool = True,
) -> Starlette:
    """Wire all layers together into a runnable Starlette ASGI app."""
    db = Database(config.storage.db_path)
    media_store = MediaStore(config.storage, db)
    event_bus = EventBus()
    audio_backend = audio if audio is not None else build_audio_backend(
        config, mock_auto_eof=mock_auto_eof
    )
    power_controller = power if power is not None else build_power_controller(config)

    controller = PlaybackController(
        audio=audio_backend,
        media_store=media_store,
        power=power_controller,
        event_bus=event_bus,
        audio_config=config.audio,
        playback_config=config.playback,
    )
    ctx = AppContext(
        config=config,
        media_store=media_store,
        event_bus=event_bus,
        audio=audio_backend,
        power=power_controller,
        controller=controller,
    )
    return create_app(ctx)


def cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the PPC Radio LAN audio server.")
    parser.add_argument(
        "--config",
        default=None,
        help="Path to TOML config file (defaults to PPC_RADIO_CONFIG or config/dev.toml).",
    )
    parser.add_argument(
        "--mock-audio",
        action="store_true",
        help="Use in-memory mock audio backend instead of mpv (handy for UI/dev testing).",
    )
    parser.add_argument("--host", default=None, help="Override bind host.")
    parser.add_argument("--port", type=int, default=None, help="Override bind port.")
    parser.add_argument("--log-level", default="info", help="Logging level (debug, info, warning).")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    config = load_config(args.config)
    if args.mock_audio:
        config = replace(config, audio=replace(config.audio, backend="mock"))
    if args.host is not None:
        config = replace(config, server=replace(config.server, host=args.host))
    if args.port is not None:
        config = replace(config, server=replace(config.server, port=args.port))

    app = build_app(config)
    uvicorn.run(
        app,
        host=config.server.host,
        port=config.server.port,
        log_level=args.log_level.lower(),
    )


if __name__ == "__main__":
    cli()
