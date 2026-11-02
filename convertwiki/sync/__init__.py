"""Synchronisation with Google Drive, OneDrive / SharePoint, Zoho WorkDrive and local folders."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from .base import (LocalFolderProvider, OAuth2Token, Provider, RemoteFile, SyncEngine, SyncError, SyncReport,
                   SyncState, SyncTarget, backup_vault)
from .providers import GoogleDriveProvider, GraphDriveProvider, ZohoWorkDriveProvider, build_provider

log = logging.getLogger(__name__)

TARGET_KEYS = {"local_folder", "mode", "include", "exclude", "max_size_mb", "delete_policy", "convert", "keep_originals",
               "vault_copy", "vault_copy_folder", "backup_before_copy"}
# settings that can be changed at runtime (UI / API / CLI) without touching config.yaml
OVERRIDABLE = {"vault_copy", "vault_copy_folder", "auto_sync", "interval", "push_delay", "mode", "delete_policy"}
SECRET_HINTS = ("secret", "token", "password")


class SyncManager:
    """Builds sync targets from settings (``sync:`` section + runtime overrides) and runs them."""

    def __init__(self, vault, settings) -> None:
        self.vault = vault
        self.settings = settings
        self.state = SyncState(settings.data_dir / "sync.sqlite")
        self.backup_dir = settings.data_dir / "backups"
        self.engine = SyncEngine(vault, self.state, self.backup_dir)
        self.overrides_file = settings.data_dir / "sync_overrides.json"
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self.running: dict[str, float] = {}
        self._tl = threading.local()   # target currently running in this thread

    def current_target(self) -> str | None:
        return getattr(self._tl, "target", None)

    # ---- configuration ------------------------------------------------------
    def _overrides(self) -> dict[str, dict[str, Any]]:
        try:
            return json.loads(self.overrides_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def config(self, name: str) -> dict[str, Any]:
        base = dict((self.settings.sync or {}).get(name) or {})
        if not base:
            raise SyncError(f"unknown sync target: {name}")
        base.update(self._overrides().get(name, {}))
        return base

    def update_target(self, name: str, **changes: Any) -> dict[str, Any]:
        """Persist runtime options (vault copy, auto sync, interval ...) for a target."""
        self.config(name)  # validates the name
        unknown = set(changes) - OVERRIDABLE
        if unknown:
            raise SyncError(f"options not changeable at runtime: {', '.join(sorted(unknown))}")
        data = self._overrides()
        data.setdefault(name, {}).update({k: v for k, v in changes.items() if v is not None})
        self.overrides_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return self.public_config(name)

    def public_config(self, name: str) -> dict[str, Any]:
        return {k: v for k, v in self.config(name).items() if not any(s in k for s in SECRET_HINTS)}

    def targets(self) -> dict[str, dict[str, Any]]:
        return {name: self.public_config(name) for name in (self.settings.sync or {})}

    def build_target(self, name: str) -> SyncTarget:
        cfg = self.config(name)
        cfg.setdefault("name", name)
        provider = build_provider(cfg, cache_dir=self.settings.data_dir)
        kw = {k: v for k, v in cfg.items() if k in TARGET_KEYS}
        kw.setdefault("local_folder", name)
        return SyncTarget(name=name, provider=provider, **kw)

    # ---- running ------------------------------------------------------------
    def _lock(self, name: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(name, threading.Lock())

    def run(self, name: str, *, dry_run: bool = False) -> SyncReport:
        lock = self._lock(name)
        with lock:  # never run the same target twice concurrently (manual run + auto sync)
            self.running[name] = time.time()
            self._tl.target = name
            self.vault.events.emit("sync.started", {"target": name})
            try:
                return self.engine.run(self.build_target(name), dry_run=dry_run)
            finally:
                self._tl.target = None
                self.running.pop(name, None)

    def run_all(self, *, dry_run: bool = False) -> list[SyncReport]:
        return [self.run(n, dry_run=dry_run) for n in (self.settings.sync or {})]

    def history(self, name: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        return self.state.runs(name, limit)

    # ---- vault copy & backups ----------------------------------------------
    def enable_vault_copy(self, name: str, *, folder: str | None = None, auto_sync: bool = True,
                          interval: int | None = None) -> dict[str, Any]:
        """Create a copy of the vault in the target's cloud folder and keep it in sync automatically."""
        changes: dict[str, Any] = {"vault_copy": True, "auto_sync": auto_sync}
        if folder:
            changes["vault_copy_folder"] = folder.strip("/")
        if interval:
            changes["interval"] = max(30, int(interval))
        return self.update_target(name, **changes)

    def disable_vault_copy(self, name: str) -> dict[str, Any]:
        return self.update_target(name, vault_copy=False)

    def backup(self, label: str = "manual") -> Path:
        return backup_vault(self.vault.root, self.backup_dir, label)

    def backups(self) -> list[dict[str, Any]]:
        if not self.backup_dir.exists():
            return []
        return [{"name": p.name, "size": p.stat().st_size, "created": p.stat().st_mtime}
                for p in sorted(self.backup_dir.glob("vault-*.zip"), reverse=True)]


class AutoSyncService:
    """Background scheduler.

    * every target with ``auto_sync: true`` runs every ``interval`` seconds (default 300) – this pulls new or
      changed cloud documents, converts them and makes them appear in the web app;
    * for targets with a vault copy, any local change (web UI edit, import, conversion) schedules a quick sync
      after ``push_delay`` seconds (default 10) so the cloud copy follows the vault almost in real time.
    """

    TICK = 1.0

    def __init__(self, manager: SyncManager, *, default_interval: int = 300, default_push_delay: int = 10) -> None:
        self.manager = manager
        self.default_interval = default_interval
        self.default_push_delay = default_push_delay
        self.next_run: dict[str, float] = {}
        self.dirty_since: dict[str, float] = {}
        self.last_result: dict[str, dict[str, Any]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        manager.vault.events.subscribe("*", self._on_event)

    # ---- helpers -------------------------------------------------------------
    def _cfg(self, name: str) -> dict[str, Any]:
        try:
            return self.manager.config(name)
        except SyncError:
            return {}

    def _interval(self, cfg: dict[str, Any]) -> int:
        return max(30, int(cfg.get("interval") or self.default_interval))

    def _on_event(self, event: str, payload: dict[str, Any]) -> None:
        if not event.startswith(("note.", "file.converted", "wiki.linked")):
            return
        source = self.manager.current_target()  # changes written by a sync must not re-trigger that same target
        now = time.time()
        for name in self.manager.settings.sync or {}:
            if name == source:
                continue
            cfg = self._cfg(name)
            if cfg.get("auto_sync") and cfg.get("vault_copy"):
                self.dirty_since.setdefault(name, now)

    # ---- lifecycle -------------------------------------------------------------
    def start(self) -> "AutoSyncService":
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="auto-sync")
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        # first automatic run shortly after start-up
        for name in self.manager.settings.sync or {}:
            self.next_run.setdefault(name, time.time() + 3)
        while not self._stop.wait(self.TICK):
            self.tick()

    def tick(self, now: float | None = None) -> list[str]:
        """Run every target that is due. Returns the names that ran (used by tests)."""
        now = now or time.time()
        ran = []
        for name in list(self.manager.settings.sync or {}):
            cfg = self._cfg(name)
            if not cfg.get("auto_sync"):
                self.next_run.pop(name, None)
                continue
            due = now >= self.next_run.setdefault(name, now)
            delay = int(cfg["push_delay"]) if cfg.get("push_delay") is not None else self.default_push_delay
            dirty = name in self.dirty_since and now - self.dirty_since[name] >= delay
            if due or dirty:
                self.run_now(name)
                ran.append(name)
                self.next_run[name] = time.time() + self._interval(cfg)
        return ran

    def run_now(self, name: str) -> SyncReport | None:
        self.dirty_since.pop(name, None)
        started = time.time()
        try:
            report = self.manager.run(name)
            self.last_result[name] = {"started": started, "finished": time.time(), "changes": report.changes,
                                      "errors": report.errors[:5], "ok": not report.errors}
            return report
        except Exception as e:  # keep the scheduler alive
            log.exception("auto sync %s failed", name)
            self.last_result[name] = {"started": started, "finished": time.time(), "changes": 0,
                                      "errors": [str(e)], "ok": False}
            self.manager.vault.events.emit("sync.failed", {"target": name, "error": str(e)})
            return None

    def status(self) -> dict[str, dict[str, Any]]:
        out = {}
        for name in self.manager.settings.sync or {}:
            cfg = self._cfg(name)
            out[name] = {
                "provider": cfg.get("provider"),
                "auto_sync": bool(cfg.get("auto_sync")),
                "interval": self._interval(cfg),
                "vault_copy": bool(cfg.get("vault_copy")),
                "vault_copy_folder": cfg.get("vault_copy_folder", "ConvertWiki Vault"),
                "running": name in self.manager.running,
                "next_run": self.next_run.get(name) if cfg.get("auto_sync") else None,
                "pending_local_changes": name in self.dirty_since,
                "last": self.last_result.get(name),
                "scheduler_alive": bool(self._thread and self._thread.is_alive()),
            }
        return out


__all__ = ["SyncManager", "AutoSyncService", "SyncEngine", "SyncTarget", "SyncReport", "SyncState", "SyncError",
           "Provider", "RemoteFile", "OAuth2Token", "LocalFolderProvider", "GoogleDriveProvider", "GraphDriveProvider",
           "ZohoWorkDriveProvider", "build_provider", "backup_vault"]
