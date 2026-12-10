"""Bounded asyncio event bus for the Hunter data plane.

All subscriber queues are bounded; under overload the OLDEST event is dropped
(freshness first for market data) and the drop is counted. Unbounded memory
growth is impossible — essential on the 1-vCPU production host.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

_SENTINEL = object()


class Subscription:
    """Async iterator over one topic's events for one consumer."""

    __slots__ = ("_bus", "_queue", "_closed", "topic", "maxsize", "dropped")

    def __init__(self, bus: EventBus, topic: str, maxsize: int) -> None:
        self._bus = bus
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=maxsize)
        self._closed = False
        self.topic = topic
        self.maxsize = maxsize
        self.dropped = 0

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[Any]:
        while True:
            item = await self._queue.get()
            if item is _SENTINEL:
                return
            yield item

    def qsize(self) -> int:
        return self._queue.qsize()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._bus._unsubscribe(self)


class EventBus:
    """Fan-out pub/sub with per-subscriber bounded queues."""

    def __init__(self, *, default_maxsize: int = 256) -> None:
        if default_maxsize < 1:
            raise ValueError("default_maxsize must be >= 1")
        self.default_maxsize = default_maxsize
        self._subs: dict[str, list[Subscription]] = {}
        self._published = 0
        self._dropped = 0

    def subscribe(self, topic: str, *, maxsize: int | None = None) -> Subscription:
        sub = Subscription(self, topic, maxsize or self.default_maxsize)
        self._subs.setdefault(topic, []).append(sub)
        return sub

    def _unsubscribe(self, sub: Subscription) -> None:
        subs = self._subs.get(sub.topic)
        if not subs:
            return
        try:
            subs.remove(sub)
        except ValueError:
            return
        if not subs:
            self._subs.pop(sub.topic, None)
        # Wake the consumer so its iterator terminates.
        try:
            sub._queue.put_nowait(_SENTINEL)
        except asyncio.QueueFull:
            try:
                sub._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            sub._queue.put_nowait(_SENTINEL)

    def publish(self, topic: str, event: Any) -> None:
        self._published += 1
        for sub in self._subs.get(topic, ()):
            try:
                sub._queue.put_nowait(event)
                continue
            except asyncio.QueueFull:
                pass
            # Drop-oldest policy: keep the freshest market data.
            try:
                sub._queue.get_nowait()
                sub.dropped += 1
                self._dropped += 1
            except asyncio.QueueEmpty:
                pass
            try:
                sub._queue.put_nowait(event)
            except asyncio.QueueFull:
                sub.dropped += 1
                self._dropped += 1

    def stats(self) -> dict[str, Any]:
        return {
            "published": self._published,
            "dropped": self._dropped,
            "topics": {
                topic: [{"qsize": s.qsize(), "dropped": s.dropped, "maxsize": s.maxsize} for s in subs]
                for topic, subs in self._subs.items()
            },
        }

    async def close(self) -> None:
        for subs in list(self._subs.values()):
            for sub in list(subs):
                sub.close()
