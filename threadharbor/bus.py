"""In-process pub/sub bus.

The AgentManager publishes lifecycle and transcript events; the TUI (and the
headless log printer) subscribe. Best-effort: slow subscribers drop oldest
events rather than blocking the bot.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any


class Bus:
    def __init__(self, max_queue: int = 2000) -> None:
        self._max_queue = max_queue
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def publish(self, topic: str, **data: Any) -> None:
        event = {"topic": topic, "time": time.time(), **data}
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                    queue.put_nowait(event)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass
