"""Hardware power/amplifier standby controller protocol."""

from __future__ import annotations

from typing import Protocol


class PowerController(Protocol):
    """Abstracts optional hardware power management (e.g., Pi amp HAT standby GPIO)."""

    async def start(self) -> None:
        """Initialize hardware resources."""
        ...

    async def stop(self) -> None:
        """Cancel timers, enter safe standby, and release hardware resources."""
        ...

    async def wake(self) -> None:
        """Cancel any idle standby timer and wake the amplifier before playback."""
        ...

    async def notify_idle(self) -> None:
        """Notify that audio playback is paused/stopped so idle standby countdown starts."""
        ...
