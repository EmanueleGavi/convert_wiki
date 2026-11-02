"""Cloud sync framework: provider interface, OAuth2 helper and the sync engine."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

import httpx

log = logging.getLogger(__name__)


@dataclass
class RemoteFile:
    id: str
    path: str                 # path relative to the synced remote folder, posix style
    name: str
    size: int = 0
    modified: float = 0.0     # epoch seconds
    hash: str | None = None   # provider checksum (md5 / sha1 / quickXor / etag)
    mime: str | None = None
    export_as: str | None = None   # extension to export native cloud docs to (docx, xlsx, ...)
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def version(self) -> str:
        return self.hash or f"{self.size}:{int(self.modified)}"


class SyncError(Exception):
    pass


# --------------------------------------------------------------------------- OAuth2
class OAuth2Token:
    """Refresh-token / client-credentials OAuth2 helper with on-disk caching."""

    def __init__(self, token_url: str, client_id: str, client_secret: str | None = None, *,
                 refresh_token: str | None = None, scope: str | None = None, access_token: str | None = None,
                 cache_file: Path | None = None, grant_type: str | None = None,
                 client: httpx.Client | None = None, extra: dict[str, str] | None = None) -> None:
        self.token_url = token_url
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.scope = scope
        self.grant_type = grant_type or ("refresh_token" if refresh_token else "client_credentials")
        self.cache_file = cache_file
        self.client = client or httpx.Client(timeout=30)
        self.extra = extra or {}
        self._access = access_token
        self._expires = time.time() + 3000 if access_token else 0.0
        self._lock = threading.Lock()
        if cache_file and cache_file.exists() and not access_token:
            try:
                data = json.loads(cache_file.read_text())
                self._access, self._expires = data["access_token"], data["expires_at"]
                self.refresh_token = data.get("refresh_token") or self.refresh_token
            except Exception:
                pass

    def get(self) -> str:
        with self._lock:
            if self._access and time.time() < self._expires - 60:
                return self._access
            if self.grant_type == "static":
                if not self._access:
                    raise SyncError("no access token configured")
                return self._access
            data = {"client_id": self.client_id, "grant_type": self.grant_type, **self.extra}
            if self.client_secret:
                data["client_secret"] = self.client_secret
            if self.grant_type == "refresh_token":
                if not self.refresh_token:
                    raise SyncError("refresh_token missing: run the OAuth authorization flow first")
                data["refresh_token"] = self.refresh_token
            if self.scope:
                data["scope"] = self.scope
            r = self.client.post(self.token_url, data=data)
            if r.status_code >= 400:
                raise SyncError(f"token refresh failed ({r.status_code}): {r.text[:300]}")
            body = r.json()
            self._access = body["access_token"]
            self._expires = time.time() + int(body.get("expires_in", 3600))
            if body.get("refresh_token"):
                self.refresh_token = body["refresh_token"]
            if self.cache_file:
                self.cache_file.parent.mkdir(parents=True, exist_ok=True)
                self.cache_file.write_text(json.dumps({"access_token": self._access, "expires_at": self._expires,
                                                       "refresh_token": self.refresh_token}))
            return self._access

    def invalidate(self) -> None:
        self._expires = 0.0


# --------------------------------------------------------------------------- provider base
class Provider(ABC):
    name = "provider"

    def __init__(self, *, client: httpx.Client | None = None, token: OAuth2Token | None = None,
                 auth_scheme: str = "Bearer") -> None:
        self.client = client or httpx.Client(timeout=60, follow_redirects=True)
        self.token = token
        self.auth_scheme = auth_scheme

    def request(self, method: str, url: str, *, retries: int = 4, **kw: Any) -> httpx.Response:
        """HTTP with auth, token refresh on 401 and exponential back-off on 429/5xx."""
        delay = 1.0
        for attempt in range(retries + 1):
            headers = dict(kw.pop("headers", {}) or {})
            if self.token is not None:
                headers["Authorization"] = f"{self.auth_scheme} {self.token.get()}"
            r = self.client.request(method, url, headers=headers, **kw)
            kw["headers"] = {k: v for k, v in headers.items() if k != "Authorization"}
            if r.status_code == 401 and self.token is not None and attempt == 0:
                self.token.invalidate()
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                wait = float(r.headers.get("Retry-After", delay)) if r.headers.get("Retry-After", "").isdigit() else delay
                time.sleep(min(wait, 30))
                delay *= 2
                continue
            if r.status_code >= 400:
                raise SyncError(f"{self.name}: {method} {url} -> {r.status_code}: {r.text[:300]}")
            return r
        raise SyncError(f"{self.name}: {method} {url} failed after retries")

    @abstractmethod
    def list_files(self) -> Iterator[RemoteFile]:
        """Yield every file (not folders) under the configured remote folder, recursively."""

    @abstractmethod
    def download(self, f: RemoteFile) -> bytes:
        ...

    @abstractmethod
    def upload(self, path: str, data: bytes, existing: RemoteFile | None = None) -> RemoteFile:
        ...

    @abstractmethod
    def delete(self, f: RemoteFile) -> None:
        ...


class LocalFolderProvider(Provider):
    """A plain folder (e.g. a desktop-synced Drive/OneDrive folder, a NAS mount). Useful for tests too."""

    name = "local"

    def __init__(self, root: str | Path, **kw: Any) -> None:
        super().__init__(**kw)
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _rf(self, p: Path) -> RemoteFile:
        st = p.stat()
        rel = p.relative_to(self.root).as_posix()
        return RemoteFile(id=rel, path=rel, name=p.name, size=st.st_size, modified=st.st_mtime,
                          hash=hashlib.md5(p.read_bytes()).hexdigest())

    def list_files(self) -> Iterator[RemoteFile]:
        for p in sorted(self.root.rglob("*")):
            if p.is_file() and not any(part.startswith(".") for part in p.relative_to(self.root).parts):
                yield self._rf(p)

    def download(self, f: RemoteFile) -> bytes:
        return (self.root / f.id).read_bytes()

    def upload(self, path: str, data: bytes, existing: RemoteFile | None = None) -> RemoteFile:
        dest = (self.root / path).resolve()
        if self.root not in dest.parents:
            raise SyncError("path escapes sync root")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return self._rf(dest)

    def delete(self, f: RemoteFile) -> None:
        (self.root / f.id).unlink(missing_ok=True)


# --------------------------------------------------------------------------- state
class SyncState:
    def __init__(self, db_path: Path) -> None:
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS entries (
            target TEXT NOT NULL, remote_id TEXT NOT NULL, remote_path TEXT NOT NULL, remote_version TEXT,
            note_id TEXT, local_checksum TEXT, kind TEXT, synced_at REAL,
            PRIMARY KEY (target, remote_id));
        CREATE INDEX IF NOT EXISTS idx_entries_note ON entries(target, note_id);
        CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY AUTOINCREMENT, target TEXT, started REAL,
            finished REAL, report TEXT);
        """)

    def entries(self, target: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM entries WHERE target = ?", (target,)).fetchall()
        return {r["remote_id"]: dict(r) for r in rows}

    def upsert(self, target: str, remote_id: str, remote_path: str, remote_version: str | None, note_id: str | None,
               local_checksum: str | None, kind: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?,?,?,?)",
                (target, remote_id, remote_path, remote_version, note_id, local_checksum, kind, time.time()))
            self.conn.commit()

    def remove(self, target: str, remote_id: str) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM entries WHERE target = ? AND remote_id = ?", (target, remote_id))
            self.conn.commit()

    def log_run(self, target: str, started: float, report: dict[str, Any]) -> None:
        with self._lock:
            self.conn.execute("INSERT INTO runs(target, started, finished, report) VALUES (?,?,?,?)",
                              (target, started, time.time(), json.dumps(report)))
            self.conn.commit()

    def runs(self, target: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            if target:
                rows = self.conn.execute("SELECT * FROM runs WHERE target = ? ORDER BY id DESC LIMIT ?", (target, limit))
            else:
                rows = self.conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
            return [{**dict(r), "report": json.loads(r["report"])} for r in rows.fetchall()]


# --------------------------------------------------------------------------- engine
@dataclass
class SyncTarget:
    name: str
    provider: Provider
    local_folder: str = ""                 # vault sub-folder
    mode: str = "bidirectional"            # pull | push | bidirectional
    include: list[str] = field(default_factory=lambda: ["*"])
    exclude: list[str] = field(default_factory=lambda: ["~$*", "*.tmp", "Thumbs.db", ".DS_Store"])
    max_size_mb: float = 100
    delete_policy: str = "trash"           # trash | keep | delete
    convert: bool = True                   # convert non-markdown files to notes
    keep_originals: bool = False           # also store original binaries under attachments/
    vault_copy: bool = False               # keep a full two-way copy of the vault in the cloud
    vault_copy_folder: str = "ConvertWiki Vault"   # remote folder (inside the synced root) holding the copy
    backup_before_copy: bool = True        # zip the vault locally before the first copy


@dataclass
class SyncReport:
    target: str
    downloaded: list[str] = field(default_factory=list)
    converted: list[str] = field(default_factory=list)
    uploaded: list[str] = field(default_factory=list)
    deleted_local: list[str] = field(default_factory=list)
    deleted_remote: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    copy_uploaded: list[str] = field(default_factory=list)      # vault copy: vault -> cloud
    copy_downloaded: list[str] = field(default_factory=list)    # vault copy: cloud -> vault
    copy_deleted: list[str] = field(default_factory=list)
    backup: str | None = None

    @property
    def changes(self) -> int:
        return sum(len(v) for k, v in self.__dict__.items() if isinstance(v, list) and k not in ("skipped", "errors"))

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items()}


class SyncEngine:
    def __init__(self, vault, state: SyncState, backup_dir: Path | None = None) -> None:
        self.vault = vault
        self.state = state
        self.backup_dir = backup_dir

    def _matches(self, t: SyncTarget, path: str) -> bool:
        name = PurePosixPath(path).name
        if any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(path, p) for p in t.exclude):
            return False
        return any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(path, p) for p in t.include)

    def _note_id_for(self, t: SyncTarget, remote_path: str) -> str:
        """``docs/Report.docx`` -> ``<local_folder>/docs/Report (docx)``; markdown keeps its name."""
        p = PurePosixPath(remote_path)
        stem = str(p.with_suffix("")) if p.suffix else str(p)
        if p.suffix and p.suffix.lower() not in (".md", ".markdown"):
            stem = f"{stem} ({p.suffix[1:].lower()})"
        folder = t.local_folder.strip("/")
        return f"{folder}/{stem}" if folder else stem

    def run(self, t: SyncTarget, *, dry_run: bool = False) -> SyncReport:
        started = time.time()
        report = SyncReport(t.name)
        entries = self.state.entries(t.name)
        copy_prefix = t.vault_copy_folder.strip("/") + "/"
        copy_remote: dict[str, RemoteFile] = {}
        try:
            remote = {}
            for f in t.provider.list_files():
                if f.path.startswith(copy_prefix):
                    copy_remote[f.path[len(copy_prefix):]] = f   # never treat the copy as source documents
                elif self._matches(t, f.path):
                    remote[f.id] = f
        except Exception as e:  # network / auth problems abort the run
            report.errors.append(f"list failed: {e}")
            return report
        remote_by_path = {f.path: f for f in remote.values()}

        if t.mode in ("pull", "bidirectional"):
            self._pull(t, remote, entries, report, dry_run)
            self._remote_deletions(t, remote, entries, report, dry_run)
        if t.vault_copy:
            # the vault copy replaces the plain push: every note (converted ones included) goes to the cloud
            self._vault_copy(t, copy_remote, report, dry_run)
        elif t.mode in ("push", "bidirectional"):
            entries = self.state.entries(t.name)
            self._push(t, remote_by_path, entries, report, dry_run)
        if not dry_run:
            self.state.log_run(t.name, started, report.to_dict())
            self.vault.events.emit("sync.completed", report.to_dict())
        return report

    # ---- pull -------------------------------------------------------------
    def _pull(self, t: SyncTarget, remote: dict[str, RemoteFile], entries: dict[str, dict[str, Any]],
              report: SyncReport, dry_run: bool) -> None:
        from ..converters import ConversionError, Source, convert

        for rid, f in remote.items():
            entry = entries.get(rid)
            if entry and entry["remote_version"] == f.version:
                continue  # unchanged remotely
            if f.size > t.max_size_mb * 1024 * 1024:
                report.skipped.append(f"{f.path} (too large)")
                continue
            is_md = f.path.lower().endswith((".md", ".markdown"))
            note_id = entry["note_id"] if entry and entry.get("note_id") else self._note_id_for(t, f.path)
            local = self.vault._notes.get(note_id)
            local_changed = bool(entry and local and local.checksum != entry["local_checksum"])
            if dry_run:
                report.downloaded.append(f.path)
                continue
            try:
                data = t.provider.download(f)
            except Exception as e:
                report.errors.append(f"download {f.path}: {e}")
                continue
            if local_changed:
                # both sides changed -> keep local, store remote as conflict copy
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                note_id_conf = f"{note_id} (conflict {t.name} {stamp})"
                report.conflicts.append(note_id_conf)
                target_id = note_id_conf
            else:
                target_id = note_id
            try:
                if is_md:
                    text = data.decode("utf-8", errors="replace")
                    note = self.vault.write(target_id, text)
                    kind = "markdown"
                    report.downloaded.append(f.path)
                elif t.convert:
                    res = convert(Source(data, f.name if not f.export_as else f"{PurePosixPath(f.name).stem}.{f.export_as}"))
                    for att, blob in res.attachments.items():
                        saved = self.vault.save_attachment(att, blob)
                        if saved.name != att:
                            res.markdown = res.markdown.replace(f"[[{att}", f"[[{saved.name}")
                    original_link = None
                    if t.keep_originals:
                        saved = self.vault.save_attachment(f.name, data, "attachments/originals")
                        original_link = saved.relative_to(self.vault.root).as_posix()
                    meta = {"sync_target": t.name, "sync_provider": t.provider.name, "remote_id": f.id,
                            "remote_path": f.path, "remote_modified": datetime.fromtimestamp(f.modified, timezone.utc).isoformat() if f.modified else None,
                            "original": original_link}
                    note = self.vault.write(target_id, res.with_frontmatter(meta))
                    kind = "converted"
                    report.converted.append(f.path)
                else:
                    report.skipped.append(f"{f.path} (conversion disabled)")
                    continue
            except ConversionError as e:
                report.skipped.append(f"{f.path} ({e})")
                self.state.upsert(t.name, rid, f.path, f.version, None, None, "unsupported")
                continue
            except Exception as e:
                report.errors.append(f"{f.path}: {e}")
                continue
            if local_changed:
                # remember the remote version but keep the old checksum so the local edit is pushed back
                self.state.upsert(t.name, rid, f.path, f.version, note_id, entry["local_checksum"], entry["kind"])
            else:
                self.state.upsert(t.name, rid, f.path, f.version, note.id, note.checksum, kind)

    def _remote_deletions(self, t: SyncTarget, remote: dict[str, RemoteFile], entries: dict[str, dict[str, Any]],
                          report: SyncReport, dry_run: bool) -> None:
        for rid, entry in entries.items():
            if rid in remote:
                continue
            nid = entry.get("note_id")
            note = self.vault._notes.get(nid) if nid else None
            if note is None:
                if not dry_run:
                    self.state.remove(t.name, rid)
                continue
            if note.checksum != entry["local_checksum"]:
                # edited locally: keep it and re-upload on push (bidirectional) by forgetting the remote link
                if not dry_run:
                    self.state.remove(t.name, rid)
                continue
            if t.delete_policy == "keep":
                continue
            report.deleted_local.append(nid)
            if not dry_run:
                self.vault.delete(nid, trash=t.delete_policy == "trash")
                self.state.remove(t.name, rid)

    # ---- push -------------------------------------------------------------
    def _push(self, t: SyncTarget, remote_by_path: dict[str, RemoteFile], entries: dict[str, dict[str, Any]],
              report: SyncReport, dry_run: bool) -> None:
        prefix = t.local_folder.strip("/")
        by_note = {e["note_id"]: e for e in entries.values() if e.get("note_id")}
        for note in self.vault.notes():
            if prefix and not note.id.startswith(prefix + "/"):
                continue
            if "(conflict " in note.id:
                continue
            entry = by_note.get(note.id)
            if entry and entry["kind"] == "converted":
                continue  # converted documents are one-way (the original stays the source of truth)
            if entry and entry["local_checksum"] == note.checksum:
                continue
            rel = note.id[len(prefix) + 1:] if prefix else note.id
            remote_path = (entry["remote_path"] if entry else f"{rel}.md")
            if not self._matches(t, remote_path):
                continue
            existing = remote_by_path.get(remote_path)
            if dry_run:
                report.uploaded.append(remote_path)
                continue
            try:
                rf = t.provider.upload(remote_path, note.path.read_bytes(), existing)
            except Exception as e:
                report.errors.append(f"upload {remote_path}: {e}")
                continue
            if entry and entry["remote_id"] != rf.id:
                self.state.remove(t.name, entry["remote_id"])
            self.state.upsert(t.name, rf.id, rf.path, rf.version, note.id, note.checksum, "markdown")
            report.uploaded.append(remote_path)
        # local deletions -> remote
        if t.delete_policy == "keep":
            return
        for rid, e in entries.items():
            if e["kind"] == "markdown" and e.get("note_id") and e["note_id"] not in self.vault._notes:
                rf = remote_by_path.get(e["remote_path"])
                if rf is None:
                    continue
                report.deleted_remote.append(e["remote_path"])
                if not dry_run:
                    try:
                        t.provider.delete(rf)
                        self.state.remove(t.name, rid)
                    except Exception as ex:
                        report.errors.append(f"delete {e['remote_path']}: {ex}")

    # ---- vault copy -------------------------------------------------------
    def _local_items(self) -> dict[str, tuple[str, str, Path]]:
        """rel path -> (kind, checksum, absolute path) for every note and attachment of the vault."""
        from ..vault.vault import IGNORED_DIRS

        items: dict[str, tuple[str, str, Path]] = {}
        for n in self.vault.notes():
            items[f"{n.id}.md"] = ("note", n.checksum, n.path)
        for dirpath, dirnames, filenames in os.walk(self.vault.root):
            dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")]
            for fn in filenames:
                if fn.lower().endswith(".md") or fn.startswith(".") or fn.endswith(".md.tmp"):
                    continue
                p = Path(dirpath) / fn
                rel = p.relative_to(self.vault.root).as_posix()
                items[rel] = ("file", _file_checksum(p), p)
        return items

    def _apply_download(self, rel: str, data: bytes) -> tuple[str, Path]:
        """Write a file coming from the cloud copy into the vault; returns (checksum, path)."""
        if rel.lower().endswith(".md"):
            note = self.vault.write(rel[:-3], data.decode("utf-8", errors="replace"))
            return note.checksum, note.path
        dest = (self.vault.root / rel).resolve()
        if self.vault.root not in dest.parents:
            raise SyncError(f"unsafe path in vault copy: {rel}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return _file_checksum(dest), dest

    def _vault_copy(self, t: SyncTarget, remote: dict[str, RemoteFile], report: SyncReport, dry_run: bool) -> None:
        """Two-way sync between the whole vault and ``<root>/<vault_copy_folder>`` in the cloud.

        Local edits win on conflict (the cloud version is kept as a ``(conflict ...)`` note), deletions propagate
        in both directions according to ``delete_policy``.
        """
        key = f"{t.name}#copy"
        entries = {e["remote_path"]: e for e in self.state.entries(key).values()}
        if not entries and not dry_run and t.backup_before_copy and self.backup_dir is not None and len(self.vault):
            report.backup = str(backup_vault(self.vault.root, self.backup_dir, label=f"before-copy-{t.name}"))
        local = self._local_items()
        folder = t.vault_copy_folder.strip("/")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

        def upload(rel: str, existing: RemoteFile | None) -> None:
            kind, checksum, path = local[rel]
            if dry_run:
                report.copy_uploaded.append(rel)
                return
            rf = t.provider.upload(f"{folder}/{rel}", path.read_bytes(), existing)
            old = entries.get(rel)
            if old and old["remote_id"] != rf.id:
                self.state.remove(key, old["remote_id"])
            self.state.upsert(key, rf.id, rel, rf.version, rel[:-3] if kind == "note" else None, checksum, kind)
            report.copy_uploaded.append(rel)

        def download(rel: str, rf: RemoteFile) -> None:
            if dry_run:
                report.copy_downloaded.append(rel)
                return
            checksum, _ = self._apply_download(rel, t.provider.download(rf))
            self.state.upsert(key, rf.id, rel, rf.version, rel[:-3] if rel.lower().endswith(".md") else None, checksum,
                              "note" if rel.lower().endswith(".md") else "file")
            report.copy_downloaded.append(rel)

        def conflict_copy(rel: str, rf: RemoteFile) -> None:
            if dry_run or not rel.lower().endswith(".md"):
                return
            nid = f"{rel[:-3]} (conflict {t.name} {stamp})"
            self.vault.write(nid, t.provider.download(rf).decode("utf-8", errors="replace"))
            report.conflicts.append(nid)

        for rel in sorted(set(local) | set(remote) | set(entries)):
            L, R, E = local.get(rel), remote.get(rel), entries.get(rel)
            try:
                if L and not R:
                    if E and E["local_checksum"] == L[1] and t.delete_policy != "keep":
                        report.copy_deleted.append(f"vault:{rel}")       # deleted in the cloud copy
                        if not dry_run:
                            if L[0] == "note":
                                self.vault.delete(rel[:-3], trash=t.delete_policy == "trash")
                            else:
                                L[2].unlink(missing_ok=True)
                            self.state.remove(key, E["remote_id"])
                    else:
                        upload(rel, None)
                elif R and not L:
                    if E and E["remote_version"] == R.version and t.delete_policy != "keep":
                        report.copy_deleted.append(f"cloud:{rel}")       # deleted in the vault
                        if not dry_run:
                            t.provider.delete(R)
                            self.state.remove(key, E["remote_id"])
                    else:
                        download(rel, R)
                elif L and R:
                    local_changed = not E or E["local_checksum"] != L[1]
                    remote_changed = not E or E["remote_version"] != R.version
                    if not E:
                        same = not dry_run and t.provider.download(R) == L[2].read_bytes()
                        if same:
                            self.state.upsert(key, R.id, rel, R.version, rel[:-3] if L[0] == "note" else None, L[1], L[0])
                        else:
                            conflict_copy(rel, R)
                            upload(rel, R)
                    elif local_changed and remote_changed:
                        conflict_copy(rel, R)
                        upload(rel, R)
                    elif local_changed:
                        upload(rel, R)
                    elif remote_changed:
                        download(rel, R)
                elif E and not dry_run:
                    self.state.remove(key, E["remote_id"])               # gone on both sides
            except Exception as e:
                report.errors.append(f"vault copy {rel}: {e}")


def _file_checksum(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def backup_vault(vault_root: Path, backup_dir: Path, label: str = "manual") -> Path:
    """Zip every note and attachment of the vault (settings, indexes and trash excluded)."""
    import zipfile

    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_label = "".join(c if c.isalnum() or c in "-_" else "-" for c in label)
    target = backup_dir / f"vault-{stamp}-{safe_label}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(vault_root.rglob("*")):
            rel = p.relative_to(vault_root)
            if p.is_file() and not any(part.startswith(".") for part in rel.parts):
                z.write(p, rel.as_posix())
    return target
