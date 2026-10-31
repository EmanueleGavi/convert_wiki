"""Markdown formatting primitives shared by every converter (CommonMark + GFM rules)."""

from __future__ import annotations

import re
from typing import Iterable, Sequence

_ESCAPE_RE = re.compile(r"([\\`*\[\]~])|(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])|<(?=[A-Za-z/!?])")
_BLOCK_START_RE = re.compile(r"^(\s*)([#>])")
_OL_START_RE = re.compile(r"^(\s*)(\d+)([.)])(?=\s|$)")
_UL_START_RE = re.compile(r"^(\s*)([-+=])(?=\s|$|[-=]{2,})")


def _escape_line_start(line: str) -> str:
    line = _OL_START_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}\\{m.group(3)}", line)
    line = _BLOCK_START_RE.sub(lambda m: f"{m.group(1)}\\{m.group(2)}", line)
    return _UL_START_RE.sub(lambda m: f"{m.group(1)}\\{m.group(2)}", line)


def escape(text: str, *, line_start: bool = True) -> str:
    """Escape markdown control characters in plain text."""
    if not text:
        return ""
    out = _ESCAPE_RE.sub(lambda m: "\\" + m.group(0), text)
    if line_start:
        out = "\n".join(_escape_line_start(ln) for ln in out.split("\n"))
    return out


def escape_cell(text: str) -> str:
    text = re.sub(r"\s*\n\s*", "<br>", str(text).strip())
    return re.sub(r"(?<!\\)\|", r"\\|", text)


def wrap(text: str, marker: str) -> str:
    """Wrap inline text with an emphasis marker keeping surrounding whitespace outside."""
    if not text or not text.strip():
        return text
    lead = text[: len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()):]
    return f"{lead}{marker}{text.strip()}{marker}{trail}"


def bold(t: str) -> str:
    return wrap(t, "**")


def italic(t: str) -> str:
    return wrap(t, "*")


def strike(t: str) -> str:
    return wrap(t, "~~")


def inline_code(t: str) -> str:
    if not t:
        return ""
    ticks = "`"
    while ticks in t:
        ticks += "`"
    pad = " " if t.startswith("`") or t.endswith("`") else ""
    return f"{ticks}{pad}{t}{pad}{ticks}"


def code_block(code: str, lang: str = "") -> str:
    fence = "```"
    while fence in code:
        fence += "`"
    return f"{fence}{lang}\n{code.rstrip()}\n{fence}"


def heading(text: str, level: int) -> str:
    level = min(max(level, 1), 6)
    text = " ".join(text.split())
    return f"{'#' * level} {text}" if text else ""


def link(text: str, url: str, title: str | None = None) -> str:
    url = url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
    t = f' "{title}"' if title else ""
    return f"[{text or url}]({url}{t})"


def image(alt: str, src: str) -> str:
    return f"![{alt}]({src.replace(' ', '%20')})"


def blockquote(text: str) -> str:
    return "\n".join(f"> {ln}" if ln.strip() else ">" for ln in text.strip("\n").split("\n"))


def table(rows: Sequence[Sequence[object]], *, header: bool = True, align: Sequence[str] | None = None) -> str:
    """Render a GFM table. ``align`` entries: left|center|right|''."""
    rows = [[escape_cell("" if c is None else c) for c in r] for r in rows if r is not None]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [list(r) + [""] * (width - len(r)) for r in rows]
    if not header:
        rows.insert(0, [f"Col {i + 1}" for i in range(width)])
    align = list(align or []) + [""] * width
    seps = []
    for i in range(width):
        a = align[i]
        seps.append(":---:" if a == "center" else "---:" if a == "right" else ":---" if a == "left" else "---")
    lines = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(seps) + " |"]
    lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(lines)


def bullet_list(items: Iterable[str], ordered: bool = False, level: int = 0) -> str:
    out = []
    for i, it in enumerate(items, 1):
        marker = f"{i}." if ordered else "-"
        out.append(f"{'  ' * level * (2 if ordered else 1)}{marker} {it}")
    return "\n".join(out)


def normalize(md: str) -> str:
    """Clean up generated markdown: trailing spaces, excess blank lines, final newline."""
    lines = [ln.rstrip() if not ln.endswith("  ") else ln.rstrip() + "  " for ln in md.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    out: list[str] = []
    in_fence = False
    blank = 0
    for ln in lines:
        if re.match(r"^\s*(```|~~~)", ln):
            in_fence = not in_fence
        if not in_fence and not ln.strip():
            blank += 1
            if blank > 1:
                continue
            out.append("")
            continue
        blank = 0
        out.append(ln)
    return "\n".join(out).strip("\n") + "\n"
