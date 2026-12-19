"""In-process async pub/sub event bus for SSE clients and internal listeners."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class DomainEvent:
    event_type: str  # e.g., "state", "library", "playlists"
    payload: dict[str, Any]


class EventBus:
    """Fan-out pub/sub bus with bounded per-subscriber queues and active client counting.

    When a subscriber falls behind, the oldest queued event for that subscriber is
    dropped so slow or stalled LAN clients never block playback or grow memory.
    """

    def __init__(self, max_queue_size: int = 32) -> None:
        self._max_queue_size = max_queue_size
        self._subscribers: set[asyncio.Queue[DomainEvent | None]] = set()
        self._closed = False

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._closed or not self._subscribers:
            return
        event = DomainEvent(event_type=event_type, payload=payload)
        for queue in tuple(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[DomainEvent | None]]:
        queue: asyncio.Queue[DomainEvent | None] = asyncio.Queue(
            maxsize=self._max_queue_size
        )
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    def close(self) -> None:
        self._closed = True
        for queue in tuple(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self._subscribers.clear()
