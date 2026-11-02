"""Markdown parsing helpers: front matter, wikilinks, tags, headings, embeds."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import yaml

FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
# [[Target]], [[Target|Alias]], [[Target#Heading]], [[Target#^block]], ![[Embed]]
WIKILINK_RE = re.compile(r"(!?)\[\[([^\[\]\|#\^]+?)?(?:#(\^?[^\[\]\|]+?))?(?:\|([^\[\]]+?))?\]\]")
MDLINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)\s]+?\.md)(?:#([^)\s]+))?\)")
TAG_RE = re.compile(r"(?<![\w/&#`])#([A-Za-z_À-ɏ][\w\-/À-ɏ]*)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$", re.MULTILINE)
FENCE_RE = re.compile(r"^(```|~~~).*?^\1[ \t]*$", re.MULTILINE | re.DOTALL)
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


@dataclass
class Link:
    target: str
    alias: str | None = None
    heading: str | None = None
    embed: bool = False
    kind: str = "wikilink"  # wikilink | markdown


@dataclass
class Heading:
    level: int
    text: str
    line: int


@dataclass
class ParsedNote:
    frontmatter: dict[str, Any]
    body: str
    links: list[Link] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    headings: list[Heading] = field(default_factory=list)
    title: str | None = None


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    try:
        data = yaml.safe_load(m.group(1)) or {}
        if not isinstance(data, dict):
            data = {}
    except yaml.YAMLError:
        data = {}
    return data, text[m.end():]


def render_frontmatter(meta: dict[str, Any], body: str) -> str:
    if not meta:
        return body
    dumped = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    return f"---\n{dumped}\n---\n\n{body.lstrip()}"


def strip_code(text: str) -> str:
    """Remove fenced and inline code so links/tags inside code are ignored."""
    text = FENCE_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    return INLINE_CODE_RE.sub("", text)


def normalize_target(target: str) -> str:
    t = target.strip().replace("\\", "/")
    if t.lower().endswith(".md"):
        t = t[:-3]
    return t


def parse_links(text: str) -> list[Link]:
    clean = strip_code(text)
    links: list[Link] = []
    for m in WIKILINK_RE.finditer(clean):
        embed, target, heading, alias = m.groups()
        if not target:
            continue  # same-note heading link [[#Heading]]
        links.append(Link(normalize_target(target), alias, heading, bool(embed), "wikilink"))
    for m in MDLINK_RE.finditer(clean):
        embed, alias, target, heading = m.groups()
        if "://" in target:
            continue
        from urllib.parse import unquote
        links.append(Link(normalize_target(unquote(target)), alias or None, heading, bool(embed), "markdown"))
    return links


def parse_tags(text: str, frontmatter: dict[str, Any] | None = None) -> list[str]:
    tags: list[str] = []
    fm_tags = (frontmatter or {}).get("tags") or (frontmatter or {}).get("tag") or []
    if isinstance(fm_tags, str):
        fm_tags = [t.strip() for t in re.split(r"[,\s]+", fm_tags) if t.strip()]
    for t in fm_tags:
        tags.append(str(t).lstrip("#"))
    clean = strip_code(text)
    clean = HEADING_RE.sub(lambda m: m.group(2), clean)  # avoid treating '# Title' as tag
    for m in TAG_RE.finditer(clean):
        tag = m.group(1)
        if not tag.isdigit():
            tags.append(tag)
    seen: dict[str, None] = {}
    for t in tags:
        seen.setdefault(t, None)
    return list(seen)


def parse_headings(text: str) -> list[Heading]:
    clean = strip_code(text)
    out = []
    for m in HEADING_RE.finditer(clean):
        line = clean.count("\n", 0, m.start()) + 1
        out.append(Heading(len(m.group(1)), m.group(2).strip(), line))
    return out


def parse_note(text: str) -> ParsedNote:
    fm, body = split_frontmatter(text)
    headings = parse_headings(body)
    title = fm.get("title") if isinstance(fm.get("title"), str) else None
    if not title:
        h1 = next((h for h in headings if h.level == 1), None)
        title = h1.text if h1 else None
    return ParsedNote(
        frontmatter=fm,
        body=body,
        links=parse_links(body),
        tags=parse_tags(body, fm),
        headings=headings,
        title=title,
    )


def slugify(text: str) -> str:
    s = re.sub(r"[^\w\s\-]", "", text, flags=re.UNICODE).strip().lower()
    return re.sub(r"[\s_]+", "-", s)


def safe_filename(name: str) -> str:
    """Make a note title usable as a file name (Obsidian-compatible)."""
    name = re.sub(r'[\\/:*?"<>|#^\[\]]', " ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:180] or "Untitled"
