from convertwiki.rag import MarkdownChunker, chunk_stats, parse_blocks
from convertwiki.text import count_tokens

DOC = """---
title: Manual
tags: [docs]
source: manual.pdf
---
# Manual

Short intro that links to [[Python]].

## Install

""" + " ".join(f"Sentence number {i} explains an installation step in detail." for i in range(80)) + """

```python
""" + "\n".join(f"print({i})  # line {i}" for i in range(80)) + """
```

## Data

| key | value |
| --- | --- |
""" + "\n".join(f"| k{i} | v{i} |" for i in range(60)) + """

### Notes

- first item
- second item
  continued
- third item
"""


def test_blocks():
    kinds = [b.kind for b in parse_blocks(DOC.split("---\n", 2)[2])]
    assert kinds[:3] == ["heading", "paragraph", "heading"]
    assert "code" in kinds and "table" in kinds and "list" in kinds


def test_markdown_chunks_respect_budget_and_structure():
    ch = MarkdownChunker(max_tokens=200, min_tokens=30, overlap_tokens=30).chunk_text(DOC, note_id="Manual")
    assert all(c.tokens <= 200 for c in ch), [c.tokens for c in ch]
    for c in ch:
        assert c.heading_path[0] == "Manual"
        assert c.embedding_text.startswith(" > ".join(c.heading_path))
        if "code" in c.block_types:
            assert c.text.count("```") % 2 == 0  # fences always balanced
        if "table" in c.block_types:
            assert "| key | value |" in c.text   # header repeated
    assert ch[0].links == ["Python"]
    assert ch[0].metadata["source"] == "manual.pdf"
    assert ch[0].tags == ["docs"]
    assert ch[0].next_id == ch[1].id and ch[1].prev_id == ch[0].id
    assert any(c.heading_path[-1] == "Notes" for c in ch)
    assert len({c.id for c in ch}) == len(ch)


def test_offsets_point_into_source():
    ch = MarkdownChunker(max_tokens=200, min_tokens=30, overlap_tokens=0).chunk_text(DOC, note_id="Manual")
    for c in ch:
        lines = c.text.split("\n")
        probe = lines[2] if "table" in c.block_types and len(lines) > 2 else lines[0]
        assert probe[:20] in DOC[c.start:c.end + 1] or c.text.startswith("```")


def test_overlap_between_paragraph_chunks():
    ch = MarkdownChunker(max_tokens=150, min_tokens=10, overlap_tokens=40).chunk_text(DOC, note_id="Manual")
    install = [c for c in ch if c.heading_path[-1] == "Install" and c.block_types == ["paragraph"]]
    assert len(install) >= 2
    tail = install[0].text.split(". ")[-1][:30]
    assert tail in install[1].text


def test_other_strategies():
    for strategy in ("fixed", "sentence"):
        ch = MarkdownChunker(max_tokens=120, overlap_tokens=20, strategy=strategy).chunk_text(DOC, note_id="M")
        assert len(ch) > 3
        assert all(count_tokens(c.text) <= 130 for c in ch)


def test_stats():
    ch = MarkdownChunker(max_tokens=200).chunk_text(DOC, note_id="Manual")
    s = chunk_stats(ch)
    assert s["chunks"] == len(ch) and s["tokens"]["max"] <= 200


def test_app_chunks(app):
    chunks = app.chunks(["Python"], max_tokens=128)
    assert chunks and chunks[0]["note_id"] == "Python" and chunks[0]["metadata"]["folder"] == ""
