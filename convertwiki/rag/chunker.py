"""Structure-aware markdown chunking for RAG.

Design goals
------------
* **Never cut semantic units**: code fences, tables, lists, block quotes/callouts are atomic unless they
  exceed ``max_tokens`` by themselves, in which case they are split on their natural boundaries
  (code lines, table rows with the header repeated, list items, sentences).
* **Heading-scoped**: chunks never span two sections; every chunk carries its heading breadcrumb
  (``Title > Section > Subsection``) which is prepended to ``embedding_text`` so the vector keeps context.
* **Token-budgeted** with tiktoken when available (heuristic fallback), with a ``min_tokens`` floor that
  merges tiny trailing pieces and sentence-aligned overlap between consecutive chunks of the same section.
* **Rich metadata** for filtering & citations: note id, title, tags, wikilinks, block types, char offsets,
  line range, prev/next ids, stable ids and content hashes for incremental re-indexing / de-duplication.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Iterator

from ..text import count_tokens
from ..vault.parser import parse_links, parse_tags, split_frontmatter

SENTENCE_RE = re.compile(r"(?<=[.!?…])[\"')\]]*\s+(?=[\"'(\[]?[A-ZÀ-Ý0-9])")


@dataclass
class Block:
    kind: str            # heading | paragraph | list | code | table | quote | hr | html | math
    text: str
    start: int           # char offset in body
    end: int
    line: int
    level: int = 0       # heading level


@dataclass
class Chunk:
    id: str
    note_id: str
    index: int
    text: str
    embedding_text: str
    tokens: int
    heading_path: list[str]
    block_types: list[str]
    start: int
    end: int
    line_start: int
    line_end: int
    content_hash: str
    title: str = ""
    tags: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    prev_id: str | None = None
    next_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ChunkerConfig:
    max_tokens: int = 512
    min_tokens: int = 64
    overlap_tokens: int = 64
    include_breadcrumb: bool = True
    strategy: str = "markdown"           # markdown | fixed | sentence
    metadata_keys: tuple[str, ...] = ("source", "author", "created", "type", "status", "url", "language")


# --------------------------------------------------------------------------- block parsing
FENCE_OPEN_RE = re.compile(r"^(\s{0,3})(`{3,}|~{3,})(.*)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
LIST_RE = re.compile(r"^\s{0,3}([-+*]|\d{1,9}[.)])\s+")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def parse_blocks(body: str) -> list[Block]:
    lines = body.split("\n")
    offsets = []
    pos = 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln) + 1
    blocks: list[Block] = []
    i = 0
    n = len(lines)

    def add(kind: str, a: int, b: int, level: int = 0) -> None:  # lines [a, b)
        text = "\n".join(lines[a:b]).strip("\n")
        if text.strip():
            blocks.append(Block(kind, text, offsets[a], offsets[b - 1] + len(lines[b - 1]), a + 1, level))

    while i < n:
        ln = lines[i]
        if not ln.strip():
            i += 1
            continue
        m = FENCE_OPEN_RE.match(ln)
        if m:
            fence = m.group(2)
            j = i + 1
            while j < n and not lines[j].strip().startswith(fence):
                j += 1
            add("code", i, min(j + 1, n))
            i = j + 1
            continue
        if ln.strip() == "$$":
            j = i + 1
            while j < n and lines[j].strip() != "$$":
                j += 1
            add("math", i, min(j + 1, n))
            i = j + 1
            continue
        m = HEADING_RE.match(ln)
        if m:
            add("heading", i, i + 1, len(m.group(1)))
            i += 1
            continue
        if re.match(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$", ln):
            add("hr", i, i + 1)
            i += 1
            continue
        if "|" in ln and i + 1 < n and TABLE_SEP_RE.match(lines[i + 1]):
            j = i + 2
            while j < n and "|" in lines[j] and lines[j].strip():
                j += 1
            add("table", i, j)
            i = j
            continue
        if ln.lstrip().startswith(">"):
            j = i
            while j < n and lines[j].lstrip().startswith(">"):
                j += 1
            add("quote", i, j)
            i = j
            continue
        if LIST_RE.match(ln) or re.match(r"^\s*[-*+]\s+\[[ xX]\]", ln):
            j = i + 1
            while j < n:
                if not lines[j].strip():
                    # blank line inside list continues if next line is indented or another item
                    if j + 1 < n and (lines[j + 1].startswith(("  ", "\t")) or LIST_RE.match(lines[j + 1])):
                        j += 1
                        continue
                    break
                if LIST_RE.match(lines[j]) or lines[j].startswith(("  ", "\t")):
                    j += 1
                    continue
                if HEADING_RE.match(lines[j]) or FENCE_OPEN_RE.match(lines[j]):
                    break
                j += 1  # lazy continuation
            add("list", i, j)
            i = j
            continue
        if ln.lstrip().startswith("<") and re.match(r"^\s*<(div|details|table|figure|iframe|section)", ln, re.I):
            j = i + 1
            while j < n and lines[j].strip():
                j += 1
            add("html", i, j)
            i = j
            continue
        j = i + 1
        while j < n and lines[j].strip() and not (HEADING_RE.match(lines[j]) or FENCE_OPEN_RE.match(lines[j])
                                                  or LIST_RE.match(lines[j]) or lines[j].lstrip().startswith(">")
                                                  or ("|" in lines[j] and j + 1 < n and TABLE_SEP_RE.match(lines[j + 1]))):
            j += 1
        add("paragraph", i, j)
        i = j
    return blocks


# --------------------------------------------------------------------------- splitting oversized blocks
def split_sentences(text: str) -> list[str]:
    parts = SENTENCE_RE.split(text)
    return [p for p in (s.strip() for s in parts) if p]


def _pack(pieces: list[str], max_tokens: int, joiner: str) -> list[str]:
    out, cur, cur_t = [], [], 0
    for p in pieces:
        t = count_tokens(p)
        if cur and cur_t + t > max_tokens:
            out.append(joiner.join(cur))
            cur, cur_t = [], 0
        if t > max_tokens:  # a single piece is still too big: hard split by words
            words = p.split(" ")
            buf: list[str] = []
            for w in words:
                buf.append(w)
                if count_tokens(" ".join(buf)) >= max_tokens:
                    out.append(" ".join(buf))
                    buf = []
            if buf:
                cur, cur_t = [" ".join(buf)], count_tokens(" ".join(buf))
            continue
        cur.append(p)
        cur_t += t
    if cur:
        out.append(joiner.join(cur))
    return out


def split_block(block: Block, max_tokens: int) -> list[str]:
    if count_tokens(block.text) <= max_tokens:
        return [block.text]
    if block.kind == "code":
        lines = block.text.split("\n")
        opener, closer = lines[0], lines[-1] if len(lines) > 1 and lines[-1].strip().startswith(lines[0].strip()[:3]) else lines[0][:3]
        inner = lines[1:-1] if len(lines) > 1 else lines
        budget = max_tokens - count_tokens(opener + closer) - 2
        return [f"{opener}\n{part}\n{closer}" for part in _pack(inner, budget, "\n")]
    if block.kind == "table":
        rows = block.text.split("\n")
        header = "\n".join(rows[:2])
        budget = max_tokens - count_tokens(header)
        return [f"{header}\n{part}" for part in _pack(rows[2:], budget, "\n")]
    if block.kind == "list":
        items: list[str] = []
        for ln in block.text.split("\n"):
            if LIST_RE.match(ln) and not ln.startswith((" ", "\t")) or not items:
                items.append(ln)
            else:
                items[-1] += "\n" + ln
        return _pack(items, max_tokens, "\n")
    if block.kind == "quote":
        inner = re.sub(r"^\s*> ?", "", block.text, flags=re.MULTILINE)
        return ["\n".join("> " + ln for ln in part.split("\n")) for part in _pack(split_sentences(inner), max_tokens - 4, " ")]
    return _pack(split_sentences(block.text), max_tokens, " ")


def _tail_overlap(text: str, overlap_tokens: int) -> str:
    if overlap_tokens <= 0:
        return ""
    sents = split_sentences(text)
    out: list[str] = []
    for s in reversed(sents):
        if count_tokens(" ".join([s, *out])) > overlap_tokens:
            break
        out.insert(0, s)
    return " ".join(out)


# --------------------------------------------------------------------------- chunker
class MarkdownChunker:
    def __init__(self, config: ChunkerConfig | None = None, **kw: Any) -> None:
        self.config = config or ChunkerConfig(**kw)

    def chunk_note(self, note) -> list[Chunk]:
        """Chunk a :class:`convertwiki.vault.Note`."""
        return self.chunk_text(note.content, note_id=note.id, title=note.title)

    def chunk_text(self, text: str, *, note_id: str = "doc", title: str | None = None) -> list[Chunk]:
        cfg = self.config
        meta, body = split_frontmatter(text)
        body_offset = len(text) - len(body)
        tags = parse_tags(body, meta)
        title = title or (meta.get("title") if isinstance(meta.get("title"), str) else None) or note_id.split("/")[-1]
        extra = {k: meta[k] for k in cfg.metadata_keys if k in meta}
        if cfg.strategy == "fixed":
            pieces = self._fixed(body)
        elif cfg.strategy == "sentence":
            pieces = self._sentence(body)
        else:
            pieces = self._structured(body, title)
        chunks: list[Chunk] = []
        for idx, (path, kinds, txt, start, end, line_start, line_end) in enumerate(pieces):
            path_list = [title, *path] if path and path[0] != title else (path or [title])
            breadcrumb = " > ".join(path_list)
            emb = f"{breadcrumb}\n\n{txt}" if cfg.include_breadcrumb else txt
            h = hashlib.sha256(txt.encode()).hexdigest()
            cid = hashlib.sha1(f"{note_id}\x00{idx}\x00{h}".encode()).hexdigest()[:16]
            chunks.append(Chunk(
                id=cid, note_id=note_id, index=idx, text=txt, embedding_text=emb, tokens=count_tokens(emb),
                heading_path=path_list, block_types=sorted(set(kinds)), start=start + body_offset,
                end=end + body_offset, line_start=line_start, line_end=line_end, content_hash=h[:16],
                title=title, tags=tags, links=sorted({ln.target for ln in parse_links(txt)}), metadata=extra,
            ))
        for a, b in zip(chunks, chunks[1:]):
            a.next_id, b.prev_id = b.id, a.id
        return chunks

    # ---- strategies -------------------------------------------------------
    def _structured(self, body: str, title: str):
        cfg = self.config
        blocks = parse_blocks(body)
        sections: list[tuple[list[str], list[Block]]] = []
        path: list[tuple[int, str]] = []
        cur: list[Block] = []
        for b in blocks:
            if b.kind == "heading":
                if cur:
                    sections.append(([t for _, t in path], cur))
                    cur = []
                text = HEADING_RE.match(b.text).group(2) if HEADING_RE.match(b.text) else b.text
                while path and path[-1][0] >= b.level:
                    path.pop()
                if not (b.level == 1 and text.strip() == title and not path):
                    path.append((b.level, text.strip()))
                cur.append(b)  # keep heading inside its chunk text
            else:
                cur.append(b)
        if cur:
            sections.append(([t for _, t in path], cur))

        out = []
        budget = cfg.max_tokens - (count_tokens(title) + 10 if cfg.include_breadcrumb else 0)
        for spath, sblocks in sections:
            budget_s = budget - sum(count_tokens(p) for p in spath)
            budget_s = max(budget_s, cfg.min_tokens)
            content_budget = max(budget_s - cfg.overlap_tokens, cfg.min_tokens)
            pieces: list[tuple[str, str, Block]] = []  # (kind, text, span block)
            for b in sblocks:
                if b.kind == "hr":
                    continue
                parts = split_block(b, content_budget)
                cursor = 0
                for part in parts:
                    if len(parts) == 1:
                        pieces.append((b.kind, part, b))
                        continue
                    # locate the piece inside the block to keep precise offsets / line numbers
                    skip = {"code": 1, "table": 2}.get(b.kind, 0)
                    plines = part.split("\n")
                    probe = "\n".join(plines[1:-1] if b.kind == "code" else plines[skip:])[:80] if skip else part[:80]
                    k = 0 if part is parts[0] else b.text.find(probe, cursor)
                    if k < 0:
                        pieces.append((b.kind, part, b))
                        continue
                    cursor = k + 1
                    end_k = min(len(b.text), k + len(part))
                    span = Block(b.kind, part, b.start + k, b.start + end_k, b.line + b.text.count("\n", 0, k), b.level)
                    pieces.append((b.kind, part, span))
            groups: list[list[tuple[str, str, Block]]] = []
            cur_g: list[tuple[str, str, Block]] = []
            cur_t = 0
            for p in pieces:
                t = count_tokens(p[1])
                heading_alone = len(cur_g) == 1 and cur_g[0][0] == "heading"
                if cur_g and cur_t + t > content_budget and not heading_alone:
                    groups.append(cur_g)
                    cur_g, cur_t = [], 0
                cur_g.append(p)
                cur_t += t + 1
            if cur_g:
                # merge a too-small tail into the previous group of the same section when it fits
                if groups and cur_t < cfg.min_tokens and \
                        sum(count_tokens(x[1]) for x in groups[-1]) + cur_t <= budget_s * 1.15:
                    groups[-1].extend(cur_g)
                else:
                    groups.append(cur_g)
            prev_text = ""
            for g in groups:
                txt = "\n\n".join(x[1] for x in g)
                if prev_text and cfg.overlap_tokens and g[0][0] in ("paragraph", "list", "quote"):
                    ov = _tail_overlap(prev_text, cfg.overlap_tokens)
                    if ov and count_tokens(f"{ov}\n\n{txt}") <= budget_s:
                        txt = f"{ov}\n\n{txt}"
                prev_text = "\n\n".join(x[1] for x in g if x[0] in ("paragraph", "quote", "list"))
                start = min(x[2].start for x in g)
                end = max(x[2].end for x in g)
                out.append((spath, [x[0] for x in g], txt, start, end, min(x[2].line for x in g),
                            max(x[2].line + x[2].text.count("\n") for x in g)))
        # merge whole tiny sections forward into the next sibling section (e.g. a heading with a one-liner)
        merged = []
        for item in out:
            if merged and count_tokens(merged[-1][2]) < cfg.min_tokens and \
                    count_tokens(merged[-1][2]) + count_tokens(item[2]) <= budget and \
                    merged[-1][0][:-1] == item[0][:-1] and "heading" in item[1]:
                p = merged[-1]
                merged[-1] = (p[0][:-1] or item[0][:-1] or p[0], p[1] + item[1], f"{p[2]}\n\n{item[2]}",
                              p[3], item[4], p[5], item[6])
            else:
                merged.append(item)
        return merged

    def _fixed(self, body: str):
        """Sliding token window over words (prefix sums keep it linear)."""
        cfg = self.config
        words = list(re.finditer(r"\S+", body))
        if not words:
            return []
        prefix = [0]
        for w in words:
            prefix.append(prefix[-1] + count_tokens(w.group(0)))
        out = []
        i = 0
        while i < len(words):
            j = i + 1
            while j < len(words) and prefix[j + 1] - prefix[i] <= cfg.max_tokens:
                j += 1
            s, e = words[i].start(), words[j - 1].end()
            out.append(([], ["text"], body[s:e], s, e, body.count("\n", 0, s) + 1, body.count("\n", 0, e) + 1))
            if j >= len(words):
                break
            k = j
            while k > i + 1 and prefix[j] - prefix[k - 1] <= cfg.overlap_tokens:
                k -= 1
            i = k if cfg.overlap_tokens else j
        return out

    def _sentence(self, body: str):
        cfg = self.config
        out = []
        sents = [(m.start(), m.end()) for m in re.finditer(r"[^.!?\n]+(?:[.!?]+|\n|$)", body) if m.group(0).strip()]
        cur: list[tuple[int, int]] = []
        for s in sents:
            if cur and count_tokens(body[cur[0][0]:s[1]]) > cfg.max_tokens:
                a, b = cur[0][0], cur[-1][1]
                out.append(([], ["text"], body[a:b].strip(), a, b, body.count("\n", 0, a) + 1, body.count("\n", 0, b) + 1))
                keep: list[tuple[int, int]] = []
                for c in reversed(cur):
                    if count_tokens(body[c[0]:cur[-1][1]]) > cfg.overlap_tokens:
                        break
                    keep.insert(0, c)
                cur = keep
            cur.append(s)
        if cur:
            a, b = cur[0][0], cur[-1][1]
            out.append(([], ["text"], body[a:b].strip(), a, b, body.count("\n", 0, a) + 1, body.count("\n", 0, b) + 1))
        return out


# --------------------------------------------------------------------------- vault helpers
def chunk_vault(vault, config: ChunkerConfig | None = None, note_ids: Iterable[str] | None = None) -> Iterator[Chunk]:
    chunker = MarkdownChunker(config)
    notes = [vault.get(n) for n in note_ids] if note_ids else vault.notes()
    for n in notes:
        for c in chunker.chunk_note(n):
            c.metadata.setdefault("backlinks", len(vault._backlinks.get(n.id, ())))
            c.metadata.setdefault("folder", n.folder)
            yield c


def export_jsonl(chunks: Iterable[Chunk], fp) -> int:
    count = 0
    for c in chunks:
        fp.write(json.dumps(c.to_dict(), ensure_ascii=False) + "\n")
        count += 1
    return count


def chunk_stats(chunks: list[Chunk]) -> dict[str, Any]:
    if not chunks:
        return {"chunks": 0}
    toks = sorted(c.tokens for c in chunks)
    kinds: dict[str, int] = {}
    for c in chunks:
        for k in c.block_types:
            kinds[k] = kinds.get(k, 0) + 1
    hashes = [c.content_hash for c in chunks]
    return {
        "chunks": len(chunks),
        "notes": len({c.note_id for c in chunks}),
        "tokens": {"total": sum(toks), "min": toks[0], "max": toks[-1], "avg": round(sum(toks) / len(toks), 1),
                   "p50": toks[len(toks) // 2], "p95": toks[min(len(toks) - 1, int(len(toks) * 0.95))]},
        "block_types": kinds,
        "duplicates": len(hashes) - len(set(hashes)),
    }
