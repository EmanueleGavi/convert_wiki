"""Office documents: DOCX, PPTX, XLSX and OpenDocument (ODT/ODS/ODP)."""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from typing import Any

from . import mdutils
from .base import ConversionResult, Source, register

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
MONO_FONTS = ("courier", "consolas", "mono", "menlo", "monaco", "source code", "fira code", "lucida console")


def w(tag: str) -> str:
    return f"{{{W_NS}}}{tag}"


# =========================================================================== DOCX
@dataclass(frozen=True)
class RunFmt:
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    code: bool = False
    sup: bool = False
    sub: bool = False
    highlight: bool = False


def _on(el) -> bool:
    if el is None:
        return False
    val = el.get(w("val"))
    return val not in ("0", "false", "none", "off")


def _apply_fmt(text: str, f: RunFmt) -> str:
    if not text:
        return text
    if f.code:
        return mdutils.inline_code(text.replace("\\", "")) if text.strip() else text
    if f.sup:
        text = f"<sup>{text}</sup>"
    if f.sub:
        text = f"<sub>{text}</sub>"
    if f.underline:
        text = f"<u>{text}</u>" if text.strip() else text
    if f.highlight:
        text = mdutils.wrap(text, "==")
    if f.strike:
        text = mdutils.strike(text)
    if f.bold and f.italic:
        text = mdutils.wrap(text, "***")
    elif f.bold:
        text = mdutils.bold(text)
    elif f.italic:
        text = mdutils.italic(text)
    return text


class DocxConverter:
    def __init__(self, src: Source) -> None:
        import docx  # python-docx

        self.src = src
        self.doc = docx.Document(io.BytesIO(src.data))
        self.part = self.doc.part
        self.attachments: dict[str, bytes] = {}
        self.footnotes: dict[str, str] = {}
        self.footnote_order: list[str] = []
        self.num_formats = self._numbering_formats()
        self.list_counters: dict[tuple[str, int], int] = {}
        self.warnings: list[str] = []
        self._load_footnotes()

    # ---- helpers ----------------------------------------------------------
    def _numbering_formats(self) -> dict[tuple[str, int], str]:
        """Map (numId, ilvl) -> numFmt ('bullet', 'decimal', ...)."""
        out: dict[tuple[str, int], str] = {}
        try:
            numbering = self.part.numbering_part.element
        except Exception:
            return out
        abstract: dict[str, dict[int, str]] = {}
        for an in numbering.findall(w("abstractNum")):
            levels = {}
            for lvl in an.findall(w("lvl")):
                fmt = lvl.find(w("numFmt"))
                levels[int(lvl.get(w("ilvl"), 0))] = fmt.get(w("val")) if fmt is not None else "bullet"
            abstract[an.get(w("abstractNumId"))] = levels
        for num in numbering.findall(w("num")):
            ref = num.find(w("abstractNumId"))
            if ref is None:
                continue
            for lvl, fmt in abstract.get(ref.get(w("val")), {}).items():
                out[(num.get(w("numId")), lvl)] = fmt
        return out

    def _load_footnotes(self) -> None:
        for rel in self.part.rels.values():
            if rel.reltype.endswith("/footnotes") or rel.reltype.endswith("/endnotes"):
                from lxml import etree

                root = etree.fromstring(rel.target_part.blob)
                for fn in root:
                    fid = fn.get(w("id"))
                    if fid is None or int(fid) <= 0:
                        continue
                    texts = [self._paragraph_inline(p) for p in fn.iter(w("p"))]
                    self.footnotes[fid] = " ".join(t.strip() for t in texts if t.strip())

    def _style_name(self, p) -> str:
        ppr = p.find(w("pPr"))
        if ppr is None:
            return ""
        ps = ppr.find(w("pStyle"))
        if ps is None:
            return ""
        sid = ps.get(w("val"), "")
        try:
            style = self.doc.styles.element.get_by_id(sid)
            name = style.name_val if style is not None else sid
        except Exception:
            name = sid
        return name or sid

    def _style_numpr(self, p):
        """List numbering inherited from the paragraph style (e.g. 'List Number')."""
        ppr = p.find(w("pPr"))
        ps = ppr.find(w("pStyle")) if ppr is not None else None
        sid = ps.get(w("val")) if ps is not None else None
        seen = set()
        while sid and sid not in seen:
            seen.add(sid)
            try:
                st = self.doc.styles.element.get_by_id(sid)
            except Exception:
                return None
            if st is None:
                return None
            sppr = st.find(w("pPr"))
            if sppr is not None and sppr.find(w("numPr")) is not None:
                return sppr.find(w("numPr"))
            based = st.find(w("basedOn"))
            sid = based.get(w("val")) if based is not None else None
        return None

    def _heading_level(self, p, style: str) -> int:
        s = style.lower().replace(" ", "")
        if s == "title":
            return 1
        m = re.match(r"(?:heading|titolo|überschrift|titre|título|kop)(\d)", s)
        if m:
            return int(m.group(1))
        ppr = p.find(w("pPr"))
        if ppr is not None:
            ol = ppr.find(w("outlineLvl"))
            if ol is not None and ol.get(w("val")) not in (None, "9"):
                return int(ol.get(w("val"))) + 1
        return 0

    def _run_fmt(self, r) -> RunFmt:
        rpr = r.find(w("rPr"))
        if rpr is None:
            return RunFmt()
        fonts = rpr.find(w("rFonts"))
        font = " ".join((fonts.get(w("ascii")) or "", fonts.get(w("hAnsi")) or "")).lower() if fonts is not None else ""
        va = rpr.find(w("vertAlign"))
        u = rpr.find(w("u"))
        rstyle = rpr.find(w("rStyle"))
        rstyle_val = (rstyle.get(w("val")) or "").lower() if rstyle is not None else ""
        return RunFmt(
            bold=_on(rpr.find(w("b"))) or "strong" in rstyle_val,
            italic=_on(rpr.find(w("i"))) or "emphasis" in rstyle_val,
            underline=u is not None and u.get(w("val"), "single") != "none",
            strike=_on(rpr.find(w("strike"))) or _on(rpr.find(w("dstrike"))),
            code=any(m in font for m in MONO_FONTS) or "code" in rstyle_val,
            sup=va is not None and va.get(w("val")) == "superscript",
            sub=va is not None and va.get(w("val")) == "subscript",
            highlight=rpr.find(w("highlight")) is not None,
        )

    def _run_text(self, r) -> str:
        out = []
        for child in r:
            tag = child.tag
            if tag == w("t"):
                out.append(mdutils.escape(child.text or "", line_start=False))
            elif tag == w("tab"):
                out.append("\t")
            elif tag in (w("br"), w("cr")):
                out.append("  \n" if child.get(w("type")) != "page" else "\n\n")
            elif tag in (w("footnoteReference"), w("endnoteReference")):
                fid = child.get(w("id"))
                if fid not in self.footnote_order:
                    self.footnote_order.append(fid)
                out.append(f"[^{self.footnote_order.index(fid) + 1}]")
            elif tag in (w("drawing"), w("pict")) or tag.endswith("}object"):
                out.append(self._images(child))
            elif tag == w("sym"):
                out.append(chr(int(child.get(w("char"), "20"), 16)))
        return "".join(out)

    def _images(self, el) -> str:
        refs = []
        for blip in el.iter(f"{{{A_NS}}}blip"):
            rid = blip.get(f"{{{R_NS}}}embed")
            if rid:
                refs.append(rid)
        for im in el.iter("{urn:schemas-microsoft-com:vml}imagedata"):
            rid = im.get(f"{{{R_NS}}}id")
            if rid:
                refs.append(rid)
        out = []
        descr = ""
        for d in el.iter():
            if d.tag.endswith("}docPr"):
                descr = d.get("descr") or d.get("title") or ""
        for rid in refs:
            try:
                part = self.part.related_parts[rid]
            except KeyError:
                continue
            name = self.src.attachment_name(part.partname.split("/")[-1])
            self.attachments[name] = part.blob
            out.append(f"![[{name}]]" if not descr else f"![[{name}|{descr[:80]}]]")
        return "".join(out)

    def _paragraph_inline(self, p) -> str:
        pieces: list[tuple[str, RunFmt]] = []

        def add(text: str, fmt: RunFmt) -> None:
            if pieces and pieces[-1][1] == fmt and "![[" not in text and "![[" not in pieces[-1][0]:
                pieces[-1] = (pieces[-1][0] + text, fmt)
            else:
                pieces.append((text, fmt))

        for child in p:
            if child.tag == w("r"):
                add(self._run_text(child), self._run_fmt(child))
            elif child.tag == w("hyperlink"):
                rid = child.get(f"{{{R_NS}}}id")
                anchor = child.get(w("anchor"))
                inner = "".join(_apply_fmt(self._run_text(r), self._run_fmt(r)) for r in child.iter(w("r")))
                url = None
                if rid and rid in self.part.rels:
                    url = self.part.rels[rid].target_ref
                elif anchor:
                    url = f"#{anchor}"
                pieces.append((mdutils.link(inner, url) if url else inner, RunFmt()))
            elif child.tag in (w("ins"), w("smartTag"), w("sdt"), w("customXml"), w("fldSimple")):
                for r in child.iter(w("r")):
                    add(self._run_text(r), self._run_fmt(r))
            elif child.tag.endswith("}oMath") or child.tag.endswith("}oMathPara"):
                txt = "".join(t.text or "" for t in child.iter() if t.tag.endswith("}t"))
                pieces.append((f"${txt}$", RunFmt()))
        return "".join(_apply_fmt(t, f) for t, f in pieces)

    # ---- blocks -----------------------------------------------------------
    def table(self, tbl) -> str:
        rows = []
        for tr in tbl.iter(w("tr")):
            if tr.getparent() is not tbl:
                continue
            row = []
            for tc in tr.findall(w("tc")):
                paras = [self._paragraph_inline(p).strip() for p in tc.iter(w("p"))]
                row.append("<br>".join(p for p in paras if p))
                tcpr = tc.find(w("tcPr"))
                span = tcpr.find(w("gridSpan")) if tcpr is not None else None
                if span is not None:
                    row.extend([""] * (int(span.get(w("val"), 1)) - 1))
            rows.append(row)
        return mdutils.table(rows) if rows else ""

    def convert(self) -> ConversionResult:
        blocks: list[str] = []
        code_buf: list[str] = []
        body = self.doc.element.body

        def flush_code() -> None:
            if code_buf:
                blocks.append(mdutils.code_block("\n".join(code_buf)))
                code_buf.clear()

        prev_list = False
        for el in body:
            if el.tag == w("tbl"):
                flush_code()
                blocks.append(self.table(el))
                prev_list = False
                continue
            if el.tag != w("p"):
                if el.tag == w("sdt"):
                    for p in el.iter(w("p")):
                        txt = self._paragraph_inline(p).strip()
                        if txt:
                            blocks.append(txt)
                continue
            style = self._style_name(el)
            sl = style.lower()
            text = self._paragraph_inline(el)
            raw = "".join(t.text or "" for t in el.iter(w("t")))

            # code paragraphs (style or fully monospace)
            runs = list(el.iter(w("r")))
            if ("code" in sl or "preformatted" in sl or "source" in sl or
                    (runs and raw.strip() and all(self._run_fmt(r).code for r in runs if "".join(t.text or "" for t in r.iter(w("t"))).strip()))):
                code_buf.append(raw)
                continue
            flush_code()
            if not text.strip():
                if prev_list:
                    blocks.append("")
                prev_list = False
                continue

            level = self._heading_level(el, style)
            if level:
                blocks.append(mdutils.heading(re.sub(r"\*\*(.+?)\*\*", r"\1", text), level))
                prev_list = False
                continue
            if sl == "subtitle":
                blocks.append(f"*{text.strip()}*")
                continue

            ppr = el.find(w("pPr"))
            numpr = ppr.find(w("numPr")) if ppr is not None else None
            if numpr is None:
                numpr = self._style_numpr(el)
            if numpr is not None and numpr.find(w("numId")) is not None:
                num_id = numpr.find(w("numId")).get(w("val"))
                ilvl_el = numpr.find(w("ilvl"))
                ilvl = int(ilvl_el.get(w("val"))) if ilvl_el is not None else 0
                fmt = self.num_formats.get((num_id, ilvl), "bullet")
                if num_id != "0":
                    for key in [k for k in self.list_counters if k[0] == num_id and k[1] > ilvl]:
                        del self.list_counters[key]
                    if fmt in ("bullet", "none"):
                        marker = "-"
                    else:
                        self.list_counters[(num_id, ilvl)] = self.list_counters.get((num_id, ilvl), 0) + 1
                        marker = f"{self.list_counters[(num_id, ilvl)]}."
                    indent = "   " * ilvl if marker != "-" else "  " * ilvl
                    item = f"{indent}{marker} {text.strip()}"
                    kind = "ul" if marker == "-" else "ol"
                    if ilvl == 0 and prev_list and getattr(self, "_list_kind", kind) != kind:
                        prev_list = False
                    self._list_kind = kind
                    if prev_list and blocks:
                        blocks[-1] += "\n" + item
                    else:
                        blocks.append(item)
                    prev_list = True
                    continue
            if sl.startswith("list bullet") or sl.startswith("list paragraph") and text.startswith(("•", "·")):
                item = f"- {text.lstrip('•· ').strip()}"
                if prev_list and blocks:
                    blocks[-1] += "\n" + item
                else:
                    blocks.append(item)
                prev_list = True
                continue
            prev_list = False
            if "quote" in sl or "citazione" in sl:
                blocks.append(mdutils.blockquote(text.strip()))
                continue
            blocks.append(text.strip())
        flush_code()

        md = "\n\n".join(b for b in blocks if b is not None)
        if self.footnote_order:
            notes = [f"[^{i}]: {self.footnotes.get(fid, '')}" for i, fid in enumerate(self.footnote_order, 1)]
            md += "\n\n" + "\n".join(notes)

        cp = self.doc.core_properties
        meta: dict[str, Any] = {
            "author": cp.author, "subject": cp.subject, "keywords": cp.keywords, "category": cp.category,
            "created_at": cp.created.isoformat() if cp.created else None,
            "modified_at": cp.modified.isoformat() if cp.modified else None,
        }
        title = cp.title or next((b[2:] for b in blocks if b and b.startswith("# ")), None)
        return ConversionResult(md, title=title, metadata=meta, attachments=self.attachments, warnings=self.warnings)


@register("docx", ("docx", "docm", "dotx"),
          ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",), requires=("docx", "lxml"))
def convert_docx(src: Source) -> ConversionResult:
    return DocxConverter(src).convert()


# =========================================================================== PPTX
@register("pptx", ("pptx", "pptm", "ppsx", "potx"),
          ("application/vnd.openxmlformats-officedocument.presentationml.presentation",), requires=("pptx",))
def convert_pptx(src: Source) -> ConversionResult:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER

    prs = Presentation(io.BytesIO(src.data))
    attachments: dict[str, bytes] = {}
    out: list[str] = []

    def runs_md(paragraph) -> str:
        parts = []
        for r in paragraph.runs:
            f = r.font
            fmt = RunFmt(bold=bool(f.bold), italic=bool(f.italic), underline=bool(f.underline),
                         code=bool(f.name and any(m in f.name.lower() for m in MONO_FONTS)))
            text = _apply_fmt(mdutils.escape(r.text, line_start=False), fmt)
            if r.hyperlink and r.hyperlink.address:
                text = mdutils.link(text, r.hyperlink.address)
            parts.append(text)
        return "".join(parts)

    def text_frame(tf, is_body: bool) -> str:
        lines = []
        for p in tf.paragraphs:
            t = runs_md(p).strip()
            if not t:
                continue
            if is_body or p.level > 0:
                lines.append(f"{'  ' * p.level}- {t}")
            else:
                lines.append(t)
        return "\n".join(lines)

    def shape_md(shape, title_shape) -> list[str]:
        blocks = []
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            for s in shape.shapes:
                blocks.extend(shape_md(s, title_shape))
            return blocks
        if title_shape is not None and shape.shape_id == title_shape.shape_id:
            return blocks
        if getattr(shape, "has_table", False) and shape.has_table:
            rows = [[c.text for c in row.cells] for row in shape.table.rows]
            blocks.append(mdutils.table(rows))
        elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
            img = shape.image
            name = src.attachment_name(f"slide-img-{len(attachments) + 1}.{img.ext}")
            attachments[name] = img.blob
            blocks.append(f"![[{name}]]")
        elif getattr(shape, "has_chart", False) and shape.has_chart:
            chart = shape.chart
            title = chart.chart_title.text_frame.text if chart.has_title else "Chart"
            try:
                cats = list(chart.plots[0].categories)
                rows = [["Series", *map(str, cats)]]
                for series in chart.plots[0].series:
                    rows.append([series.name, *[str(v) for v in series.values]])
                blocks.append(f"**{title}**\n\n" + mdutils.table(rows))
            except Exception:
                blocks.append(f"**{title}** (chart)")
        elif shape.has_text_frame and shape.text_frame.text.strip():
            is_body = False
            if shape.is_placeholder:
                try:
                    is_body = shape.placeholder_format.type in (PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT)
                except Exception:
                    pass
            blocks.append(text_frame(shape.text_frame, is_body))
        return blocks

    for i, slide in enumerate(prs.slides, 1):
        title_shape = slide.shapes.title
        title = title_shape.text_frame.text.strip() if title_shape is not None and title_shape.has_text_frame else ""
        out.append(mdutils.heading(f"Slide {i}" + (f": {title}" if title else ""), 2))
        shapes = sorted(slide.shapes, key=lambda s: ((s.top or 0) // 100000, s.left or 0))
        for shape in shapes:
            out.extend(shape_md(shape, title_shape))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
            out.append(mdutils.blockquote("[!note] Speaker notes\n" + slide.notes_slide.notes_text_frame.text.strip()))
        out.append("---")
    cp = prs.core_properties
    title = cp.title or src.stem
    md = f"# {title}\n\n" + "\n\n".join(out[:-1] if out and out[-1] == "---" else out)
    return ConversionResult(md, title=title, attachments=attachments,
                            metadata={"author": cp.author, "slides": len(prs.slides)})


# =========================================================================== XLSX
def _fmt_cell(v: Any) -> str:
    import datetime as dt

    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, dt.datetime):
        return v.isoformat(sep=" ", timespec="minutes") if (v.hour or v.minute) else v.date().isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    return str(v)


def _trim_rows(rows: list[list[Any]]) -> list[list[str]]:
    rows = [[_fmt_cell(c) for c in r] for r in rows]
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return []
    width = max((max((i + 1 for i, c in enumerate(r) if c.strip()), default=0) for r in rows), default=0)
    return [r[:width] for r in rows]


@register("xlsx", ("xlsx", "xlsm", "xltx"),
          ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",), requires=("openpyxl",))
def convert_xlsx(src: Source) -> ConversionResult:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(src.data), data_only=True, read_only=False)
    out = [f"# {src.stem}"]
    meta: dict[str, Any] = {"sheets": wb.sheetnames}
    for ws in wb.worksheets:
        if ws.sheet_state != "visible":
            continue
        rows = _trim_rows([list(r) for r in ws.iter_rows(values_only=True)])
        out.append(mdutils.heading(ws.title, 2))
        if not rows:
            out.append("*(empty sheet)*")
            continue
        align = []
        if len(rows) > 1:
            for j in range(len(rows[0])):
                col = [r[j] for r in rows[1:] if j < len(r) and r[j]]
                align.append("right" if col and all(re.fullmatch(r"-?[\d.,]+%?", c) for c in col) else "")
        out.append(mdutils.table(rows, align=align))
        if ws.merged_cells.ranges:
            out.append(f"*Merged ranges: {', '.join(str(r) for r in ws.merged_cells.ranges)}*")
    return ConversionResult("\n\n".join(out), title=src.stem, metadata=meta)


# =========================================================================== OpenDocument
ODF = {
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
    "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
    "style": "urn:oasis:names:tc:opendocument:xmlns:style:1.0",
    "fo": "urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0",
    "draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0",
    "xlink": "http://www.w3.org/1999/xlink",
    "presentation": "urn:oasis:names:tc:opendocument:xmlns:presentation:1.0",
    "dc": "http://purl.org/dc/elements/1.1/",
    "meta": "urn:oasis:names:tc:opendocument:xmlns:meta:1.0",
}


def _q(prefix: str, tag: str) -> str:
    return f"{{{ODF[prefix]}}}{tag}"


class OdfConverter:
    def __init__(self, src: Source) -> None:
        from lxml import etree

        self.src = src
        self.zip = zipfile.ZipFile(io.BytesIO(src.data))
        self.root = etree.fromstring(self.zip.read("content.xml"))
        self.attachments: dict[str, bytes] = {}
        self.styles: dict[str, RunFmt] = {}
        self.heading_styles: dict[str, int] = {}
        for xml_name in ("styles.xml", "content.xml"):
            if xml_name in self.zip.namelist():
                self._read_styles(etree.fromstring(self.zip.read(xml_name)))

    def _read_styles(self, root) -> None:
        for st in root.iter(_q("style", "style")):
            name = st.get(_q("style", "name"))
            tp = st.find(_q("style", "text-properties"))
            if tp is not None:
                font = (tp.get(_q("style", "font-name")) or "").lower()
                self.styles[name] = RunFmt(
                    bold=tp.get(_q("fo", "font-weight")) == "bold",
                    italic=tp.get(_q("fo", "font-style")) == "italic",
                    underline=tp.get(_q("style", "text-underline-style")) not in (None, "none"),
                    strike=tp.get(_q("style", "text-line-through-style")) not in (None, "none"),
                    code=any(m in font for m in MONO_FONTS),
                    sup=(tp.get(_q("style", "text-position")) or "").startswith("super"),
                    sub=(tp.get(_q("style", "text-position")) or "").startswith("sub"),
                )
            parent = (st.get(_q("style", "parent-style-name")) or "").lower()
            m = re.match(r"heading_20_(\d)", parent) or re.match(r"heading_20_(\d)", (name or "").lower())
            if m:
                self.heading_styles[name] = int(m.group(1))

    def inline(self, el) -> str:
        out = [mdutils.escape(el.text or "", line_start=False)]
        for child in el:
            tag = child.tag
            if tag == _q("text", "span"):
                out.append(_apply_fmt(self.inline(child), self.styles.get(child.get(_q("text", "style-name")), RunFmt())))
            elif tag == _q("text", "a"):
                out.append(mdutils.link(self.inline(child), child.get(_q("xlink", "href"), "")))
            elif tag == _q("text", "s"):
                out.append(" " * int(child.get(_q("text", "c"), 1)))
            elif tag == _q("text", "tab"):
                out.append("\t")
            elif tag == _q("text", "line-break"):
                out.append("  \n")
            elif tag == _q("text", "note"):
                body = child.find(_q("text", "note-body"))
                txt = " ".join(self.inline(p) for p in body.iter(_q("text", "p"))) if body is not None else ""
                out.append(f"^[{txt.strip()}]")
            elif tag == _q("draw", "frame"):
                out.append(self.frame(child))
            else:
                out.append(self.inline(child))
            out.append(mdutils.escape(child.tail or "", line_start=False))
        return "".join(out)

    def frame(self, frame) -> str:
        img = frame.find(_q("draw", "image"))
        if img is not None:
            href = img.get(_q("xlink", "href"), "")
            if href in self.zip.namelist():
                name = self.src.attachment_name(href.split("/")[-1])
                self.attachments[name] = self.zip.read(href)
                return f"![[{name}]]"
        tb = frame.find(_q("draw", "text-box"))
        if tb is not None:
            return "\n\n".join(self.blocks(tb))
        return ""

    def list(self, el, level: int = 0, ordered: bool = False) -> str:
        lines = []
        for i, item in enumerate(el.findall(_q("text", "list-item")), 1):
            marker = f"{i}." if ordered else "-"
            first = True
            for child in item:
                if child.tag == _q("text", "list"):
                    lines.append(self.list(child, level + 1, ordered))
                else:
                    text = self.inline(child).strip()
                    if text:
                        prefix = f"{'  ' * level}{marker} " if first else f"{'  ' * level}  "
                        lines.append(prefix + text)
                        first = False
        return "\n".join(lines)

    def table(self, tbl) -> str:
        rows = []
        for tr in tbl.iter(_q("table", "table-row")):
            row = []
            for cell in tr.findall(_q("table", "table-cell")):
                text = "<br>".join(self.inline(p).strip() for p in cell.iter(_q("text", "p")))
                repeat = int(cell.get(_q("table", "number-columns-repeated"), 1))
                row.extend([text] * min(repeat, 50))
            rep = int(tr.get(_q("table", "number-rows-repeated"), 1))
            for _ in range(min(rep, 1 if not any(row) else rep)):
                rows.append(row)
        rows = _trim_rows(rows)
        return mdutils.table(rows) if rows else ""

    def blocks(self, parent) -> list[str]:
        out = []
        for el in parent:
            tag = el.tag
            if tag == _q("text", "h"):
                level = int(el.get(_q("text", "outline-level"), 1))
                out.append(mdutils.heading(self.inline(el), level))
            elif tag == _q("text", "p"):
                style = el.get(_q("text", "style-name"))
                text = self.inline(el).strip()
                if style in self.heading_styles and text:
                    out.append(mdutils.heading(text, self.heading_styles[style]))
                elif text:
                    if (style or "").lower().startswith(("preformatted", "source")):
                        out.append(mdutils.code_block("".join(el.itertext())))
                    else:
                        out.append(text)
            elif tag == _q("text", "list"):
                style = (el.get(_q("text", "style-name")) or "").lower()
                out.append(self.list(el, ordered="num" in style or "ordered" in style))
            elif tag == _q("table", "table"):
                name = el.get(_q("table", "name"))
                tbl = self.table(el)
                if tbl:
                    out.append((f"## {name}\n\n" if self.src.ext == "ods" and name else "") + tbl)
            elif tag in (_q("text", "section"), _q("office", "text"), _q("office", "spreadsheet"),
                         _q("text", "index-body"), _q("office", "presentation")):
                out.extend(self.blocks(el))
            elif tag == _q("draw", "page"):
                name = el.get(_q("draw", "name"), "")
                out.append(mdutils.heading(name or "Slide", 2))
                for frame in el.iter(_q("draw", "frame")):
                    txt = self.frame(frame)
                    if txt.strip():
                        out.append(txt)
                out.append("---")
            elif tag == _q("draw", "frame"):
                out.append(self.frame(el))
        return [b for b in out if b and b.strip()]

    def convert(self) -> ConversionResult:
        body = self.root.find(_q("office", "body"))
        md = "\n\n".join(self.blocks(body)) if body is not None else ""
        meta: dict[str, Any] = {}
        title = None
        if "meta.xml" in self.zip.namelist():
            from lxml import etree

            m = etree.fromstring(self.zip.read("meta.xml"))
            t = m.find(f".//{_q('dc', 'title')}")
            title = t.text if t is not None else None
            c = m.find(f".//{_q('dc', 'creator')}")
            meta["author"] = c.text if c is not None else None
        return ConversionResult(md, title=title, metadata=meta, attachments=self.attachments)


@register("opendocument", ("odt", "ott", "ods", "ots", "odp", "otp"),
          ("application/vnd.oasis.opendocument.text", "application/vnd.oasis.opendocument.spreadsheet",
           "application/vnd.oasis.opendocument.presentation"), requires=("lxml",))
def convert_odf(src: Source) -> ConversionResult:
    return OdfConverter(src).convert()
