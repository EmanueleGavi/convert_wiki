import base64
import io
import json
import zipfile

import pytest

from convertwiki.converters import ConversionError, convert_bytes, find_converter, supported_formats
from convertwiki.converters import mdutils


def test_mdutils():
    assert mdutils.escape("*a* [b] 1. x") == "\\*a\\* \\[b\\] 1. x"
    assert mdutils.escape("1. item") == "1\\. item"
    assert mdutils.escape("file_name") == "file_name"
    assert mdutils.table([["a", "b|c"], ["1", "x\ny"]], align=["left", "right"]).splitlines() == [
        "| a | b\\|c |", "| :--- | ---: |", "| 1 | x<br>y |"]
    assert mdutils.code_block("a ``` b", "py").startswith("````py")
    assert mdutils.inline_code("a`b") == "``a`b``"


def test_html_full_formatting():
    html = """<html><head><title>T</title></head><body>
    <h1>Title</h1><h3>Sub</h3>
    <p>Text <strong>bold</strong> <em>it</em> <del>gone</del> <u>under</u> <mark>hl</mark> <code>x=1</code>
    H<sub>2</sub>O x<sup>2</sup> <a href="https://e.com">link</a> <a href="https://e.com">https://e.com</a><br>next</p>
    <ol start="3"><li>three</li><li>four<ul><li>nested</li></ul></li></ol>
    <ul><li><input type="checkbox" checked> done</li><li><input type="checkbox"> todo</li></ul>
    <blockquote><p>quoted</p></blockquote>
    <pre><code class="language-js">let a = 1;</code></pre>
    <table><thead><tr><th>A</th><th style="text-align:center">B</th></tr></thead><tbody><tr><td>1</td><td>2</td></tr></tbody></table>
    <dl><dt>Term</dt><dd>Def</dd></dl>
    <details><summary>More</summary><p>hidden</p></details>
    <img src="data:image/png;base64,iVBORw0KGgo=" alt="x">
    <hr><script>alert(1)</script></body></html>"""
    r = convert_bytes(html.encode(), "page.html")
    md = r.markdown
    assert r.title == "T"
    for frag in ["# Title", "### Sub", "**bold**", "*it*", "~~gone~~", "<u>under</u>", "==hl==", "`x=1`",
                 "H<sub>2</sub>O", "x<sup>2</sup>", "[link](https://e.com)", "<https://e.com>", "3. three",
                 "4. four", "   - nested", "- [x] done", "- [ ] todo", "> quoted", "```js\nlet a = 1;\n```",
                 "| A | B |", "| --- | :---: |", "**Term**", ": Def", "> [!note]- More", "---"]:
        assert frag in md, frag
    assert "alert" not in md
    assert len(r.attachments) == 1 and "![[" in md


def test_csv_tsv_json_yaml_xml():
    assert "| a | b |" in convert_bytes(b"a,b\n1,2\n", "x.csv").markdown
    assert "| a | b |" in convert_bytes(b"a\tb\n1\t2\n", "x.tsv").markdown
    j = convert_bytes(json.dumps({"title": "Cfg", "list": [{"k": 1}, {"k": 2}], "flag": True}).encode(), "c.json")
    assert j.title == "Cfg" and "| k |" in j.markdown and "```json" in j.markdown
    y = convert_bytes(b"name: demo\nitems:\n  - a\n  - b\n", "c.yaml")
    assert "- a" in y.markdown
    x = convert_bytes(b"<?xml version='1.0'?><root><item id='1'>A</item><item id='2'>B</item></root>", "d.xml")
    assert "item" in x.markdown
    rss = b"<rss><channel><title>Feed</title><item><title>Post</title><link>https://p</link><description>Hi</description></item></channel></rss>"
    assert "## [Post](https://p)" in convert_bytes(rss, "f.rss").markdown


def test_text_code_markdown_rst_org_tex():
    t = convert_bytes(b"TITLE HERE\n\nSome text\n- item\n1) one\n", "a.txt").markdown
    assert "## Title Here" in t and "- item" in t and "1. one" in t
    c = convert_bytes(b'"""Doc."""\nprint(1)\n', "s.py")
    assert "```python" in c.markdown and "Doc." in c.markdown
    m = convert_bytes(b"---\ntitle: X\n---\nTitle\n=====\n* a\n", "n.md")
    assert m.title == "X" and "# Title" in m.markdown and "- a" in m.markdown
    rst = convert_bytes(b"Head\n====\n\nSub\n---\n\n.. code-block:: python\n\n   x = 1\n\nUse ``code`` here.\n", "d.rst").markdown
    assert "# Head" in rst and "## Sub" in rst and "```python" in rst and "`code`" in rst
    org = convert_bytes(b"#+title: Org\n* TODO Task\n** Sub\n*bold* /it/ =code=\n", "o.org").markdown
    assert "# Org" in org and "# [ ] Task" in org and "**bold**" in org
    tex = convert_bytes(rb"\documentclass{article}\title{Paper}\begin{document}\section{Intro}\textbf{B} \emph{I}\end{document}", "p.tex")
    assert tex.title == "Paper" and "## Intro" in tex.markdown and "**B**" in tex.markdown


def test_ipynb_eml_ics_vcf_srt():
    nb = {"cells": [{"cell_type": "markdown", "source": ["# NB\n", "text"]},
                    {"cell_type": "code", "source": "print(1)", "outputs": [{"output_type": "stream", "text": ["1\n"]}]}],
          "metadata": {"kernelspec": {"language": "python"}}}
    r = convert_bytes(json.dumps(nb).encode(), "n.ipynb")
    assert r.title == "NB" and "```python\nprint(1)\n```" in r.markdown
    eml = (b"From: a@b.c\r\nTo: d@e.f\r\nSubject: Hello\r\nContent-Type: text/plain\r\n\r\nBody text\r\n")
    e = convert_bytes(eml, "m.eml")
    assert e.title == "Hello" and "Body text" in e.markdown and "| From | a@b.c |" in e.markdown
    ics = b"BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:Meet\nDTSTART:20240101T100000\nEND:VEVENT\nEND:VCALENDAR\n"
    assert "Meet" in convert_bytes(ics, "c.ics").markdown
    vcf = b"BEGIN:VCARD\nFN:Ann\nEMAIL:ann@x.it\nEND:VCARD\n"
    assert "ann@x.it" in convert_bytes(vcf, "c.vcf").markdown
    srt = b"1\n00:00:01,000 --> 00:00:02,000\nHello there\n\n2\n00:00:03,000 --> 00:00:04,000\nBye\n"
    assert "**[00:00:01]** Hello there" in convert_bytes(srt, "s.srt").markdown


def _docx_bytes():
    docx = pytest.importorskip("docx")
    d = docx.Document()
    d.core_properties.title = "Doc Title"
    d.add_heading("Intro", 1)
    p = d.add_paragraph("Plain ")
    p.add_run("bold").bold = True
    p.add_run(" and ")
    p.add_run("italic").italic = True
    d.add_paragraph("one", style="List Bullet")
    d.add_paragraph("two", style="List Bullet")
    d.add_paragraph("first", style="List Number")
    d.add_paragraph("second", style="List Number")
    t = d.add_table(rows=2, cols=2)
    for (i, j), v in {(0, 0): "H1", (0, 1): "H2", (1, 0): "a", (1, 1): "b"}.items():
        t.cell(i, j).text = v
    d.add_paragraph("A quote", style="Quote")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def test_docx():
    r = convert_bytes(_docx_bytes(), "d.docx")
    md = r.markdown
    assert r.title == "Doc Title"
    for frag in ["# Intro", "Plain **bold** and *italic*", "- one\n- two", "1. first\n2. second", "| H1 | H2 |", "> A quote"]:
        assert frag in md, (frag, md)


def test_pptx_xlsx():
    pptx = pytest.importorskip("pptx")
    openpyxl = pytest.importorskip("openpyxl")
    prs = pptx.Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[1])
    s.shapes.title.text = "Slide Title"
    tf = s.placeholders[1].text_frame
    tf.text = "Point"
    para = tf.add_paragraph()
    para.text = "Sub point"
    para.level = 1
    s.notes_slide.notes_text_frame.text = "Speaker"
    buf = io.BytesIO()
    prs.save(buf)
    md = convert_bytes(buf.getvalue(), "p.pptx").markdown
    assert "## Slide 1: Slide Title" in md and "- Point" in md and "  - Sub point" in md and "Speaker" in md
    assert md.count("Slide Title") == 1
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sales"
    ws.append(["Month", "Total"])
    ws.append(["Jan", 10])
    buf = io.BytesIO()
    wb.save(buf)
    md = convert_bytes(buf.getvalue(), "s.xlsx").markdown
    assert "## Sales" in md and "| Month | Total |" in md and "| --- | ---: |" in md


def test_odt_minimal():
    content = """<?xml version="1.0" encoding="UTF-8"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0">
<office:body><office:text><text:h text:outline-level="1">Heading</text:h><text:p>Para</text:p>
<text:list><text:list-item><text:p>item</text:p></text:list-item></text:list>
<table:table table:name="T"><table:table-row><table:table-cell><text:p>a</text:p></table:table-cell><table:table-cell><text:p>b</text:p></table:table-cell></table:table-row></table:table>
</office:text></office:body></office:document-content>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        z.writestr("content.xml", content)
    md = convert_bytes(buf.getvalue(), "d.odt").markdown
    assert "# Heading" in md and "Para" in md and "- item" in md and "| a | b |" in md


def test_epub_minimal():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="OEBPS/c.opf"/></rootfiles></container>')
        z.writestr("OEBPS/c.opf", '<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/">'
                   '<metadata><dc:title>Book</dc:title></metadata><manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                   '</manifest><spine><itemref idref="c1"/></spine></package>')
        z.writestr("OEBPS/c1.xhtml", "<html><body><h1>Chapter</h1><p>Words</p></body></html>")
    r = convert_bytes(buf.getvalue(), "b.epub")
    assert r.title == "Book" and "# Chapter" in r.markdown


def test_rtf_zip_and_sniffing():
    r = convert_bytes(rb"{\rtf1\ansi Hello \b World\b0\par Line two}", "x.rtf")
    assert "Hello" in r.markdown and "Line two" in r.markdown
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("docs/a.md", "# A\n\ntext")
        z.writestr("data.csv", "x,y\n1,2\n")
    md = convert_bytes(buf.getvalue(), "bundle.zip").markdown
    assert "## docs/a.md" in md and "## Contents" in md and "| x | y |" in md
    assert find_converter("noext", data=b"%PDF-1.4").name in ("pdf", "pdf-basic")


def test_unsupported():
    with pytest.raises(ConversionError):
        convert_bytes(b"\x00\x01\x02\xff" * 10, "blob.weird")


def test_supported_formats_listed():
    names = {f["name"] for f in supported_formats()}
    assert {"pdf", "docx", "pptx", "xlsx", "html", "epub", "opendocument", "json", "csv", "email", "image"} <= names


def test_pdf_roundtrip():
    """Build a tiny PDF by hand (Helvetica headings + body) and check structure detection."""
    pytest.importorskip("pdfplumber")
    lines = [("F2", 20, 72, 750, "Big Title"), ("F1", 11, 72, 720, "Body text first line of paragraph"),
             ("F1", 11, 72, 706, "continues here."), ("F2", 14, 72, 670, "Section Two"),
             ("F1", 11, 72, 650, "- bullet one"), ("F1", 11, 72, 636, "- bullet two")]
    content = "".join(f"BT /{f} {s} Tf {x} {y} Td ({t}) Tj ET\n" for f, s, x, y, t in lines).encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>"]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + o + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref))
    md = convert_bytes(out.getvalue(), "t.pdf").markdown
    assert "# Big Title" in md
    assert "## Section Two" in md
    assert "Body text first line of paragraph continues here." in md
    assert "- bullet one\n- bullet two" in md


def test_import_into_vault(app):
    html = b"<html><body><h1>Imported</h1><p>Hello</p><img src='data:image/png;base64," + base64.b64encode(b"\x89PNGxx") + b"'></body></html>"
    note, res = app.import_file(html, "page.html", "imp")
    assert note.id == "imp/page"
    assert note.frontmatter["converter"] == "html"
    att = list((app.vault.root / "attachments").iterdir())
    assert len(att) == 1 and att[0].name in note.content
    assert app.search.search("hello")["total"] == 1
