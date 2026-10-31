"""BM25F full-text search over the vault.

Query syntax::

    term other            all terms (AND), ranked by BM25F
    "exact phrase"        phrase match
    -term                 exclude
    a OR b                any of the alternatives
    tag:project           filter by tag          folder:projects/2024   filter by folder
    title:roadmap         term must be in the title
    prefix*               prefix match
"""

from __future__ import annotations

import math
import re
import shlex
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from ..text import fold, stem, tokenize
from ..vault.parser import strip_code
from ..vault.vault import Note, Vault

FIELD_WEIGHTS = {"title": 4.0, "headings": 2.0, "tags": 3.0, "aliases": 3.0, "body": 1.0}
K1, B = 1.2, 0.75


@dataclass
class SearchHit:
    id: str
    title: str
    score: float
    snippet: str
    matched_terms: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "score": round(self.score, 4), "snippet": self.snippet,
                "matched_terms": self.matched_terms, "tags": self.tags}


@dataclass
class ParsedQuery:
    must: list[list[str]] = field(default_factory=list)      # groups of alternatives (OR inside, AND across)
    phrases: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    prefixes: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    folders: list[str] = field(default_factory=list)
    title_terms: list[str] = field(default_factory=list)

    @property
    def terms(self) -> list[str]:
        return [t for g in self.must for t in g] + self.prefixes + self.title_terms


def parse_query(q: str) -> ParsedQuery:
    pq = ParsedQuery()
    try:
        parts = shlex.split(q, posix=True)
    except ValueError:
        parts = q.split()
    phrases_raw = re.findall(r'"([^"]+)"', q)
    i = 0
    while i < len(parts):
        p = parts[i]
        if p in phrases_raw and " " in p:
            pq.phrases.append(p)
            pq.must.extend([[t] for t in tokenize(p)])
        elif p.upper() == "OR" and pq.must and i + 1 < len(parts):
            i += 1
            pq.must[-1].extend(tokenize(parts[i]))
        elif p.startswith("-") and len(p) > 1:
            pq.exclude.extend(tokenize(p[1:]))
        elif p.lower().startswith("tag:"):
            pq.tags.append(p[4:].lstrip("#").lower())
        elif p.lower().startswith(("folder:", "path:")):
            pq.folders.append(p.split(":", 1)[1].strip("/").lower())
        elif p.lower().startswith("title:"):
            pq.title_terms.extend(tokenize(p[6:]))
        elif p.endswith("*") and len(p) > 2:
            pq.prefixes.append(fold(p[:-1]))
        else:
            toks = tokenize(p)
            if toks:
                pq.must.extend([[t] for t in toks])
        i += 1
    return pq


class SearchIndex:
    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        self._lock = threading.RLock()
        self.postings: dict[str, dict[str, dict[str, int]]] = defaultdict(dict)  # term -> doc -> field -> tf
        self.field_len: dict[str, dict[str, int]] = {}
        self.avg_len: dict[str, float] = {}
        self.docs: dict[str, Note] = {}
        self.plain: dict[str, str] = {}
        self.doc_terms: dict[str, set[str]] = {}
        self.rebuild()
        for ev in ("note.created", "note.updated", "note.deleted", "note.renamed"):
            vault.events.subscribe(ev, self._on_change)

    # ------------------------------------------------------------------ indexing
    def _on_change(self, event: str, payload: dict[str, Any]) -> None:
        if event == "note.renamed":
            self.remove(payload["old_id"])
        if event == "note.deleted":
            self.remove(payload["id"])
        else:
            try:
                self.add(self.vault.get(payload["id"]))
            except Exception:
                pass

    def rebuild(self) -> None:
        with self._lock:
            self.postings.clear()
            self.field_len.clear()
            self.docs.clear()
            self.plain.clear()
            self.doc_terms.clear()
            for n in self.vault.notes():
                self._add(n)
            self._update_avg()

    def _fields(self, n: Note) -> dict[str, str]:
        return {
            "title": f"{n.title} {n.name}",
            "headings": " ".join(h.text for h in n.parsed.headings),
            "tags": " ".join(t.replace("/", " ") for t in n.tags),
            "aliases": " ".join(n.aliases),
            "body": strip_code(n.parsed.body) + " " + _code_text(n.parsed.body),
        }

    def _add(self, n: Note) -> None:
        self.docs[n.id] = n
        body = re.sub(rf"^\s*#\s+{re.escape(n.title)}\s*$", "", n.parsed.body, count=1, flags=re.MULTILINE)
        self.plain[n.id] = _plain_text(body)
        lens = {}
        terms: set[str] = set()
        for fname, text in self._fields(n).items():
            toks = tokenize(text)
            lens[fname] = len(toks)
            for term, c in Counter(toks).items():
                self.postings[term].setdefault(n.id, {})[fname] = c
                terms.add(term)
        self.doc_terms[n.id] = terms
        self.field_len[n.id] = lens

    def _update_avg(self) -> None:
        n = max(len(self.field_len), 1)
        self.avg_len = {f: (sum(l.get(f, 0) for l in self.field_len.values()) / n) or 1.0 for f in FIELD_WEIGHTS}

    def add(self, n: Note) -> None:
        with self._lock:
            self._remove(n.id)
            self._add(n)
            self._update_avg()

    def _remove(self, note_id: str) -> None:
        if note_id not in self.docs:
            return
        for term in self.doc_terms.pop(note_id, set()):
            posting = self.postings.get(term)
            if posting is not None:
                posting.pop(note_id, None)
                if not posting:
                    del self.postings[term]
        self.docs.pop(note_id, None)
        self.field_len.pop(note_id, None)
        self.plain.pop(note_id, None)

    def remove(self, note_id: str) -> None:
        with self._lock:
            self._remove(note_id)
            self._update_avg()

    # ------------------------------------------------------------------ scoring
    def _idf(self, term: str) -> float:
        df = len(self.postings.get(term, {}))
        N = len(self.docs)
        return math.log(1 + (N - df + 0.5) / (df + 0.5))

    def _score_term(self, term: str, doc: str) -> float:
        fields = self.postings.get(term, {}).get(doc)
        if not fields:
            return 0.0
        tf = 0.0
        for f, c in fields.items():
            norm = 1 - B + B * self.field_len[doc].get(f, 0) / self.avg_len.get(f, 1.0)
            tf += FIELD_WEIGHTS[f] * c / norm
        return self._idf(term) * tf * (K1 + 1) / (tf + K1)

    def _expand_prefix(self, prefix: str) -> list[str]:
        return [t for t in self.postings if t.startswith(prefix)][:50]

    def suggest(self, prefix: str, limit: int = 8) -> list[str]:
        """Autocomplete: note titles, then index terms."""
        p = fold(prefix)
        titles = [n.title for n in self.docs.values() if fold(n.title).startswith(p)]
        terms = sorted(self._expand_prefix(stem(p)), key=lambda t: -len(self.postings[t]))
        return (titles + [t for t in terms if t not in titles])[:limit]

    def search(self, query: str, *, limit: int = 20, offset: int = 0) -> tuple[list[SearchHit], int]:
        pq = parse_query(query)
        with self._lock:
            candidates: set[str] | None = None

            def restrict(ids: set[str]) -> None:
                nonlocal candidates
                candidates = ids if candidates is None else candidates & ids

            for group in pq.must:
                ids: set[str] = set()
                for t in group:
                    ids |= set(self.postings.get(t, {}))
                restrict(ids)
            expanded_prefixes: list[str] = []
            for p in pq.prefixes:
                exp = self._expand_prefix(p)
                expanded_prefixes.extend(exp)
                restrict({d for t in exp for d in self.postings.get(t, {})})
            for t in pq.title_terms:
                restrict({d for d, f in self.postings.get(t, {}).items() if "title" in f})
            if candidates is None:
                candidates = set(self.docs) if (pq.tags or pq.folders) else set()
            if pq.tags:
                candidates = {d for d in candidates
                              if any(tg.lower() == q or tg.lower().startswith(q + "/") for q in pq.tags for tg in self.docs[d].tags)}
            if pq.folders:
                candidates = {d for d in candidates if any(d.lower().startswith(f + "/") for f in pq.folders)}
            for t in pq.exclude:
                candidates -= set(self.postings.get(t, {}))
            for phrase in pq.phrases:
                pf = fold(phrase)
                candidates = {d for d in candidates if pf in fold(self.plain[d]) or pf in fold(self.docs[d].title)}

            scoring_terms = [t for g in pq.must for t in g] + expanded_prefixes + pq.title_terms
            scored = []
            for d in candidates:
                s = sum(self._score_term(t, d) for t in scoring_terms) or 0.01
                if pq.phrases:
                    s *= 1.5
                # small boost for well-connected notes (wiki authority)
                s *= 1 + 0.05 * math.log1p(len(self.vault._backlinks.get(d, ())))
                scored.append((s, d))
            scored.sort(key=lambda x: (-x[0], x[1]))
            total = len(scored)
            hits = []
            for s, d in scored[offset: offset + limit]:
                n = self.docs[d]
                matched = [t for t in scoring_terms if d in self.postings.get(t, {})]
                hits.append(SearchHit(d, n.title, s, self.snippet(d, scoring_terms, pq.phrases), matched, n.tags))
            return hits, total

    def snippet(self, doc: str, terms: list[str], phrases: list[str], width: int = 180) -> str:
        text = self.plain.get(doc, "")
        if not text:
            return ""
        folded = fold(text)
        pos = -1
        for p in phrases:
            pos = folded.find(fold(p))
            if pos >= 0:
                break
        if pos < 0:
            for m in re.finditer(r"[\wÀ-ɏ]+", folded):
                if stem(m.group(0)) in terms:
                    pos = m.start()
                    break
        pos = max(pos, 0)
        start = max(0, pos - width // 3)
        end = min(len(text), start + width)
        snip = text[start:end].strip()
        # highlight matches
        def mark(m: re.Match[str]) -> str:
            return f"**{m.group(0)}**" if stem(fold(m.group(0))) in terms else m.group(0)

        snip = re.sub(r"[\wÀ-ɏ]+", mark, snip)
        return ("…" if start > 0 else "") + snip + ("…" if end < len(text) else "")

    def stats(self) -> dict[str, Any]:
        return {"documents": len(self.docs), "terms": len(self.postings),
                "avg_body_tokens": round(self.avg_len.get("body", 0), 1)}


def _plain_text(body: str) -> str:
    """Markdown -> readable text for snippets."""
    t = re.sub(r"^\s*\|?\s*:?-{2,}.*$", " ", body, flags=re.MULTILINE)          # table separator rows
    t = re.sub(r"\[!(\w+)\][-+]?", " ", t)                                        # callout markers
    t = re.sub(r"!?\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", t)                        # [[a|alias]] -> alias
    t = re.sub(r"!?\[\[([^\]]+)\]\]", r"\1", t)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)                               # [text](url) -> text
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"(==|\*\*|__|~~|`+|^#{1,6}\s|^>\s?|\|)", " ", t, flags=re.MULTILINE)
    return re.sub(r"\s+", " ", t).strip()


def _code_text(body: str) -> str:
    """Identifiers from code blocks are still searchable (with lower weight via body field)."""
    blocks = re.findall(r"```[^\n]*\n(.*?)```", body, re.DOTALL)
    return " ".join(blocks)[:5000]
