def test_basic_search_and_ranking(app):
    res = app.search.search("programming language")
    assert res["total"] == 2
    assert res["hits"][0]["id"] in {"Python", "Rust"}
    assert "**" in res["hits"][0]["snippet"]


def test_query_syntax(app):
    s = app.search
    assert [h["id"] for h in s.search("memory")["hits"]] == ["Rust"]
    assert [h["id"] for h in s.search("language -memory")["hits"]] == ["Python"]
    assert {h["id"] for h in s.search("memory OR pipeline")["hits"]} == {"Rust", "projects/Roadmap"}
    assert [h["id"] for h in s.search("tag:project")["hits"]] == ["projects/Roadmap"]
    assert [h["id"] for h in s.search("folder:projects python")["hits"]] == ["projects/Roadmap"]
    assert [h["id"] for h in s.search('"data science"')["hits"]] == ["Python"]
    assert [h["id"] for h in s.search("title:rust")["hits"]] == ["Rust"]
    assert "Rust" in [h["id"] for h in s.search("saf*")["hits"]]


def test_accent_and_stemming(app):
    app.vault.create("Città", "Le città italiane sono bellissime")
    assert app.search.search("citta")["total"] == 1
    assert app.search.search("languages")["total"] >= 2  # stem language(s)


def test_index_updates_on_change(app):
    app.vault.write("Zeta", "# Zeta\n\nunique-xyzzy word")
    assert app.search.search("xyzzy")["total"] == 1
    app.vault.delete("Zeta")
    assert app.search.search("xyzzy")["total"] == 0


def test_suggest(app):
    assert "Python" in app.index.suggest("Py")


def test_stats(app):
    app.vault.create("Isolated", "nothing related here")
    r1 = app.search.search("python", source="ui")
    app.search.search("nothingmatches")
    app.search.search("rust")
    app.stats.log_click(r1["query_id"], r1["hits"][0]["id"], 0)
    app.stats.log_view("Python")
    s = app.search.summary(30)
    assert s["total_queries"] == 3
    assert s["zero_result_rate"] == round(1 / 3, 3)
    assert s["click_through_rate"] == round(1 / 3, 3)
    assert s["mean_reciprocal_rank"] == round(1 / 3, 3)
    assert s["zero_result_queries"][0]["query"] == "nothingmatches"
    assert s["by_source"]["ui"] == 1
    assert s["top_clicked_notes"][0]["clicks"] == 1
    assert s["abandoned_queries"][0]["query"] == "rust"
    assert s["never_found_notes"] == ["Isolated"]
    assert "query" in app.stats.export_csv()
