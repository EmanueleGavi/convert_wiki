"""HTML -> Markdown converter (CommonMark + GFM + Obsidian extensions).

Supports headings, paragraphs, emphasis (bold/italic/underline/strike/highlight), inline & fenced
code with language detection, block quotes, nested ordered/unordered/task lists, tables with
alignment, links, images (including ``data:`` URIs extracted as attachments), definition lists,
figures, details/summary (as Obsidian callouts), sup/sub/kbd, horizontal rules and line breaks.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

from . import mdutils

BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "details", "dialog", "dd", "div", "dl", "dt", "fieldset",
    "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "hr", "li",
    "main", "nav", "ol", "p", "pre", "section", "table", "ul", "summary", "center",
}
SKIP_TAGS = {"script", "style", "noscript", "template", "head", "meta", "link", "svg", "canvas", "iframe",
             "object", "embed", "button", "input", "select", "textarea", "option"}
LANG_RE = re.compile(r"(?:lang(?:uage)?-|highlight-source-|brush:\s*)([\w+#-]+)")


@dataclass
class HtmlContext:
    base_url: str | None = None
    attachments: dict[str, bytes] = field(default_factory=dict)
    attachment_prefix: str = "html"
    list_depth: int = 0
    in_pre: bool = False
    in_table: bool = False
    footnotes: list[str] = field(default_factory=list)


class HtmlToMarkdown:
    def __init__(self, *, base_url: str | None = None, attachment_prefix: str = "html",
                 resolve_image: "callable | None" = None) -> None:
        self.ctx = HtmlContext(base_url=base_url, attachment_prefix=attachment_prefix)
        self.resolve_image = resolve_image

    # ------------------------------------------------------------------ public
    def convert(self, html: str) -> str:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "lxml") if _has_lxml() else BeautifulSoup(html, "html.parser")
        root = soup.body or soup
        md = self.blocks(root)
        return mdutils.normalize(md)

    def title(self, html: str) -> str | None:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        if soup.title and soup.title.string:
            return soup.title.string.strip()
        h1 = soup.find("h1")
        return h1.get_text(" ", strip=True) if h1 else None

    # ------------------------------------------------------------------ blocks
    def blocks(self, node) -> str:
        parts: list[str] = []
        inline_buf: list[str] = []

        def flush() -> None:
            text = "".join(inline_buf).strip()
            inline_buf.clear()
            if text:
                parts.append(text)

        for child in getattr(node, "children", []):
            name = getattr(child, "name", None)
            if name is None:
                if _is_comment(child):
                    continue
                inline_buf.append(self.text(str(child)))
            elif name in SKIP_TAGS:
                continue
            elif name in BLOCK_TAGS:
                flush()
                block = self.block(child)
                if block and block.strip():
                    parts.append(block.strip("\n"))
            else:
                inline_buf.append(self.inline(child))
        flush()
        return "\n\n".join(parts)

    def block(self, el) -> str:
        name = el.name
        if name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            text = self.inline_children(el).strip()
            return mdutils.heading(text.replace("\n", " "), int(name[1]))
        if name == "p":
            return self.inline_children(el).strip()
        if name == "hr":
            return "---"
        if name == "pre":
            return self.pre(el)
        if name == "blockquote":
            return mdutils.blockquote(self.blocks(el))
        if name in {"ul", "ol"}:
            return self.list(el)
        if name == "table":
            return self.table(el)
        if name == "dl":
            return self.deflist(el)
        if name == "figure":
            body = self.blocks(el)
            return body
        if name == "figcaption":
            text = self.inline_children(el).strip()
            return f"*{text}*" if text else ""
        if name == "details":
            summary = el.find("summary")
            title = summary.get_text(" ", strip=True) if summary else "Details"
            if summary:
                summary.extract()
            inner = self.blocks(el)
            return mdutils.blockquote(f"[!note]- {title}\n{inner}")
        if name == "li":  # stray li
            return f"- {self.blocks(el)}"
        return self.blocks(el)

    def pre(self, el) -> str:
        code = el.find("code")
        classes = " ".join((el.get("class") or []) + ((code.get("class") or []) if code else []))
        m = LANG_RE.search(classes)
        lang = m.group(1) if m else (el.get("data-lang") or (code.get("data-lang") if code else "") or "")
        text = (code or el).get_text()
        return mdutils.code_block(text.strip("\n"), lang)

    def list(self, el, depth: int = 0) -> str:
        ordered = el.name == "ol"
        try:
            start = int(el.get("start", 1))
        except ValueError:
            start = 1
        lines: list[str] = []
        idx = start
        for li in el.find_all("li", recursive=False):
            marker = f"{idx}." if ordered else "-"
            idx += 1
            checkbox = li.find("input", attrs={"type": "checkbox"}, recursive=True)
            task = ""
            if checkbox is not None and checkbox.find_parent("li") is li:
                task = "[x] " if checkbox.has_attr("checked") else "[ ] "
                checkbox.extract()
            nested = []
            for sub in li.find_all(["ul", "ol"], recursive=False):
                nested.append(sub.extract())
            content = self.blocks(li).strip()
            indent = " " * (len(marker) + 1)
            content_lines = content.split("\n") if content else [""]
            first = f"{marker} {task}{content_lines[0]}".rstrip()
            lines.append(first)
            for cl in content_lines[1:]:
                lines.append(f"{indent}{cl}" if cl.strip() else "")
            for sub in nested:
                sub_md = self.list(sub, depth + 1)
                lines.extend(f"{indent}{ln}" if ln.strip() else "" for ln in sub_md.split("\n"))
        return "\n".join(lines)

    def table(self, el) -> str:
        rows = []
        align: list[str] = []
        header_found = False
        for tr in el.find_all("tr"):
            if tr.find_parent("table") is not el:
                continue
            cells = tr.find_all(["th", "td"], recursive=False)
            row: list[str] = []
            for c in cells:
                prev = self.ctx.in_table
                self.ctx.in_table = True
                text = self.inline_children(c).strip()
                for nested in c.find_all(["ul", "ol"]):
                    text = text or nested.get_text(" ", strip=True)
                self.ctx.in_table = prev
                row.append(text)
                span = int(c.get("colspan", 1) or 1) if str(c.get("colspan", "1")).isdigit() else 1
                row.extend([""] * (span - 1))
            if not row:
                continue
            if not rows:
                header_found = all(c.name == "th" for c in cells) or tr.find_parent("thead") is not None
                for c in cells:
                    a = (c.get("align") or "").lower()
                    style = (c.get("style") or "").lower()
                    if not a:
                        m = re.search(r"text-align:\s*(left|right|center)", style)
                        a = m.group(1) if m else ""
                    align.append(a)
            rows.append(row)
        if not rows:
            return ""
        caption = el.find("caption")
        out = mdutils.table(rows, header=header_found, align=align)
        if caption:
            out = f"*{caption.get_text(' ', strip=True)}*\n\n{out}"
        return out

    def deflist(self, el) -> str:
        out = []
        for child in el.find_all(["dt", "dd"], recursive=False):
            text = self.inline_children(child).strip()
            out.append(f"**{text}**" if child.name == "dt" else f": {text}")
        return "\n".join(out)

    # ------------------------------------------------------------------ inline
    def text(self, s: str) -> str:
        if self.ctx.in_pre:
            return s
        s = re.sub(r"[ \t\r\n\f]+", " ", s)
        return mdutils.escape(s, line_start=False)

    def inline_children(self, el) -> str:
        out = []
        for child in el.children:
            name = getattr(child, "name", None)
            if name is None:
                if not _is_comment(child):
                    out.append(self.text(str(child)))
            elif name in SKIP_TAGS:
                continue
            elif name in {"ul", "ol"} and not self.ctx.in_table:
                out.append("\n" + self.list(child) + "\n")
            elif name in {"p", "div"}:
                inner = self.inline_children(child).strip()
                out.append(("<br>" if self.ctx.in_table else "\n\n") + inner)
            else:
                out.append(self.inline(child))
        return "".join(out)

    def inline(self, el) -> str:
        name = el.name
        if name in SKIP_TAGS:
            return ""
        if name == "br":
            return "<br>" if self.ctx.in_table else "  \n"
        if name in {"strong", "b"}:
            return mdutils.bold(self.inline_children(el))
        if name in {"em", "i", "cite", "dfn", "var"}:
            return mdutils.italic(self.inline_children(el))
        if name in {"s", "del", "strike"}:
            return mdutils.strike(self.inline_children(el))
        if name in {"u", "ins"}:
            inner = self.inline_children(el)
            return f"<u>{inner}</u>" if inner.strip() else inner
        if name == "mark":
            return mdutils.wrap(self.inline_children(el), "==")
        if name in {"sup", "sub"}:
            return f"<{name}>{self.inline_children(el)}</{name}>"
        if name == "kbd":
            return f"<kbd>{el.get_text()}</kbd>"
        if name in {"code", "tt", "samp"}:
            return mdutils.inline_code(el.get_text())
        if name == "a":
            return self.anchor(el)
        if name == "img":
            return self.img(el)
        if name == "q":
            return f"“{self.inline_children(el)}”"
        if name == "abbr" and el.get("title"):
            return f"{self.inline_children(el)} ({el['title']})"
        if name in {"span", "font"}:
            inner = self.inline_children(el)
            style = (el.get("style") or "").replace(" ", "").lower()
            if "font-weight:bold" in style or "font-weight:700" in style:
                inner = mdutils.bold(inner)
            if "font-style:italic" in style:
                inner = mdutils.italic(inner)
            if "line-through" in style:
                inner = mdutils.strike(inner)
            return inner
        if name in BLOCK_TAGS:
            return "\n\n" + self.block(el) + "\n\n"
        return self.inline_children(el)

    def anchor(self, el) -> str:
        text = self.inline_children(el).strip()
        href = (el.get("href") or "").strip()
        if not href or href.startswith("javascript:"):
            return text
        if self.ctx.base_url and not re.match(r"^[a-z][a-z0-9+.-]*:|^#", href, re.I):
            href = urljoin(self.ctx.base_url, href)
        if href.startswith("mailto:") and text == href[7:]:
            return f"<{href[7:]}>"
        if text == href and re.match(r"^https?://", href):
            return f"<{href}>"
        return mdutils.link(text or href, href, el.get("title"))

    def img(self, el) -> str:
        src = (el.get("src") or el.get("data-src") or "").strip()
        alt = (el.get("alt") or "").replace("[", "").replace("]", "")
        if not src:
            return ""
        if src.startswith("data:"):
            m = re.match(r"data:image/([\w.+-]+);base64,(.+)", src, re.DOTALL)
            if not m:
                return ""
            data = base64.b64decode(m.group(2))
            ext = {"jpeg": "jpg", "svg+xml": "svg"}.get(m.group(1), m.group(1))
            name = f"{self.ctx.attachment_prefix}-{hashlib.sha1(data).hexdigest()[:10]}.{ext}"
            self.ctx.attachments[name] = data
            return f"![[{name}]]"
        if self.resolve_image:
            resolved = self.resolve_image(src)
            if resolved:
                return f"![[{resolved}]]"
        if self.ctx.base_url and not re.match(r"^[a-z]+:", src, re.I):
            src = urljoin(self.ctx.base_url, src)
        return mdutils.image(alt, src)


def _is_comment(node) -> bool:
    from bs4 import Comment, Doctype, ProcessingInstruction

    return isinstance(node, (Comment, Doctype, ProcessingInstruction))


def _has_lxml() -> bool:
    import importlib.util

    return importlib.util.find_spec("lxml") is not None


def html_to_markdown(html: str, **kw) -> tuple[str, dict[str, bytes]]:
    conv = HtmlToMarkdown(**kw)
    md = conv.convert(html)
    return md, conv.ctx.attachments
