"""Text-based, structured, web, e-book, email, notebook, media and archive formats.

Importing this module registers every converter (office/pdf modules included).
"""

from __future__ import annotations

import csv
import email
import email.policy
import io
import json
import mimetypes
import re
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from . import mdutils, office, pdf  # noqa: F401  (registration side effects)
from .base import ConversionError, ConversionResult, Source, convert, decode_text, register, sniff
from .html import HtmlToMarkdown

# ---------------------------------------------------------------------------- web
@register("html", ("html", "htm", "xhtml", "mhtml", "shtml"), ("text/html", "application/xhtml+xml"),
          requires=("bs4",))
def convert_html(src: Source) -> ConversionResult:
    html = src.text()
    conv = HtmlToMarkdown(attachment_prefix=_prefix(src))
    md = conv.convert(html)
    meta: dict[str, Any] = {}
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for m in soup.find_all("meta"):
        key = (m.get("name") or m.get("property") or "").lower()
        if key in {"description", "author", "keywords", "og:title", "og:url", "article:published_time"} and m.get("content"):
            meta[key.replace("og:", "").replace("article:", "")] = m["content"]
    canonical = soup.find("link", rel="canonical")
    if canonical and canonical.get("href"):
        meta["url"] = canonical["href"]
    return ConversionResult(md, title=conv.title(html), metadata=meta, attachments=conv.ctx.attachments)


def _prefix(src: Source) -> str:
    return src.attachment_prefix or re.sub(r"[^\w\-]+", "_", src.stem)[:40]


# ---------------------------------------------------------------------------- epub
@register("epub", ("epub",), ("application/epub+zip",), requires=("bs4",))
def convert_epub(src: Source) -> ConversionResult:
    """EPUB via the OPF spine (no hard dependency on ebooklib)."""
    from lxml import etree

    z = zipfile.ZipFile(io.BytesIO(src.data))
    container = etree.fromstring(z.read("META-INF/container.xml"))
    opf_path = container.find(".//{*}rootfile").get("full-path")
    opf = etree.fromstring(z.read(opf_path))
    base = str(PurePosixPath(opf_path).parent)
    base = "" if base == "." else base + "/"
    manifest = {i.get("id"): i for i in opf.iter("{*}item")}
    title_el = opf.find(".//{http://purl.org/dc/elements/1.1/}title")
    creator = opf.find(".//{http://purl.org/dc/elements/1.1/}creator")
    lang = opf.find(".//{http://purl.org/dc/elements/1.1/}language")
    attachments: dict[str, bytes] = {}
    names = set(z.namelist())

    def resolve_image(href: str, chapter_dir: str) -> str | None:
        path = str(PurePosixPath(chapter_dir) / href) if chapter_dir else href
        parts: list[str] = []
        for seg in path.split("/"):
            if seg == "..":
                if parts:
                    parts.pop()
            elif seg and seg != ".":
                parts.append(seg)
        path = "/".join(parts)
        if path in names:
            name = f"{_prefix(src)}-{PurePosixPath(path).name}"
            attachments[name] = z.read(path)
            return name
        return None

    chapters = []
    for ref in opf.iter("{*}itemref"):
        item = manifest.get(ref.get("idref"))
        if item is None or "html" not in (item.get("media-type") or ""):
            continue
        href = base + item.get("href")
        if href not in names:
            continue
        chapter_dir = str(PurePosixPath(href).parent)
        conv = HtmlToMarkdown(attachment_prefix=_prefix(src),
                              resolve_image=lambda s, d=chapter_dir: resolve_image(s, "" if d == "." else d))
        md = conv.convert(decode_text(z.read(href)))
        attachments.update(conv.ctx.attachments)
        if md.strip():
            chapters.append(md.strip())
    title = title_el.text if title_el is not None else src.stem
    md = f"# {title}\n\n" + "\n\n---\n\n".join(chapters)
    meta = {"author": creator.text if creator is not None else None, "language": lang.text if lang is not None else None,
            "chapters": len(chapters)}
    return ConversionResult(md, title=title, metadata=meta, attachments=attachments)


# ---------------------------------------------------------------------------- rtf
@register("rtf", ("rtf",), ("application/rtf", "text/rtf"))
def convert_rtf(src: Source) -> ConversionResult:
    raw = src.data.decode("latin-1")
    try:
        from striprtf.striprtf import rtf_to_text

        text = rtf_to_text(raw, errors="ignore")
    except ImportError:
        text = _strip_rtf(raw)
    return ConversionResult(_plain_to_md(text), title=src.stem)


def _strip_rtf(rtf: str) -> str:
    """Minimal RTF stripper used when striprtf is not installed."""
    rtf = re.sub(r"\\'([0-9a-f]{2})", lambda m: bytes.fromhex(m.group(1)).decode("cp1252", "replace"), rtf)
    rtf = re.sub(r"\\u(-?\d+)\??", lambda m: chr(int(m.group(1)) % 65536), rtf)
    rtf = re.sub(r"\{\\\*[^{}]*\}", "", rtf)
    rtf = re.sub(r"\{\\(fonttbl|colortbl|stylesheet|info)[^{}]*(\{[^{}]*\}[^{}]*)*\}", "", rtf)
    rtf = re.sub(r"\\(par|line)\b ?", "\n", rtf)
    rtf = re.sub(r"\\tab\b ?", "\t", rtf)
    rtf = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", rtf)
    return re.sub(r"[{}]", "", rtf)


def _plain_to_md(text: str) -> str:
    """Turn plain text into markdown: escape, detect headings (ALL CAPS / underlined), lists, paragraphs."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        ln = lines[i].rstrip()
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if ln.strip() and nxt and re.fullmatch(r"=+", nxt) and len(nxt) >= 3:
            out.append(mdutils.heading(ln, 1))
            i += 2
            continue
        if ln.strip() and nxt and re.fullmatch(r"-+", nxt) and len(nxt) >= 3:
            out.append(mdutils.heading(ln, 2))
            i += 2
            continue
        s = ln.strip()
        if re.match(r"^[•●▪◦‣\-*]\s+", s):
            out.append("- " + mdutils.escape(re.sub(r"^[•●▪◦‣\-*]\s+", "", s), line_start=False))
        elif re.match(r"^\d{1,3}[.)]\s+", s):
            num, rest = re.match(r"^(\d{1,3})[.)]\s+(.*)", s).groups()
            out.append(f"{num}. {mdutils.escape(rest, line_start=False)}")
        elif s and len(s) < 70 and s.isupper() and re.search(r"[A-Z]{3}", s) and not s.endswith("."):
            out.append(mdutils.heading(s.title(), 2))
        else:
            out.append(mdutils.escape(ln) if s else "")
        i += 1
    return "\n".join(out)


# ---------------------------------------------------------------------------- plain text & markdown
@register("markdown", ("md", "markdown", "mdown", "mkd", "mdx"), ("text/markdown",))
def convert_markdown(src: Source) -> ConversionResult:
    from ..vault.parser import split_frontmatter

    text = src.text()
    meta, body = split_frontmatter(text)
    title = meta.pop("title", None)
    if not title:
        m = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
        title = m.group(1).strip() if m else None
    body = re.sub(r"^(.+)\n=+\s*$", r"# \1", body, flags=re.MULTILINE)       # setext -> ATX
    body = re.sub(r"^([^\n-].*)\n-{3,}\s*$", r"## \1", body, flags=re.MULTILINE)
    body = re.sub(r"^(\s*)[*+](\s+)", r"\1-\2", body, flags=re.MULTILINE)    # unify bullets
    return ConversionResult(body, title=title, metadata=meta)


@register("text", ("txt", "text", "log", "nfo", "readme", "me"), ("text/plain",))
def convert_text(src: Source) -> ConversionResult:
    text = src.text()
    if src.ext == "log":
        return ConversionResult(mdutils.code_block(text, "log"), title=src.stem)
    return ConversionResult(_plain_to_md(text), title=src.stem)


@register("restructuredtext", ("rst", "rest"), ("text/x-rst",))
def convert_rst(src: Source) -> ConversionResult:
    text = src.text()
    lines = text.split("\n")
    out: list[str] = []
    adornments: list[str] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if ln.strip() and re.fullmatch(r"([=\-~^\"'`#*+:.])\1{2,}\s*", nxt) and len(nxt.strip()) >= len(ln.strip()) - 1:
            ch = nxt.strip()[0]
            if ch not in adornments:
                adornments.append(ch)
            out.append(mdutils.heading(ln.strip(), adornments.index(ch) + 1))
            i += 2
            continue
        m = re.match(r"^\.\. code(?:-block)?::\s*(\w*)", ln)
        if m:
            lang, block = m.group(1), []
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i].startswith((" ", "\t"))):
                block.append(lines[i][3:] if lines[i].startswith("   ") else lines[i].strip())
                i += 1
            out.append(mdutils.code_block("\n".join(block).strip("\n"), lang))
            continue
        m = re.match(r"^\.\. (note|warning|tip|important|caution|danger|hint)::\s*(.*)", ln, re.I)
        if m:
            kind, first, body = m.group(1).lower(), m.group(2), []
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i].startswith((" ", "\t"))):
                body.append(lines[i].strip())
                i += 1
            out.append(mdutils.blockquote(f"[!{kind}]\n" + "\n".join([first, *body]).strip()))
            continue
        ln = re.sub(r"``([^`]+)``", r"`\1`", ln)
        ln = re.sub(r"`([^`<]+?)\s*<([^>]+)>`_+", r"[\1](\2)", ln)
        ln = re.sub(r":(?:ref|doc|class|func|meth)?:`([^`]+)`", r"`\1`", ln)
        out.append(re.sub(r"^(\s*)[*+]\s", r"\1- ", ln))
        i += 1
    title = next((o[2:] for o in out if o.startswith("# ")), src.stem)
    return ConversionResult("\n".join(out), title=title)


@register("latex", ("tex", "latex"), ("application/x-tex",))
def convert_latex(src: Source) -> ConversionResult:
    t = src.text()
    title = re.search(r"\\title\{([^}]*)\}", t)
    m = re.search(r"\\begin\{document\}(.*?)\\end\{document\}", t, re.DOTALL)
    body = m.group(1) if m else t
    body = re.sub(r"(?<!\\)%.*", "", body)
    levels = {"part": 1, "chapter": 1, "section": 2, "subsection": 3, "subsubsection": 4, "paragraph": 5}
    body = re.sub(r"\\(part|chapter|section|subsection|subsubsection|paragraph)\*?\{([^}]*)\}",
                  lambda m: "\n" + "#" * levels[m.group(1)] + " " + m.group(2) + "\n", body)
    body = re.sub(r"\\begin\{(verbatim|lstlisting|minted)\}(?:\{(\w+)\})?(.*?)\\end\{\1\}",
                  lambda m: "\n" + mdutils.code_block(m.group(3).strip("\n"), m.group(2) or "") + "\n", body, flags=re.DOTALL)
    body = re.sub(r"\\begin\{(equation|align)\*?\}(.*?)\\end\{\1\*?\}", r"\n$$\2$$\n", body, flags=re.DOTALL)
    body = re.sub(r"\\textbf\{([^}]*)\}", r"**\1**", body)
    body = re.sub(r"\\(?:textit|emph)\{([^}]*)\}", r"*\1*", body)
    body = re.sub(r"\\texttt\{([^}]*)\}", r"`\1`", body)
    body = re.sub(r"\\underline\{([^}]*)\}", r"<u>\1</u>", body)
    body = re.sub(r"\\href\{([^}]*)\}\{([^}]*)\}", r"[\2](\1)", body)
    body = re.sub(r"\\url\{([^}]*)\}", r"<\1>", body)
    body = re.sub(r"\\footnote\{([^}]*)\}", r"^[\1]", body)
    body = re.sub(r"\\begin\{itemize\}|\\end\{itemize\}|\\begin\{enumerate\}|\\end\{enumerate\}", "", body)
    body = re.sub(r"^\s*\\item\s*", "- ", body, flags=re.MULTILINE)
    body = re.sub(r"\\(maketitle|tableofcontents|newpage|clearpage|centering|noindent)\b", "", body)
    body = re.sub(r"\\begin\{[^}]*\}|\\end\{[^}]*\}", "", body)
    body = re.sub(r"\\\\", "  \n", body)
    return ConversionResult(body, title=title.group(1) if title else src.stem)


@register("org", ("org",), ("text/org",))
def convert_org(src: Source) -> ConversionResult:
    out, in_src = [], False
    for ln in src.text().split("\n"):
        m = re.match(r"^#\+begin_src\s*(\w*)", ln, re.I)
        if m:
            out.append(f"```{m.group(1)}")
            in_src = True
            continue
        if re.match(r"^#\+end_src", ln, re.I):
            out.append("```")
            in_src = False
            continue
        if in_src:
            out.append(ln)
            continue
        m = re.match(r"^(\*+)\s+(?:(TODO|DONE)\s+)?(.*)", ln)
        if m:
            prefix = "[x] " if m.group(2) == "DONE" else "[ ] " if m.group(2) == "TODO" else ""
            out.append(f"{'#' * min(len(m.group(1)), 6)} {prefix}{m.group(3)}")
            continue
        if re.match(r"^#\+title:", ln, re.I):
            out.append(f"# {ln.split(':', 1)[1].strip()}")
            continue
        if ln.startswith("#+"):
            continue
        ln = re.sub(r"\[\[([^\]]+)\]\[([^\]]+)\]\]", r"[\2](\1)", ln)
        ln = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"**\1**", ln)
        ln = re.sub(r"(?<!\w)/([^/\n]+)/(?!\w)", r"*\1*", ln)
        ln = re.sub(r"(?<!\w)=([^=\n]+)=(?!\w)", r"`\1`", ln)
        ln = re.sub(r"(?<!\w)\+([^+\n]+)\+(?!\w)", r"~~\1~~", ln)
        out.append(ln)
    return ConversionResult("\n".join(out), title=src.stem)


# ---------------------------------------------------------------------------- source code
CODE_LANGS = {
    "py": "python", "pyw": "python", "js": "javascript", "mjs": "javascript", "cjs": "javascript", "jsx": "jsx",
    "ts": "typescript", "tsx": "tsx", "java": "java", "kt": "kotlin", "kts": "kotlin", "scala": "scala",
    "c": "c", "h": "c", "cpp": "cpp", "cc": "cpp", "cxx": "cpp", "hpp": "cpp", "cs": "csharp", "go": "go",
    "rs": "rust", "rb": "ruby", "php": "php", "swift": "swift", "m": "objectivec", "r": "r", "jl": "julia",
    "lua": "lua", "pl": "perl", "sh": "bash", "bash": "bash", "zsh": "bash", "fish": "fish", "ps1": "powershell",
    "bat": "batch", "cmd": "batch", "sql": "sql", "css": "css", "scss": "scss", "sass": "sass", "less": "less",
    "vue": "vue", "svelte": "svelte", "dart": "dart", "ex": "elixir", "exs": "elixir", "erl": "erlang",
    "hs": "haskell", "clj": "clojure", "fs": "fsharp", "vb": "vbnet", "groovy": "groovy", "gradle": "groovy",
    "tf": "hcl", "hcl": "hcl", "dockerfile": "dockerfile", "makefile": "makefile", "cmake": "cmake",
    "proto": "protobuf", "graphql": "graphql", "gql": "graphql", "ini": "ini", "cfg": "ini", "conf": "ini",
    "env": "bash", "properties": "properties", "diff": "diff", "patch": "diff", "asm": "asm", "s": "asm",
    "sol": "solidity", "zig": "zig", "nim": "nim", "v": "verilog", "vhd": "vhdl", "mermaid": "mermaid", "mmd": "mermaid",
}


@register("source-code", tuple(CODE_LANGS))
def convert_code(src: Source) -> ConversionResult:
    lang = CODE_LANGS.get(src.ext, src.ext)
    text = src.text()
    if lang == "mermaid":
        return ConversionResult(f"# {src.name}\n\n" + mdutils.code_block(text, "mermaid"), title=src.name)
    doc = ""
    if lang == "python":
        m = re.match(r'\s*(?:#.*\n)*\s*("""|\'\'\')(.*?)\1', text, re.DOTALL)
        doc = m.group(2).strip() if m else ""
    lines = text.count("\n") + 1
    md = f"# {src.name}\n\n" + (f"{doc}\n\n" if doc else "") + f"*{lang} · {lines} lines*\n\n" + mdutils.code_block(text, lang)
    return ConversionResult(md, title=src.name, metadata={"language": lang, "lines": lines})


# ---------------------------------------------------------------------------- structured data
def _data_to_md(data: Any, level: int = 2, key: str | None = None) -> str:
    """Render arbitrary JSON-like data as readable markdown (tables for record lists)."""
    if isinstance(data, dict):
        scalars = {k: v for k, v in data.items() if not isinstance(v, (dict, list))}
        nested = {k: v for k, v in data.items() if isinstance(v, (dict, list))}
        parts = []
        if scalars:
            parts.append(mdutils.table([["Key", "Value"], *[[k, _scalar(v)] for k, v in scalars.items()]]))
        for k, v in nested.items():
            parts.append(mdutils.heading(str(k), min(level, 6)))
            parts.append(_data_to_md(v, level + 1, k))
        return "\n\n".join(p for p in parts if p)
    if isinstance(data, list):
        if not data:
            return "*(empty list)*"
        if all(isinstance(x, dict) for x in data):
            cols: list[str] = []
            for x in data:
                for k in x:
                    if k not in cols:
                        cols.append(k)
            if len(cols) <= 12 and all(not isinstance(v, (dict, list)) or len(json.dumps(v)) < 80 for x in data for v in x.values()):
                return mdutils.table([cols, *[[_scalar(x.get(c)) for c in cols] for x in data]])
            return "\n\n".join(f"{mdutils.heading(f'{key or 'Item'} {i}', min(level, 6))}\n\n{_data_to_md(x, level + 1)}"
                               for i, x in enumerate(data, 1))
        if all(not isinstance(x, (dict, list)) for x in data):
            return "\n".join(f"- {_scalar(x)}" for x in data)
        return "\n".join(f"- {_scalar(x) if not isinstance(x, (dict, list)) else json.dumps(x, ensure_ascii=False)}" for x in data)
    return _scalar(data)


def _scalar(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return mdutils.inline_code(json.dumps(v, ensure_ascii=False))
    return mdutils.escape(str(v), line_start=False)


def _structured(src: Source, data: Any, lang: str) -> ConversionResult:
    raw = src.text()
    title = None
    if isinstance(data, dict):
        title = next((str(data[k]) for k in ("title", "name") if isinstance(data.get(k), str)), None)
    md = f"# {title or src.name}\n\n{_data_to_md(data)}\n\n## Source\n\n" + mdutils.code_block(raw[:20000], lang)
    return ConversionResult(md, title=title or src.stem, metadata={"format": lang})


@register("json", ("json", "jsonl", "ndjson", "geojson", "json5"), ("application/json",))
def convert_json(src: Source) -> ConversionResult:
    text = src.text()
    if src.ext in ("jsonl", "ndjson"):
        data = [json.loads(ln) for ln in text.splitlines() if ln.strip()]
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ConversionError(f"invalid JSON: {e}") from e
    return _structured(src, data, "json")


@register("yaml", ("yaml", "yml"), ("application/yaml", "text/yaml"))
def convert_yaml(src: Source) -> ConversionResult:
    import yaml

    docs = list(yaml.safe_load_all(src.text()))
    return _structured(src, docs[0] if len(docs) == 1 else docs, "yaml")


@register("toml", ("toml",), ("application/toml",))
def convert_toml(src: Source) -> ConversionResult:
    import tomllib

    return _structured(src, tomllib.loads(src.text()), "toml")


@register("xml", ("xml", "rss", "atom", "opml", "plist", "xsd", "wsdl", "kml", "gpx"),
          ("application/xml", "text/xml", "application/rss+xml", "application/atom+xml"), requires=("lxml",))
def convert_xml(src: Source) -> ConversionResult:
    from lxml import etree

    root = etree.fromstring(src.data, parser=etree.XMLParser(recover=True, resolve_entities=False, no_network=True))
    tag = etree.QName(root).localname
    if tag in ("rss", "feed"):
        return _feed(src, root)
    if tag == "opml":
        def outline(el, depth=0):
            lines = []
            for o in el.findall("outline"):
                text = o.get("text") or o.get("title") or ""
                url = o.get("htmlUrl") or o.get("xmlUrl")
                lines.append(f"{'  ' * depth}- {mdutils.link(text, url) if url else text}")
                lines.extend(outline(o, depth + 1))
            return lines
        body = root.find("body")
        return ConversionResult("\n".join(outline(body)) if body is not None else "", title=src.stem)

    def to_obj(el):
        children = list(el)
        attrs = {f"@{etree.QName(k).localname}": v for k, v in el.attrib.items()}
        if not children:
            text = (el.text or "").strip()
            return {**attrs, "#text": text} if attrs and text else attrs or text
        obj: dict[str, Any] = dict(attrs)
        for c in children:
            if not isinstance(c.tag, str):
                continue
            k = etree.QName(c).localname
            v = to_obj(c)
            if k in obj:
                if not isinstance(obj[k], list):
                    obj[k] = [obj[k]]
                obj[k].append(v)
            else:
                obj[k] = v
        return obj

    return _structured(src, {tag: to_obj(root)}, "xml")


def _feed(src: Source, root) -> ConversionResult:
    from lxml import etree

    title = root.findtext(".//{*}title") or src.stem
    out = [f"# {title}"]
    items = root.findall(".//item") or root.findall(".//{*}entry")
    for it in items:
        t = it.findtext("{*}title") or it.findtext("title") or "(untitled)"
        link_el = it.find("{*}link")
        link = it.findtext("link") or (link_el.get("href") if link_el is not None else "")
        date = it.findtext("pubDate") or it.findtext("{*}updated") or it.findtext("{*}published") or ""
        desc = it.findtext("description") or it.findtext("{*}summary") or it.findtext("{*}content") or ""
        out.append(f"## {mdutils.link(t, link) if link else t}")
        if date:
            out.append(f"*{date}*")
        if desc:
            out.append(HtmlToMarkdown().convert(desc) if "<" in desc else mdutils.escape(desc))
    _ = etree
    return ConversionResult("\n\n".join(out), title=title, metadata={"items": len(items)})


@register("csv", ("csv", "tsv", "tab", "psv"), ("text/csv", "text/tab-separated-values"))
def convert_csv(src: Source) -> ConversionResult:
    text = src.text()
    if src.ext in ("tsv", "tab"):
        dialect: Any = csv.excel_tab
    else:
        try:
            dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    align = []
    if len(rows) > 1:
        for j in range(len(rows[0])):
            col = [r[j] for r in rows[1:] if j < len(r) and r[j].strip()]
            align.append("right" if col and all(re.fullmatch(r"-?[\d.,]+%?", c.strip()) for c in col) else "")
    md = f"# {src.stem}\n\n{mdutils.table(rows, align=align)}" if rows else ""
    return ConversionResult(md, title=src.stem, metadata={"rows": max(len(rows) - 1, 0),
                                                          "columns": len(rows[0]) if rows else 0})


# ---------------------------------------------------------------------------- notebooks
@register("jupyter", ("ipynb",), ("application/x-ipynb+json",))
def convert_ipynb(src: Source) -> ConversionResult:
    nb = json.loads(src.text())
    lang = (nb.get("metadata", {}).get("kernelspec", {}) or {}).get("language") or \
        (nb.get("metadata", {}).get("language_info", {}) or {}).get("name") or "python"
    out: list[str] = []
    attachments: dict[str, bytes] = {}
    import base64

    for i, cell in enumerate(nb.get("cells", [])):
        source = "".join(cell.get("source", [])) if isinstance(cell.get("source"), list) else cell.get("source", "")
        ctype = cell.get("cell_type")
        if ctype == "markdown":
            out.append(source)
        elif ctype == "code":
            out.append(mdutils.code_block(source, lang))
            for o in cell.get("outputs", []):
                data = o.get("data", {})
                if "image/png" in data:
                    name = f"{_prefix(src)}-cell{i}.png"
                    attachments[name] = base64.b64decode("".join(data["image/png"]) if isinstance(data["image/png"], list) else data["image/png"])
                    out.append(f"![[{name}]]")
                elif "text/markdown" in data:
                    out.append("".join(data["text/markdown"]))
                elif "text/plain" in data or "text" in o:
                    txt = "".join(data.get("text/plain") or o.get("text") or [])
                    if txt.strip():
                        out.append(mdutils.code_block(txt, "text"))
                elif o.get("output_type") == "error":
                    out.append(mdutils.code_block("\n".join(o.get("traceback", [])), "text"))
        elif ctype == "raw":
            out.append(mdutils.code_block(source))
    title = next((ln[2:].strip() for c in out for ln in c.split("\n") if ln.startswith("# ")), src.stem)
    return ConversionResult("\n\n".join(out), title=title, attachments=attachments, metadata={"language": lang})


# ---------------------------------------------------------------------------- email
@register("email", ("eml", "mbox", "emlx"), ("message/rfc822",))
def convert_email(src: Source) -> ConversionResult:
    if src.ext == "mbox":
        import mailbox
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".mbox") as tmp:
            tmp.write(src.data)
            tmp.flush()
            msgs = [email.message_from_bytes(m.as_bytes(), policy=email.policy.default) for m in mailbox.mbox(tmp.name)]
    else:
        data = src.data
        if src.ext == "emlx":
            data = data.split(b"\n", 1)[1] if b"\n" in data else data
        msgs = [email.message_from_bytes(data, policy=email.policy.default)]
    parts, attachments = [], {}
    for msg in msgs:
        md, att = _email_md(msg, src)
        parts.append(md)
        attachments.update(att)
    first = msgs[0] if msgs else None
    title = str(first["subject"]) if first is not None and first["subject"] else src.stem
    meta = {"from": str(first["from"]) if first is not None else None,
            "date": str(first["date"]) if first is not None and first["date"] else None, "messages": len(msgs)}
    return ConversionResult("\n\n---\n\n".join(parts), title=title, metadata=meta, attachments=attachments)


def _email_md(msg, src: Source) -> tuple[str, dict[str, bytes]]:
    rows = [["Field", "Value"]] + [[h, str(msg[h])] for h in ("From", "To", "Cc", "Date", "Subject") if msg[h]]
    body_part = msg.get_body(preferencelist=("html", "plain"))
    body = ""
    if body_part is not None:
        content = body_part.get_content()
        body = HtmlToMarkdown().convert(content) if body_part.get_content_type() == "text/html" else _plain_to_md(content)
    attachments: dict[str, bytes] = {}
    att_lines = []
    for part in msg.iter_attachments():
        fname = part.get_filename() or "attachment.bin"
        payload = part.get_payload(decode=True) or b""
        name = f"{_prefix(src)}-{Path(fname).name}"
        attachments[name] = payload
        att_lines.append(f"- [[{name}]] ({len(payload)} bytes)")
    md = f"## {msg['subject'] or '(no subject)'}\n\n{mdutils.table(rows)}\n\n{body}"
    if att_lines:
        md += "\n\n### Attachments\n\n" + "\n".join(att_lines)
    return md, attachments


@register("outlook-msg", ("msg",), ("application/vnd.ms-outlook",), requires=("extract_msg",))
def convert_msg(src: Source) -> ConversionResult:
    import extract_msg  # type: ignore

    m = extract_msg.Message(io.BytesIO(src.data))
    rows = [["Field", "Value"], ["From", m.sender or ""], ["To", m.to or ""], ["Date", str(m.date or "")]]
    body = HtmlToMarkdown().convert(m.htmlBody.decode("utf-8", "replace")) if m.htmlBody else _plain_to_md(m.body or "")
    return ConversionResult(f"## {m.subject}\n\n{mdutils.table(rows)}\n\n{body}", title=m.subject or src.stem)


# ---------------------------------------------------------------------------- subtitles / calendars / contacts
@register("subtitles", ("srt", "vtt", "sbv"), ("text/vtt", "application/x-subrip"))
def convert_subtitles(src: Source) -> ConversionResult:
    blocks = re.split(r"\n\s*\n", src.text().replace("\r\n", "\n"))
    out = []
    for b in blocks:
        lines = [ln for ln in b.strip().split("\n") if ln.strip() and ln.strip() != "WEBVTT"]
        ts = next((ln for ln in lines if "-->" in ln), None)
        text = " ".join(ln for ln in lines if ln is not ts and not ln.strip().isdigit())
        text = re.sub(r"<[^>]+>", "", text)
        if text:
            start = ts.split("-->")[0].strip().split(".")[0].split(",")[0] if ts else ""
            out.append(f"**[{start}]** {mdutils.escape(text, line_start=False)}" if start else text)
    return ConversionResult(f"# {src.stem}\n\n" + "\n\n".join(out), title=src.stem)


def _unfold_ical(text: str) -> list[str]:
    return re.sub(r"\r?\n[ \t]", "", text).splitlines()


@register("icalendar", ("ics", "ical", "ifb"), ("text/calendar",))
def convert_ics(src: Source) -> ConversionResult:
    events, cur = [], None
    for ln in _unfold_ical(src.text()):
        if ln == "BEGIN:VEVENT":
            cur = {}
        elif ln == "END:VEVENT" and cur is not None:
            events.append(cur)
            cur = None
        elif cur is not None and ":" in ln:
            k, v = ln.split(":", 1)
            cur[k.split(";")[0]] = v.replace("\\n", "\n").replace("\\,", ",")
    rows = [["Start", "End", "Summary", "Location"]] + [[e.get("DTSTART", ""), e.get("DTEND", ""), e.get("SUMMARY", ""),
                                                        e.get("LOCATION", "")] for e in events]
    details = "\n\n".join(f"### {e.get('SUMMARY', 'Event')}\n\n{mdutils.escape(e.get('DESCRIPTION', ''))}"
                          for e in events if e.get("DESCRIPTION"))
    return ConversionResult(f"# {src.stem}\n\n{mdutils.table(rows)}\n\n{details}", title=src.stem,
                            metadata={"events": len(events)})


@register("vcard", ("vcf", "vcard"), ("text/vcard",))
def convert_vcf(src: Source) -> ConversionResult:
    cards, cur = [], None
    for ln in _unfold_ical(src.text()):
        if ln.upper() == "BEGIN:VCARD":
            cur = {}
        elif ln.upper() == "END:VCARD" and cur is not None:
            cards.append(cur)
            cur = None
        elif cur is not None and ":" in ln:
            k, v = ln.split(":", 1)
            cur.setdefault(k.split(";")[0].upper(), v)
    rows = [["Name", "Email", "Phone", "Organization"]] + [[c.get("FN", ""), c.get("EMAIL", ""), c.get("TEL", ""),
                                                           c.get("ORG", "").replace(";", " ")] for c in cards]
    return ConversionResult(f"# {src.stem}\n\n{mdutils.table(rows)}", title=src.stem, metadata={"contacts": len(cards)})


# ---------------------------------------------------------------------------- images / media
IMAGE_EXT = ("png", "jpg", "jpeg", "gif", "bmp", "tif", "tiff", "webp", "svg", "heic", "ico")


@register("image", IMAGE_EXT, ("image/*",))
def convert_image(src: Source) -> ConversionResult:
    name = f"{_prefix(src)}.{src.ext}"
    meta: dict[str, Any] = {"bytes": len(src.data)}
    text = ""
    warnings: list[str] = []
    if src.ext == "svg":
        texts = re.findall(r"<(?:text|title|desc)[^>]*>([^<]+)<", src.text())
        text = "\n".join(t.strip() for t in texts if t.strip())
    else:
        try:
            from PIL import Image

            img = Image.open(io.BytesIO(src.data))
            meta.update({"width": img.width, "height": img.height, "mode": img.mode})
            exif = img.getexif() if hasattr(img, "getexif") else {}
            from PIL.ExifTags import TAGS

            for k, v in (exif or {}).items():
                tag = TAGS.get(k, k)
                if tag in ("DateTime", "Make", "Model", "Artist", "ImageDescription") and isinstance(v, str):
                    meta[str(tag).lower()] = v.strip("\x00 ")
            try:
                import pytesseract

                text = pytesseract.image_to_string(img).strip()
            except Exception:
                warnings.append("OCR unavailable (pip install pytesseract + tesseract binary)")
        except ImportError:
            warnings.append("Pillow not installed: image metadata/OCR skipped")
    md = f"# {src.stem}\n\n![[{name}]]"
    if text:
        md += "\n\n## Extracted text\n\n" + _plain_to_md(text)
    return ConversionResult(md, title=src.stem, metadata=meta, attachments={name: src.data}, warnings=warnings)


MEDIA_EXT = ("mp3", "wav", "ogg", "flac", "m4a", "aac", "mp4", "mov", "mkv", "webm", "avi")


@register("media", MEDIA_EXT, ("audio/*", "video/*"))
def convert_media(src: Source) -> ConversionResult:
    name = f"{_prefix(src)}.{src.ext}"
    mime = mimetypes.guess_type(src.name)[0] or "application/octet-stream"
    md = f"# {src.stem}\n\n![[{name}]]\n\n| Property | Value |\n| --- | --- |\n| Type | {mime} |\n| Size | {len(src.data)} bytes |"
    return ConversionResult(md, title=src.stem, attachments={name: src.data}, metadata={"mime": mime},
                            warnings=["Audio/video transcription is not built in: attach a transcript (.srt/.vtt) "
                                      "or call a speech-to-text MCP server"])


# ---------------------------------------------------------------------------- archives
@register("zip-archive", ("zip",), ("application/zip",))
def convert_zip(src: Source) -> ConversionResult:
    z = zipfile.ZipFile(io.BytesIO(src.data))
    sections, attachments, warnings = [f"# {src.stem}"], {}, []
    listing = [["File", "Size"]]
    for info in z.infolist():
        if info.is_dir() or info.filename.startswith(("__MACOSX", ".")) or "/." in info.filename:
            continue
        listing.append([info.filename, str(info.file_size)])
        if info.file_size > 50 * 1024 * 1024:
            warnings.append(f"skipped large member {info.filename}")
            continue
        inner = Source(z.read(info), PurePosixPath(info.filename).name, attachment_prefix=f"{_prefix(src)}-{Path(info.filename).stem}")
        try:
            res = convert(inner)
        except ConversionError as e:
            warnings.append(f"{info.filename}: {e}")
            continue
        sections.append(f"## {info.filename}\n\n" + re.sub(r"^(#{1,5}) ", r"#\1 ", res.markdown, flags=re.MULTILINE))
        attachments.update(res.attachments)
    sections.insert(1, "## Contents\n\n" + mdutils.table(listing))
    return ConversionResult("\n\n".join(sections), title=src.stem, attachments=attachments, warnings=warnings)



