from convertwiki.vault import build_graph, graph_stats, parse_note
from convertwiki.vault.parser import parse_links, parse_tags


def test_parse_links_and_tags():
    text = "Link [[A]] and [[B#Sec|alias]] and ![[img.png]] and [x](C.md) `[[not]]` #tag #nested/tag\n```\n[[code]] #nope\n```"
    links = parse_links(text)
    assert [l.target for l in links] == ["A", "B", "img.png", "C"]
    assert links[1].alias == "alias" and links[1].heading == "Sec"
    assert links[2].embed
    assert parse_tags(text) == ["tag", "nested/tag"]


def test_frontmatter_and_title():
    n = parse_note("---\ntitle: Hello\ntags: a, b\n---\n# Other\nbody")
    assert n.title == "Hello"
    assert n.tags == ["a", "b"]


def test_vault_index_backlinks(app):
    v = app.vault
    assert len(v) == 3
    assert v.backlinks("Rust") == ["Python"]
    assert v.get("Py").id == "Python"  # alias resolution
    assert v.get("Python").unresolved == ["Missing Note"]
    assert "lang" in v.tags()


def test_create_rename_updates_links(app):
    v = app.vault
    n = v.create("New Note", "links to [[Python]]", folder="inbox")
    assert n.id == "inbox/New Note"
    assert "Python" in n.outlinks
    v.rename("Rust", "languages/Rust Lang")
    assert "[[Rust Lang]]" in v.get("Python").content
    assert v.backlinks("languages/Rust Lang") == ["Python"]


def test_delete_moves_to_trash(app):
    app.vault.delete("Rust")
    assert "Rust" not in app.vault
    assert (app.vault.root / ".trash" / "Rust.md").exists()


def test_path_escape_rejected(app):
    import pytest

    from convertwiki.vault import VaultError

    with pytest.raises(VaultError):
        app.vault.write("../evil", "x")


def test_graph(app):
    g = build_graph(app.vault, include_tags=True, include_unresolved=True)
    ids = {n["id"] for n in g["nodes"]}
    assert {"Python", "Rust", "tag:lang", "unresolved:Missing Note"} <= ids
    s = graph_stats(app.vault)
    assert s["notes"] == 3 and s["links"] == 1
    assert "projects/Roadmap" in s["orphans"]
    local = build_graph(app.vault, focus="Rust", depth=1)
    assert {n["id"] for n in local["nodes"]} == {"Rust", "Python"}


def test_wiki_builder_links_mentions(app):
    sugg = app.wiki.unlinked_mentions("projects/Roadmap")
    assert {s.target for s in sugg} == {"Python", "Rust"}
    applied = app.wiki.link_mentions("projects/Roadmap")
    assert len(applied) == 2
    content = app.vault.get("projects/Roadmap").content
    assert "[[Python]]" in content and "[[Rust]]" in content
    assert "## Q1" in content  # headings untouched
    assert app.vault.backlinks("Python") == ["projects/Roadmap"]


def test_wiki_build_full(app):
    res = app.wiki.build()
    assert res["mentions_linked"] >= 2
    assert "_index/Index" in res["moc_notes"]
    assert "_index/Tag - lang" in app.vault
    assert res["stats"]["orphans"] == [] or "projects/Roadmap" not in res["stats"]["orphans"]


def test_related(app):
    rel = app.wiki.related("Python", min_score=0.01)
    assert rel and rel[0].target in {"Rust", "projects/Roadmap"}
