"""No-op PowerController implementation for Linux development environments."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class NoopPowerController:
    """Linux dev stub implementing PowerController with lightweight state tracking."""

    def __init__(self) -> None:
        self.awake: bool = False

    async def start(self) -> None:
        logger.debug("NoopPowerController started.")

    async def stop(self) -> None:
        self.awake = False
        logger.debug("NoopPowerController stopped.")

    async def wake(self) -> None:
        if not self.awake:
            self.awake = True
            logger.debug("NoopPowerController: wake")

    async def notify_idle(self) -> None:
        if self.awake:
            self.awake = False
            logger.debug("NoopPowerController: idle")
