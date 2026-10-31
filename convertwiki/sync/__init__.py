"""Synchronisation with Google Drive, OneDrive / SharePoint, Zoho WorkDrive and local folders."""

from __future__ import annotations

from typing import Any

from .base import (LocalFolderProvider, OAuth2Token, Provider, RemoteFile, SyncEngine, SyncError, SyncReport,
                   SyncState, SyncTarget)
from .providers import GoogleDriveProvider, GraphDriveProvider, ZohoWorkDriveProvider, build_provider

TARGET_KEYS = {"local_folder", "mode", "include", "exclude", "max_size_mb", "delete_policy", "convert", "keep_originals"}


class SyncManager:
    """Builds sync targets from settings (``sync:`` section) and runs them."""

    def __init__(self, vault, settings) -> None:
        self.vault = vault
        self.settings = settings
        self.state = SyncState(settings.data_dir / "sync.sqlite")
        self.engine = SyncEngine(vault, self.state)

    def targets(self) -> dict[str, dict[str, Any]]:
        return {name: {k: v for k, v in cfg.items() if not any(s in k for s in ("secret", "token", "password"))}
                for name, cfg in (self.settings.sync or {}).items()}

    def build_target(self, name: str) -> SyncTarget:
        cfg = dict((self.settings.sync or {}).get(name) or {})
        if not cfg:
            raise SyncError(f"unknown sync target: {name}")
        cfg.setdefault("name", name)
        provider = build_provider(cfg, cache_dir=self.settings.data_dir)
        kw = {k: v for k, v in cfg.items() if k in TARGET_KEYS}
        kw.setdefault("local_folder", name)
        return SyncTarget(name=name, provider=provider, **kw)

    def run(self, name: str, *, dry_run: bool = False) -> SyncReport:
        return self.engine.run(self.build_target(name), dry_run=dry_run)

    def run_all(self, *, dry_run: bool = False) -> list[SyncReport]:
        return [self.run(n, dry_run=dry_run) for n in (self.settings.sync or {})]

    def history(self, name: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        return self.state.runs(name, limit)


__all__ = ["SyncManager", "SyncEngine", "SyncTarget", "SyncReport", "SyncState", "SyncError", "Provider",
           "RemoteFile", "OAuth2Token", "LocalFolderProvider", "GoogleDriveProvider", "GraphDriveProvider",
           "ZohoWorkDriveProvider", "build_provider"]
