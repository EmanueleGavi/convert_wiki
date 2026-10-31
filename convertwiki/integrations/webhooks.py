"""Outgoing webhooks (event notifications) and incoming webhook verification.

Outgoing deliveries are JSON ``POST`` requests::

    {"id": "...", "event": "note.updated", "timestamp": 1700000000, "data": {...}}

with headers ``X-ConvertWiki-Event``, ``X-ConvertWiki-Delivery``, ``X-ConvertWiki-Timestamp`` and, when a secret
is configured, ``X-ConvertWiki-Signature: sha256=<hex HMAC of "<timestamp>.<body>">``.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import logging
import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ..events import EventBus

log = logging.getLogger(__name__)
SIGNATURE_HEADER = "X-ConvertWiki-Signature"
TIMESTAMP_HEADER = "X-ConvertWiki-Timestamp"


def sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"sha256={mac}"


def verify(secret: str, timestamp: str | None, body: bytes, signature: str | None, *, tolerance: int = 300) -> bool:
    """Verify an incoming signed request (same scheme as outgoing deliveries)."""
    if not signature or not timestamp:
        return False
    try:
        if abs(time.time() - int(timestamp)) > tolerance:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(sign(secret, timestamp, body), signature.strip())


@dataclass
class Webhook:
    url: str
    events: list[str] = field(default_factory=lambda: ["*"])
    secret: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    description: str = ""

    def wants(self, event: str) -> bool:
        return self.enabled and any(fnmatch.fnmatch(event, p) for p in self.events)

    def public(self) -> dict[str, Any]:
        d = asdict(self)
        d["secret"] = "***" if self.secret else None
        return d


class WebhookManager:
    def __init__(self, events: EventBus, store: Path | None = None, *, initial: list[dict[str, Any]] | None = None,
                 client: httpx.Client | None = None, max_retries: int = 3, synchronous: bool = False) -> None:
        self.events = events
        self.store = store
        self.client = client or httpx.Client(timeout=15)
        self.max_retries = max_retries
        self.synchronous = synchronous
        self.hooks: dict[str, Webhook] = {}
        self.deliveries: deque[dict[str, Any]] = deque(maxlen=500)
        self._queue: queue.Queue[tuple[Webhook, str, bytes, str] | None] = queue.Queue()
        self._lock = threading.Lock()
        for h in initial or []:
            self.add(Webhook(**h), persist=False)
        if store and store.exists():
            for h in json.loads(store.read_text() or "[]"):
                wh = Webhook(**h)
                self.hooks[wh.id] = wh
        events.subscribe("*", self._on_event)
        self._worker: threading.Thread | None = None
        if not synchronous:
            self._worker = threading.Thread(target=self._run, daemon=True, name="webhook-worker")
            self._worker.start()

    # ---- registry -----------------------------------------------------------
    def _persist(self) -> None:
        if self.store:
            self.store.write_text(json.dumps([asdict(h) for h in self.hooks.values()], indent=2))

    def add(self, hook: Webhook, *, persist: bool = True) -> Webhook:
        with self._lock:
            self.hooks[hook.id] = hook
            if persist:
                self._persist()
        return hook

    def remove(self, hook_id: str) -> bool:
        with self._lock:
            ok = self.hooks.pop(hook_id, None) is not None
            self._persist()
            return ok

    def list(self) -> list[dict[str, Any]]:
        return [h.public() for h in self.hooks.values()]

    # ---- delivery -----------------------------------------------------------
    def _on_event(self, event: str, payload: dict[str, Any]) -> None:
        targets = [h for h in list(self.hooks.values()) if h.wants(event)]
        if not targets:
            return
        delivery_id = uuid.uuid4().hex
        body = json.dumps({"id": delivery_id, "event": event, "timestamp": int(time.time()), "data": payload},
                          ensure_ascii=False, default=str).encode()
        for h in targets:
            if self.synchronous:
                self._deliver(h, event, body, delivery_id)
            else:
                self._queue.put((h, event, body, delivery_id))

    def send_test(self, hook_id: str) -> dict[str, Any]:
        h = self.hooks[hook_id]
        body = json.dumps({"id": "test", "event": "ping", "timestamp": int(time.time()), "data": {"hello": "world"}}).encode()
        return self._deliver(h, "ping", body, "test")

    def _deliver(self, h: Webhook, event: str, body: bytes, delivery_id: str) -> dict[str, Any]:
        ts = str(int(time.time()))
        headers = {"Content-Type": "application/json", "User-Agent": "ConvertWiki-Webhooks/1.0",
                   "X-ConvertWiki-Event": event, "X-ConvertWiki-Delivery": delivery_id, TIMESTAMP_HEADER: ts,
                   **h.headers}
        if h.secret:
            headers[SIGNATURE_HEADER] = sign(h.secret, ts, body)
        record: dict[str, Any] = {"hook": h.id, "event": event, "delivery": delivery_id, "url": h.url, "ts": time.time()}
        delay = 1.0
        for attempt in range(1, self.max_retries + 2):
            try:
                r = self.client.post(h.url, content=body, headers=headers)
                record.update(status=r.status_code, attempts=attempt)
                if r.status_code < 500 and r.status_code != 429:
                    break
            except httpx.HTTPError as e:
                record.update(status=None, error=str(e), attempts=attempt)
            if attempt <= self.max_retries:
                time.sleep(delay if not self.synchronous else 0)
                delay *= 2
        record["ok"] = bool(record.get("status") and 200 <= record["status"] < 300)
        self.deliveries.appendleft(record)
        return record

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                break
            try:
                self._deliver(*item)
            except Exception:
                log.exception("webhook delivery crashed")

    def flush(self, timeout: float = 10.0) -> None:
        """Wait for queued deliveries (useful in tests / CLI)."""
        end = time.time() + timeout
        while not self._queue.empty() and time.time() < end:
            time.sleep(0.05)

    def close(self) -> None:
        if self._worker:
            self._queue.put(None)
