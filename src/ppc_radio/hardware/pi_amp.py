"""Raspberry Pi amplifier HAT GPIO standby controller (placeholder for Pi deployment)."""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


class PiAmpPowerController:
    """Toggles an amplifier HAT SD_MODE/mute GPIO pin on playback wake and idle timeout.

    The actual `lgpio` pin calls are intentionally deferred until Pi hardware integration;
    importing this module on Linux dev works without `lgpio` installed.
    """

    def __init__(self, gpio_pin: int | None, idle_standby_seconds: float = 30.0) -> None:
        self._gpio_pin = gpio_pin
        self._idle_standby_seconds = idle_standby_seconds
        self._standby_task: asyncio.Task[None] | None = None
        self._awake = False

    async def start(self) -> None:
        logger.info(
            "PiAmpPowerController initialized (stub mode, gpio_pin=%s, idle=%.1fs).",
            self._gpio_pin,
            self._idle_standby_seconds,
        )

    async def stop(self) -> None:
        self._cancel_timer()
        self._awake = False

    async def wake(self) -> None:
        self._cancel_timer()
        if not self._awake:
            self._awake = True
            # TODO(pi): Drive SD_MODE / mute GPIO pin HIGH via lgpio.
            logger.debug("PiAmpPowerController: amp awake (pin=%s)", self._gpio_pin)

    async def notify_idle(self) -> None:
        if not self._awake:
            return
        self._cancel_timer()
        self._standby_task = asyncio.create_task(self._standby_after_delay())

    async def _standby_after_delay(self) -> None:
        try:
            await asyncio.sleep(self._idle_standby_seconds)
            self._awake = False
            # TODO(pi): Drive SD_MODE / mute GPIO pin LOW via lgpio.
            logger.debug("PiAmpPowerController: amp entered standby (pin=%s)", self._gpio_pin)
        except asyncio.CancelledError:
            pass

    def _cancel_timer(self) -> None:
        if self._standby_task is not None and not self._standby_task.done():
            self._standby_task.cancel()
        self._standby_task = None
