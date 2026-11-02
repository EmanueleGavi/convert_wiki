"""Vault: a folder of markdown notes with a live link index."""

from __future__ import annotations

import hashlib
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from ..events import EventBus
from .parser import Link, ParsedNote, parse_note, render_frontmatter, safe_filename, split_frontmatter

IGNORED_DIRS = {".convertwiki", ".obsidian", ".git", ".trash", "node_modules", "__pycache__"}


@dataclass
class Note:
    id: str                      # vault-relative posix path without ".md"
    path: Path
    title: str
    content: str
    parsed: ParsedNote
    mtime: float
    size: int
    checksum: str
    outlinks: list[str] = field(default_factory=list)       # resolved note ids
    unresolved: list[str] = field(default_factory=list)     # link targets with no note

    @property
    def name(self) -> str:
        return PurePosixPath(self.id).name

    @property
    def folder(self) -> str:
        parent = str(PurePosixPath(self.id).parent)
        return "" if parent == "." else parent

    @property
    def tags(self) -> list[str]:
        return self.parsed.tags

    @property
    def frontmatter(self) -> dict[str, Any]:
        return self.parsed.frontmatter

    @property
    def aliases(self) -> list[str]:
        a = self.frontmatter.get("aliases") or self.frontmatter.get("alias") or []
        if isinstance(a, str):
            a = [a]
        return [str(x) for x in a]

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "folder": self.folder,
            "tags": self.tags,
            "aliases": self.aliases,
            "mtime": self.mtime,
            "size": self.size,
            "links": len(self.outlinks),
        }


class VaultError(Exception):
    pass


class Vault:
    def __init__(self, root: str | Path, events: EventBus | None = None) -> None:
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.events = events or EventBus()
        self._notes: dict[str, Note] = {}
        self._by_name: dict[str, set[str]] = {}
        self._backlinks: dict[str, set[str]] = {}
        self._lock = threading.RLock()
        self.reload()

    # ------------------------------------------------------------------ paths
    def note_id(self, path: Path) -> str:
        rel = path.resolve().relative_to(self.root).as_posix()
        return rel[:-3] if rel.lower().endswith(".md") else rel

    def path_for(self, note_id: str) -> Path:
        note_id = note_id.strip().strip("/")
        if note_id.lower().endswith(".md"):
            note_id = note_id[:-3]
        p = (self.root / f"{note_id}.md").resolve()
        if self.root not in p.parents and p != self.root:
            raise VaultError(f"path escapes vault: {note_id}")
        if any(part in IGNORED_DIRS for part in PurePosixPath(note_id).parts):
            raise VaultError(f"reserved folder: {note_id}")
        return p

    def iter_markdown_files(self) -> Iterator[Path]:
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")]
            for f in filenames:
                if f.lower().endswith(".md"):
                    yield Path(dirpath) / f

    # ------------------------------------------------------------------ index
    def reload(self) -> None:
        with self._lock:
            self._notes.clear()
            for p in self.iter_markdown_files():
                self._load(p)
            self._rebuild_links()

    def _load(self, path: Path) -> Note:
        raw = path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        parsed = parse_note(text)
        nid = self.note_id(path)
        st = path.stat()
        note = Note(
            id=nid,
            path=path,
            title=parsed.title or PurePosixPath(nid).name,
            content=text,
            parsed=parsed,
            mtime=st.st_mtime,
            size=st.st_size,
            checksum=hashlib.sha256(raw).hexdigest(),
        )
        self._notes[nid] = note
        return note

    def _rebuild_links(self) -> None:
        self._by_name = {}
        for n in self._notes.values():
            keys = {n.name.lower(), n.id.lower(), *(a.lower() for a in n.aliases)}
            for k in keys:
                self._by_name.setdefault(k, set()).add(n.id)
        self._backlinks = {nid: set() for nid in self._notes}
        for n in self._notes.values():
            n.outlinks, n.unresolved = [], []
            for link in n.parsed.links:
                target = self.resolve(link.target, source=n.id)
                if target:
                    if target not in n.outlinks:
                        n.outlinks.append(target)
                    if target != n.id:
                        self._backlinks[target].add(n.id)
                elif link.target not in n.unresolved:
                    n.unresolved.append(link.target)

    def resolve(self, target: str, source: str | None = None) -> str | None:
        """Resolve a link target the way Obsidian does (exact path, relative path, basename, alias)."""
        t = target.strip().replace("\\", "/").strip("/")
        if t.lower().endswith(".md"):
            t = t[:-3]
        if t in self._notes:
            return t
        if source:
            folder = str(PurePosixPath(source).parent)
            if folder != ".":
                rel = os.path.normpath(f"{folder}/{t}").replace("\\", "/")
                if rel in self._notes:
                    return rel
        candidates = self._by_name.get(t.lower()) or self._by_name.get(PurePosixPath(t).name.lower())
        if not candidates:
            return None
        if len(candidates) == 1:
            return next(iter(candidates))
        # prefer: same folder as source, then shortest path
        if source:
            folder = str(PurePosixPath(source).parent)
            same = [c for c in candidates if str(PurePosixPath(c).parent) == folder]
            if same:
                return sorted(same)[0]
        return sorted(candidates, key=lambda c: (c.count("/"), c))[0]

    # ------------------------------------------------------------------ queries
    def __len__(self) -> int:
        return len(self._notes)

    def __contains__(self, note_id: str) -> bool:
        return note_id in self._notes

    def notes(self) -> list[Note]:
        with self._lock:
            return sorted(self._notes.values(), key=lambda n: n.id.lower())

    def get(self, note_id: str) -> Note:
        with self._lock:
            nid = note_id[:-3] if note_id.lower().endswith(".md") else note_id
            if nid in self._notes:
                return self._notes[nid]
            resolved = self.resolve(nid)
            if resolved:
                return self._notes[resolved]
        raise VaultError(f"note not found: {note_id}")

    def backlinks(self, note_id: str) -> list[str]:
        note = self.get(note_id)
        return sorted(self._backlinks.get(note.id, set()))

    def unresolved_links(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for n in self._notes.values():
            for t in n.unresolved:
                out.setdefault(t, []).append(n.id)
        return out

    def tags(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for n in self._notes.values():
            for t in n.tags:
                counts[t] = counts.get(t, 0) + 1
        return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))

    def folders(self) -> list[str]:
        out = set()
        for n in self._notes.values():
            parts = PurePosixPath(n.id).parts[:-1]
            for i in range(1, len(parts) + 1):
                out.add("/".join(parts[:i]))
        return sorted(out)

    def tree(self) -> dict[str, Any]:
        root: dict[str, Any] = {"name": "", "type": "folder", "children": {}}
        for n in self.notes():
            node = root
            parts = PurePosixPath(n.id).parts
            for p in parts[:-1]:
                node = node["children"].setdefault(p, {"name": p, "type": "folder", "children": {}})
            node["children"][parts[-1]] = {"name": parts[-1], "type": "note", "id": n.id, "title": n.title}

        def to_list(node: dict[str, Any]) -> dict[str, Any]:
            if node["type"] == "folder":
                kids = sorted(node["children"].values(), key=lambda c: (c["type"] != "folder", c["name"].lower()))
                return {**node, "children": [to_list(k) for k in kids]}
            return node

        return to_list(root)

    # ------------------------------------------------------------------ mutation
    def write(self, note_id: str, content: str, *, create_only: bool = False) -> Note:
        with self._lock:
            path = self.path_for(note_id)
            existed = path.exists()
            if existed and create_only:
                raise VaultError(f"note already exists: {note_id}")
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".md.tmp")
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, path)
            note = self._load(path)
            self._rebuild_links()
        self.events.emit("note.updated" if existed else "note.created", {"id": note.id, "title": note.title})
        return note

    def create(self, title: str, content: str = "", folder: str = "", frontmatter: dict[str, Any] | None = None) -> Note:
        base = safe_filename(title)
        nid = f"{folder.strip('/')}/{base}" if folder.strip("/") else base
        candidate, i = nid, 1
        while candidate in self._notes or self.path_for(candidate).exists():
            i += 1
            candidate = f"{nid} {i}"
        meta = dict(frontmatter or {})
        meta.setdefault("created", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        body = content if content.lstrip().startswith("#") else f"# {title}\n\n{content}".rstrip() + "\n"
        return self.write(candidate, render_frontmatter(meta, body), create_only=True)

    def append(self, note_id: str, text: str) -> Note:
        note = self.get(note_id)
        sep = "" if note.content.endswith("\n") else "\n"
        return self.write(note.id, f"{note.content}{sep}\n{text.rstrip()}\n")

    def update_frontmatter(self, note_id: str, updates: dict[str, Any]) -> Note:
        note = self.get(note_id)
        meta, body = split_frontmatter(note.content)
        meta.update(updates)
        return self.write(note.id, render_frontmatter(meta, body))

    def delete(self, note_id: str, *, trash: bool = True) -> None:
        with self._lock:
            note = self.get(note_id)
            if trash:
                dest = self.root / ".trash" / f"{note.id}.md"
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(note.path, dest)
            else:
                note.path.unlink()
            del self._notes[note.id]
            self._rebuild_links()
        self.events.emit("note.deleted", {"id": note.id})

    def rename(self, note_id: str, new_id: str, *, update_links: bool = True) -> Note:
        """Rename/move a note and rewrite every wikilink that pointed to it."""
        with self._lock:
            note = self.get(note_id)
            new_path = self.path_for(new_id)
            if new_path.exists():
                raise VaultError(f"target exists: {new_id}")
            referrers = self.backlinks(note.id) if update_links else []
            old_id, old_name = note.id, note.name
            new_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(note.path, new_path)
            del self._notes[old_id]
            new_note = self._load(new_path)
            new_name = new_note.name
            for ref in referrers:
                ref_note = self._notes[ref]
                updated = rewrite_links(ref_note.content, {old_id, old_name}, new_note.id if "/" in old_id else new_name)
                if updated != ref_note.content:
                    ref_note.path.write_text(updated, encoding="utf-8")
                    self._load(ref_note.path)
            self._rebuild_links()
        self.events.emit("note.renamed", {"old_id": old_id, "id": new_note.id})
        return new_note

    def save_attachment(self, name: str, data: bytes, folder: str = "attachments") -> Path:
        dest = (self.root / folder / Path(name).name).resolve()
        if self.root not in dest.parents:
            raise VaultError("invalid attachment path")
        dest.parent.mkdir(parents=True, exist_ok=True)
        stem, suffix, i = dest.stem, dest.suffix, 1
        while dest.exists():
            i += 1
            dest = dest.with_name(f"{stem} {i}{suffix}")
        dest.write_bytes(data)
        return dest


def rewrite_links(text: str, old_targets: set[str], new_target: str) -> str:
    lowered = {t.lower() for t in old_targets}

    def repl(m: re.Match[str]) -> str:
        embed, target, heading, alias = m.groups()
        if not target or target.strip().lower() not in lowered:
            return m.group(0)
        out = f"{embed}[[{new_target}"
        if heading:
            out += f"#{heading}"
        if alias:
            out += f"|{alias}"
        return out + "]]"

    from .parser import WIKILINK_RE
    return WIKILINK_RE.sub(repl, text)
