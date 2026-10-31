"""PDF -> Markdown with layout analysis.

* headings inferred from font-size ranking relative to the body text size
* bold / italic / monospace runs from font names
* tables detected with pdfplumber and rendered as GFM tables
* bullet / numbered lists, paragraph re-flow and de-hyphenation
* repeated page headers/footers removed
* OCR fallback (pytesseract + pypdfium2) for scanned pages
"""

from __future__ import annotations

import io
import re
from collections import Counter
from statistics import median
from typing import Any

from . import mdutils
from .base import ConversionResult, Source, register

BULLET_RE = re.compile(r"^([•●○◦▪▫■□‣⁃∙·\-–—*➢➤►▶✓✔])\s+")
NUMBERED_RE = re.compile(r"^(\(?\d{1,3}[.)]|[a-zA-Z][.)]|[ivxlcdm]{1,5}[.)])\s+")


def _font_flags(fontname: str) -> tuple[bool, bool, bool]:
    f = (fontname or "").lower()
    bold = any(k in f for k in ("bold", "black", "heavy", "semibold", ",b"))
    italic = any(k in f for k in ("italic", "oblique", ",i"))
    mono = any(k in f for k in ("courier", "mono", "consolas", "menlo", "code"))
    return bold, italic, mono


class _Line:
    __slots__ = ("text", "top", "bottom", "x0", "x1", "size", "bold", "italic", "mono", "page")

    def __init__(self, words: list[dict[str, Any]], page: int) -> None:
        words.sort(key=lambda w: w["x0"])
        self.page = page
        self.top = min(w["top"] for w in words)
        self.bottom = max(w["bottom"] for w in words)
        self.x0 = min(w["x0"] for w in words)
        self.x1 = max(w["x1"] for w in words)
        self.size = round(median(w.get("size", 10) for w in words), 1)
        flags = [_font_flags(w.get("fontname", "")) for w in words]
        self.bold = all(f[0] for f in flags)
        self.italic = all(f[1] for f in flags)
        self.mono = all(f[2] for f in flags)
        # inline formatting for partially bold lines; spaces only where there is a real gap
        parts: list[str] = []
        prev_fmt = None
        buf = ""
        prev_x1 = None
        for wd, fl in zip(words, flags):
            fmt = (fl[0] and not self.bold, fl[1] and not self.italic)
            gap = "" if prev_x1 is not None and wd["x0"] - prev_x1 < 0.8 else " "
            if fmt != prev_fmt and buf:
                parts.append(self._fmt(buf, prev_fmt))
                parts.append(gap if prev_x1 is not None else "")
                buf = ""
            elif buf:
                buf += gap
            buf += wd["text"] if self.mono else mdutils.escape(wd["text"], line_start=False)
            prev_fmt = fmt
            prev_x1 = wd["x1"]
        if buf:
            parts.append(self._fmt(buf, prev_fmt))
        self.text = "".join(parts).strip()

    @staticmethod
    def _fmt(text: str, fmt: tuple[bool, bool] | None) -> str:
        if not fmt:
            return text
        if fmt[0] and fmt[1]:
            return f"***{text}***"
        if fmt[0]:
            return f"**{text}**"
        if fmt[1]:
            return f"*{text}*"
        return text

    @property
    def plain(self) -> str:
        return re.sub(r"[*\\]", "", self.text)


def _group_lines(words: list[dict[str, Any]], page: int, tol: float = 3.0) -> list[_Line]:
    words = sorted(words, key=lambda w: (round(w["top"]), w["x0"]))
    lines: list[list[dict[str, Any]]] = []
    for wd in words:
        if lines and abs(lines[-1][0]["top"] - wd["top"]) <= tol:
            lines[-1].append(wd)
        else:
            lines.append([wd])
    return [_Line(ln, page) for ln in lines]


def _inside(word: dict[str, Any], bbox: tuple[float, float, float, float]) -> bool:
    x0, top, x1, bottom = bbox
    cx, cy = (word["x0"] + word["x1"]) / 2, (word["top"] + word["bottom"]) / 2
    return x0 <= cx <= x1 and top <= cy <= bottom


def _ocr_page(data: bytes, index: int) -> str:
    try:
        import pypdfium2 as pdfium
        import pytesseract
    except ImportError:
        return ""
    pdf = pdfium.PdfDocument(data)
    img = pdf[index].render(scale=2).to_pil()
    return pytesseract.image_to_string(img)


@register("pdf", ("pdf",), ("application/pdf",), requires=("pdfplumber",))
def convert_pdf(src: Source) -> ConversionResult:
    import pdfplumber

    warnings: list[str] = []
    page_items: list[list[tuple[float, str, Any]]] = []  # per page: (top, kind, payload)
    all_lines: list[_Line] = []
    with pdfplumber.open(io.BytesIO(src.data)) as pdf:
        meta = {k.lower(): v for k, v in (pdf.metadata or {}).items() if isinstance(v, (str, int, float))}
        n_pages = len(pdf.pages)
        for pno, page in enumerate(pdf.pages):
            items: list[tuple[float, str, Any]] = []
            try:
                tables = page.find_tables()
            except Exception:
                tables = []
            bboxes = [t.bbox for t in tables]
            for t in tables:
                rows = t.extract()
                rows = [[(c or "").replace("\n", " ").strip() for c in r] for r in rows if r and any(c for c in r)]
                if rows:
                    items.append((t.bbox[1], "table", rows))
            words = page.extract_words(extra_attrs=["size", "fontname"], keep_blank_chars=False, use_text_flow=True)
            words = [wd for wd in words if not any(_inside(wd, b) for b in bboxes)]
            if not words and not tables:
                text = _ocr_page(src.data, pno)
                if text.strip():
                    warnings.append(f"page {pno + 1}: OCR used")
                    items.append((0, "ocr", text))
                elif page.images:
                    warnings.append(f"page {pno + 1}: image-only page (install pytesseract for OCR)")
            lines = _group_lines(words, pno) if words else []
            for ln in lines:
                items.append((ln.top, "line", ln))
                all_lines.append(ln)
            items.sort(key=lambda it: it[0])
            page_items.append(items)

    if not all_lines and not any(page_items):
        return ConversionResult("", title=meta.get("title") or src.stem, metadata=meta,
                                warnings=warnings + ["no extractable text"])

    # --- header/footer detection: identical text near top/bottom on >= 50% of pages
    edge_counter: Counter[str] = Counter()
    for items in page_items:
        lines = [p for _, k, p in items if k == "line"]
        for ln in lines[:2] + lines[-2:]:
            edge_counter[re.sub(r"\d+", "#", ln.plain.strip())] += 1
    repeated = {t for t, c in edge_counter.items() if n_pages >= 3 and c >= max(2, n_pages * 0.5)}

    # --- heading levels from font sizes
    sizes = Counter(ln.size for ln in all_lines for _ in range(max(1, len(ln.plain))))
    body = sizes.most_common(1)[0][0] if sizes else 10
    heading_sizes = sorted({ln.size for ln in all_lines if ln.size >= body * 1.15 and len(ln.plain) < 150}, reverse=True)
    level_of = {s: min(i + 1, 6) for i, s in enumerate(heading_sizes[:6])}
    for s in heading_sizes[6:]:
        level_of[s] = 6

    blocks: list[str] = []
    para: list[str] = []
    list_buf: list[str] = []
    code_buf: list[str] = []
    prev: _Line | None = None

    def flush_para() -> None:
        if para:
            text = ""
            for piece in para:
                if text.endswith("-") and piece[:1].islower():
                    text = text[:-1] + piece
                else:
                    text = f"{text} {piece}" if text else piece
            blocks.append(text.strip())
            para.clear()

    def flush_list() -> None:
        if list_buf:
            blocks.append("\n".join(list_buf))
            list_buf.clear()

    def flush_code() -> None:
        if code_buf:
            blocks.append(mdutils.code_block("\n".join(code_buf)))
            code_buf.clear()

    def flush_all() -> None:
        flush_para()
        flush_list()
        flush_code()

    list_base = 0.0
    left_margin = Counter(round(ln.x0) for ln in all_lines).most_common(1)[0][0] if all_lines else 0
    for items in page_items:
        for _, kind, payload in items:
            if kind == "table":
                flush_all()
                blocks.append(mdutils.table(payload))
                prev = None
                continue
            if kind == "ocr":
                flush_all()
                blocks.extend(p.strip() for p in re.split(r"\n\s*\n", payload) if p.strip())
                continue
            ln: _Line = payload
            if re.sub(r"\d+", "#", ln.plain.strip()) in repeated or re.fullmatch(r"\s*(page\s*)?\d+(\s*/\s*\d+)?\s*", ln.plain, re.I):
                continue
            if ln.mono:
                flush_para()
                flush_list()
                indent = " " * max(0, int((ln.x0 - left_margin) / 5))
                code_buf.append(indent + ln.text)
                prev = ln
                continue
            flush_code()
            level = level_of.get(ln.size)
            if level is None and ln.bold and len(ln.plain) < 90 and not ln.plain.endswith((".", ":", ",")) \
                    and (prev is None or ln.top - prev.bottom > ln.size * 0.6 or prev.page != ln.page):
                level = min(len(heading_sizes) + 1, 6) if heading_sizes else 2
            if level:
                flush_all()
                title = ln.plain.strip()
                if blocks and blocks[-1].startswith("#" * level + " ") and prev is not None and prev.size == ln.size \
                        and prev.page == ln.page and ln.top - prev.bottom < ln.size:
                    blocks[-1] += " " + title  # multi-line heading
                else:
                    blocks.append(mdutils.heading(title, level))
                prev = ln
                continue
            m_b = BULLET_RE.match(ln.plain)
            m_n = NUMBERED_RE.match(ln.plain)
            if m_b or m_n:
                flush_para()
                if not list_buf:
                    list_base = ln.x0
                indent_level = max(0, int((ln.x0 - list_base + 4) // 18))
                if m_b:
                    text = re.sub(r"^\\?[•●○◦▪▫■□‣⁃∙·\-–—*➢➤►▶✓✔]\s+", "", ln.text)
                    list_buf.append(f"{'  ' * indent_level}- {text.strip()}")
                else:
                    num = m_n.group(1).strip("()").rstrip(".)")
                    text = re.sub(r"^\(?[\w]{1,5}\\?[.)]\s+", "", ln.text)
                    marker = f"{num}." if num.isdigit() else "-"
                    list_buf.append(f"{'   ' * indent_level}{marker} {text.strip()}")
                prev = ln
                continue
            if list_buf and prev is not None and ln.x0 > left_margin + 5 and ln.top - prev.bottom < ln.size:
                list_buf[-1] += " " + ln.text  # continuation of a list item
                prev = ln
                continue
            flush_list()
            new_para = (prev is None or prev.page != ln.page and ln.text[:1].isupper() and para and para[-1].endswith(".")
                        or (prev.page == ln.page and ln.top - prev.bottom > max(ln.size, prev.size) * 0.8))
            if new_para:
                flush_para()
            para.append(ln.text)
            prev = ln
    flush_all()

    title = meta.get("title") or next((b.lstrip("# ") for b in blocks if b.startswith("# ")), None) or src.stem
    meta["pages"] = n_pages
    return ConversionResult("\n\n".join(blocks), title=title, metadata=meta, warnings=warnings)


@register("pdf-basic", ("pdf",), ("application/pdf",), requires=("pypdf",))
def convert_pdf_basic(src: Source) -> ConversionResult:
    """Fallback text-only PDF extraction with pypdf (used when pdfplumber is missing)."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(src.data))
    pages = [p.extract_text() or "" for p in reader.pages]
    md = "\n\n".join(mdutils.escape(p.strip()) for p in pages if p.strip())
    title = (reader.metadata.title if reader.metadata else None) or src.stem
    return ConversionResult(md, title=title, metadata={"pages": len(pages)})
