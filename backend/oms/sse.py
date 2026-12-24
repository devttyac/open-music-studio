"""Per-user isolated Server-Sent Events (SSE) broker."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from typing import Any, AsyncIterator


class SSEBroker:
    """In-memory pub/sub broker guaranteeing strict `user_id` isolation for private studio events."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[tuple[str, dict[str, Any]]]]] = defaultdict(set)
        self._event_counter = 0

    def _next_id(self) -> int:
        self._event_counter += 1
        return self._event_counter

    def publish(self, user_id: str, event_type: str, data: dict[str, Any]) -> None:
        """Push an event strictly to subscribers belonging to `user_id`."""
        queues = list(self._subscribers.get(user_id, ()))
        for q in queues:
            try:
                q.put_nowait((event_type, data))
            except asyncio.QueueFull:
                # Drop oldest unread event to prevent slow consumer memory growth.
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    q.put_nowait((event_type, data))
                except asyncio.QueueFull:
                    pass

    def publish_global(self, event_type: str, data: dict[str, Any]) -> None:
        """Broadcast non-sensitive global telemetry (e.g., worker online/offline capsule state)."""
        for user_id in list(self._subscribers.keys()):
            self.publish(user_id, event_type, data)

    async def subscribe(
        self,
        user_id: str,
        heartbeat_interval: float = 15.0,
        max_events: int | None = None,
    ) -> AsyncIterator[str]:
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=128)
        self._subscribers[user_id].add(queue)
        sent = 0
        try:
            yield f"id: {self._next_id()}\nevent: connected\ndata: {json.dumps({'status': 'connected'})}\n\n"
            while True:
                if max_events is not None and sent >= max_events:
                    break
                try:
                    event_type, payload = await asyncio.wait_for(queue.get(), timeout=heartbeat_interval)
                    sent += 1
                    yield (
                        f"id: {self._next_id()}\n"
                        f"event: {event_type}\n"
                        f"data: {json.dumps(payload, default=str)}\n\n"
                    )
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            self._subscribers[user_id].discard(queue)
            if not self._subscribers[user_id]:
                self._subscribers.pop(user_id, None)
