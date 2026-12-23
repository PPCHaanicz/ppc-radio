"""Hardware power/amplifier standby and physical input controller protocols."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

ChannelSelectCallback = Callable[[int], Awaitable[None]]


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


class ChannelButtonController(Protocol):
    """Abstracts physical GPIO push-buttons for switching radio channels on the Pi."""

    def set_channel_callback(self, callback: ChannelSelectCallback) -> None:
        """Register async callback invoked with channel_slot (1..3) on button press."""
        ...

    async def start(self) -> None:
        """Begin listening for GPIO button presses."""
        ...

    async def stop(self) -> None:
        """Stop listening and release GPIO lines."""
        ...
