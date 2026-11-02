"""Server-Sent Events: push vault / sync events to every open web UI so it refreshes automatically."""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any, AsyncIterator

from ..events import EventBus

FORWARDED = ("note.", "file.converted", "sync.", "wiki.linked")


class EventBroadcaster:
    def __init__(self, bus: EventBus, *, heartbeat: float = 15.0) -> None:
        self.heartbeat = heartbeat
        self._clients: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._lock = threading.Lock()
        bus.subscribe("*", self._on_event)

    @property
    def clients(self) -> int:
        return len(self._clients)

    def _on_event(self, event: str, payload: dict[str, Any]) -> None:
        if not event.startswith(FORWARDED):
            return
        message = (event, payload)
        with self._lock:
            clients = list(self._clients)
        for loop, queue in clients:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, message)
            except RuntimeError:  # loop closed
                with self._lock:
                    self._clients.discard((loop, queue))

    def subscribe(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue]:
        client = (asyncio.get_running_loop(), asyncio.Queue(maxsize=1000))
        with self._lock:
            self._clients.add(client)
        return client

    def unsubscribe(self, client) -> None:
        with self._lock:
            self._clients.discard(client)

    @staticmethod
    def format(event: str, payload: dict[str, Any]) -> str:
        return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"

    async def stream(self, is_disconnected) -> AsyncIterator[str]:
        client = self.subscribe()
        try:
            yield "retry: 3000\n\n"
            while not await is_disconnected():
                try:
                    event, payload = await asyncio.wait_for(client[1].get(), timeout=self.heartbeat)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield self.format(event, payload)
        finally:
            self.unsubscribe(client)
