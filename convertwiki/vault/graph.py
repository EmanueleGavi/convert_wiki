"""Link graph and wiki builder.

* ``build_graph``   – nodes/edges (notes, tags, unresolved links) for the graph view
* ``graph_stats``   – hubs, orphans, connected components, density
* ``WikiBuilder``   – turns a pile of markdown documents into a wiki by creating nodes
  (links) between them: unlinked-mention linking, similarity-based "related" sections
  and Map-Of-Content index notes per tag / folder.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

from ..text import tokenize
from .parser import FENCE_RE, render_frontmatter, split_frontmatter, strip_code
from .vault import Vault


def build_graph(vault: Vault, *, include_tags: bool = False, include_unresolved: bool = False,
                focus: str | None = None, depth: int = 1) -> dict[str, Any]:
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    for n in vault.notes():
        nodes[n.id] = {"id": n.id, "label": n.title, "type": "note", "folder": n.folder, "tags": n.tags,
                       "degree": 0}
    for n in vault.notes():
        for t in n.outlinks:
            if t != n.id:
                edges.append({"source": n.id, "target": t, "type": "link"})
        if include_unresolved:
            for u in n.unresolved:
                uid = f"unresolved:{u}"
                nodes.setdefault(uid, {"id": uid, "label": u, "type": "unresolved", "degree": 0})
                edges.append({"source": n.id, "target": uid, "type": "unresolved"})
        if include_tags:
            for tag in n.tags:
                tid = f"tag:{tag}"
                nodes.setdefault(tid, {"id": tid, "label": f"#{tag}", "type": "tag", "degree": 0})
                edges.append({"source": n.id, "target": tid, "type": "tag"})

    if focus:
        focus_id = vault.get(focus).id
        adj: dict[str, set[str]] = defaultdict(set)
        for e in edges:
            adj[e["source"]].add(e["target"])
            adj[e["target"]].add(e["source"])
        keep, frontier = {focus_id}, {focus_id}
        for _ in range(max(depth, 1)):
            frontier = {nb for f in frontier for nb in adj[f]} - keep
            keep |= frontier
        nodes = {k: v for k, v in nodes.items() if k in keep}
        edges = [e for e in edges if e["source"] in keep and e["target"] in keep]

    for e in edges:
        nodes[e["source"]]["degree"] += 1
        nodes[e["target"]]["degree"] += 1
    return {"nodes": list(nodes.values()), "edges": edges}


def graph_stats(vault: Vault) -> dict[str, Any]:
    notes = vault.notes()
    adj: dict[str, set[str]] = {n.id: set() for n in notes}
    edge_count = 0
    for n in notes:
        for t in n.outlinks:
            if t != n.id:
                adj[n.id].add(t)
                adj[t].add(n.id)
                edge_count += 1
    # connected components (undirected)
    seen: set[str] = set()
    components: list[list[str]] = []
    for nid in adj:
        if nid in seen:
            continue
        stack, comp = [nid], []
        seen.add(nid)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nb in adj[cur]:
                if nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        components.append(sorted(comp))
    components.sort(key=len, reverse=True)
    n_count = len(notes)
    in_deg = Counter(t for n in notes for t in n.outlinks if t != n.id)
    return {
        "notes": n_count,
        "links": edge_count,
        "unresolved_links": sum(len(n.unresolved) for n in notes),
        "density": round(edge_count / (n_count * (n_count - 1)), 4) if n_count > 1 else 0.0,
        "orphans": sorted(nid for nid, nb in adj.items() if not nb),
        "hubs": [{"id": k, "backlinks": v} for k, v in in_deg.most_common(10)],
        "components": len(components),
        "largest_component": len(components[0]) if components else 0,
        "tags": len(vault.tags()),
    }


# --------------------------------------------------------------------------- wiki builder
@dataclass
class LinkSuggestion:
    source: str
    target: str
    reason: str          # mention | similarity
    score: float
    snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


LINK_OR_CODE_RE = re.compile(r"(```.*?```|~~~.*?~~~|`[^`\n]*`|!?\[\[[^\]]*\]\]|!?\[[^\]]*\]\([^)]*\)|https?://\S+)",
                             re.DOTALL)


PH_RE = re.compile("\uE000(.)\uE001", re.DOTALL)


def _ph(i: int) -> str:
    """Placeholder made of private-use code points (never matched by name patterns)."""
    return f"\uE000{chr(0xE100 + i)}\uE001"


class WikiBuilder:
    def __init__(self, vault: Vault) -> None:
        self.vault = vault

    # ---- similarity ---------------------------------------------------------
    def _tfidf(self) -> dict[str, dict[str, float]]:
        docs = {n.id: Counter(tokenize(f"{n.title} {n.title} {' '.join(n.tags)} {strip_code(n.parsed.body)}"))
                for n in self.vault.notes()}
        df: Counter[str] = Counter()
        for tf in docs.values():
            df.update(tf.keys())
        N = max(len(docs), 1)
        vectors: dict[str, dict[str, float]] = {}
        for nid, tf in docs.items():
            vec = {t: (1 + math.log(c)) * math.log(1 + N / df[t]) for t, c in tf.items()}
            norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
            vectors[nid] = {t: v / norm for t, v in vec.items()}
        return vectors

    def related(self, note_id: str, limit: int = 5, min_score: float = 0.12) -> list[LinkSuggestion]:
        vectors = self._tfidf()
        src = self.vault.get(note_id)
        a = vectors.get(src.id, {})
        out = []
        for nid, b in vectors.items():
            if nid == src.id:
                continue
            small, big = (a, b) if len(a) < len(b) else (b, a)
            score = sum(v * big.get(t, 0.0) for t, v in small.items())
            if score >= min_score:
                out.append(LinkSuggestion(src.id, nid, "similarity", round(score, 4)))
        out.sort(key=lambda s: s.score, reverse=True)
        return out[:limit]

    # ---- unlinked mentions --------------------------------------------------
    def _name_patterns(self) -> list[tuple[re.Pattern[str], str, str]]:
        pats = []
        for n in self.vault.notes():
            for name in {n.name, n.title, *n.aliases}:
                if len(name) < 3:
                    continue
                pats.append((re.compile(rf"(?<![\w\[]){re.escape(name)}(?![\w\]])", re.IGNORECASE), n.id, name))
        pats.sort(key=lambda p: len(p[2]), reverse=True)  # longest names first
        return pats

    def unlinked_mentions(self, note_id: str | None = None) -> list[LinkSuggestion]:
        pats = self._name_patterns()
        notes = [self.vault.get(note_id)] if note_id else self.vault.notes()
        out = []
        for n in notes:
            body = LINK_OR_CODE_RE.sub(lambda m: " " * len(m.group(0)), n.parsed.body)
            body = re.sub(r"^#{1,6} .*$", lambda m: " " * len(m.group(0)), body, flags=re.MULTILINE)
            already = set(n.outlinks)
            seen: set[str] = set()
            for pat, target, _name in pats:
                if target == n.id or target in already or target in seen:
                    continue
                m = pat.search(body)
                if m:
                    seen.add(target)
                    s, e = max(0, m.start() - 40), min(len(body), m.end() + 40)
                    out.append(LinkSuggestion(n.id, target, "mention", 1.0, " ".join(body[s:e].split())))
        return out

    def link_mentions(self, note_id: str | None = None, *, first_only: bool = True, dry_run: bool = False) -> list[LinkSuggestion]:
        """Replace plain-text mentions of other notes with ``[[wikilinks]]``."""
        pats = self._name_patterns()
        applied: list[LinkSuggestion] = []
        notes = [self.vault.get(note_id)] if note_id else self.vault.notes()
        for n in notes:
            meta, body = split_frontmatter(n.content)
            already = set(n.outlinks)
            protected: list[str] = []

            def protect(m: re.Match[str]) -> str:
                protected.append(m.group(0))
                return _ph(len(protected) - 1)

            work = LINK_OR_CODE_RE.sub(protect, body)
            work = re.sub(r"^#{1,6} .*$", protect, work, flags=re.MULTILINE)
            changed = False
            for pat, target, name in pats:
                if target == n.id or target in already:
                    continue
                count = 1 if first_only else 0
                target_name = self.vault.get(target).name

                def repl(m: re.Match[str], target_name: str = target_name) -> str:
                    text = m.group(0)
                    link = f"[[{target_name}]]" if text == target_name else f"[[{target_name}|{text}]]"
                    protected.append(link)
                    return _ph(len(protected) - 1)

                new_work, k = pat.subn(repl, work, count=count)
                if k:
                    work, changed = new_work, True
                    already.add(target)
                    applied.append(LinkSuggestion(n.id, target, "mention", 1.0, name))
            if changed and not dry_run:
                while PH_RE.search(work):
                    work = PH_RE.sub(lambda m: protected[ord(m.group(1)) - 0xE100], work)
                self.vault.write(n.id, render_frontmatter(meta, work) if meta else work)
        if applied and not dry_run:
            self.vault.events.emit("wiki.linked", {"links": [a.to_dict() for a in applied]})
        return applied

    # ---- related sections & MOCs ------------------------------------------
    def add_related_sections(self, limit: int = 5, min_score: float = 0.15, heading: str = "Related") -> int:
        """Append/refresh a ``## Related`` section with similarity links in every note."""
        updated = 0
        marker_start, marker_end = "<!-- related:start -->", "<!-- related:end -->"
        for n in list(self.vault.notes()):
            sugg = [s for s in self.related(n.id, limit, min_score) if s.target not in n.outlinks]
            block_re = re.compile(rf"\n*## {re.escape(heading)}\n{re.escape(marker_start)}.*?{re.escape(marker_end)}\n?", re.DOTALL)
            base = block_re.sub("\n", n.content).rstrip() + "\n"
            if sugg:
                lines = "\n".join(f"- [[{self.vault.get(s.target).name}]] <!-- score {s.score} -->" for s in sugg)
                base += f"\n## {heading}\n{marker_start}\n{lines}\n{marker_end}\n"
            if base != n.content:
                self.vault.write(n.id, base)
                updated += 1
        return updated

    def build_moc(self, *, by: str = "tag", folder: str = "_index") -> list[str]:
        """Create Map-Of-Content notes grouping notes by tag or folder."""
        groups: dict[str, list[str]] = defaultdict(list)
        for n in self.vault.notes():
            if n.id.startswith(f"{folder}/"):
                continue
            keys = n.tags if by == "tag" else [n.folder or "(root)"]
            for k in keys:
                groups[k].append(n.id)
        created = []
        for key, members in sorted(groups.items()):
            title = f"{'Tag' if by == 'tag' else 'Folder'} - {key}".replace("/", "-")
            lines = [f"# {title}", "", f"{len(members)} note(s).", ""]
            for m in sorted(members, key=str.lower):
                note = self.vault.get(m)
                lines.append(f"- [[{note.id}|{note.title}]]")
            content = render_frontmatter({"type": "moc", "group_by": by, "key": key}, "\n".join(lines) + "\n")
            nid = f"{folder}/{title}"
            self.vault.write(nid, content)
            created.append(nid)
        home_lines = ["# Wiki Index", ""] + [f"- [[{c}|{c.split('/', 1)[1]}]]" for c in created]
        self.vault.write(f"{folder}/Index", render_frontmatter({"type": "moc"}, "\n".join(home_lines) + "\n"))
        return created + [f"{folder}/Index"]

    def build(self, *, link_mentions: bool = True, related: bool = True, moc: str | None = "tag") -> dict[str, Any]:
        """One-shot: turn the vault into an interlinked wiki."""
        result: dict[str, Any] = {}
        if link_mentions:
            result["mentions_linked"] = len(self.link_mentions())
        if related:
            result["notes_with_related"] = self.add_related_sections()
        if moc:
            result["moc_notes"] = self.build_moc(by=moc)
        result["stats"] = graph_stats(self.vault)
        return result


__all__ = ["build_graph", "graph_stats", "WikiBuilder", "LinkSuggestion", "FENCE_RE"]
