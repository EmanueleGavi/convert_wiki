"""Tiny synchronous publish/subscribe event bus.

Events emitted by the application:
``note.created``, ``note.updated``, ``note.deleted``, ``note.renamed``,
``file.converted``, ``sync.completed``, ``search.performed``, ``wiki.linked``.
"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from typing import Any, Callable

log = logging.getLogger(__name__)
Handler = Callable[[str, dict[str, Any]], None]


class EventBus:
    def __init__(self) -> None:
        self._handlers: dict[str, list[Handler]] = defaultdict(list)
        self._lock = threading.Lock()

    def subscribe(self, event: str, handler: Handler) -> None:
        """Subscribe to an event name, or ``*`` for every event."""
        with self._lock:
            self._handlers[event].append(handler)

    def unsubscribe(self, event: str, handler: Handler) -> None:
        with self._lock:
            if handler in self._handlers.get(event, []):
                self._handlers[event].remove(handler)

    def emit(self, event: str, payload: dict[str, Any] | None = None) -> None:
        payload = payload or {}
        with self._lock:
            handlers = list(self._handlers.get(event, [])) + list(self._handlers.get("*", []))
        for h in handlers:
            try:
                h(event, payload)
            except Exception:  # a broken subscriber must never break the caller
                log.exception("event handler failed for %s", event)
