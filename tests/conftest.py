import pytest

from convertwiki.app import WikiApp
from convertwiki.config import load_settings


@pytest.fixture
def vault_dir(tmp_path):
    v = tmp_path / "vault"
    (v / "projects").mkdir(parents=True)
    (v / "Python.md").write_text("---\ntags: [lang, programming]\naliases: [Py]\n---\n# Python\n\n"
                                 "Python is a programming language used for data science and web development.\n"
                                 "See also [[Rust]] and [[Missing Note]].\n", encoding="utf-8")
    (v / "Rust.md").write_text("# Rust\n\nRust is a systems programming language focused on memory safety. #lang\n\n"
                               "Many tools mention Python interop.\n", encoding="utf-8")
    (v / "projects" / "Roadmap.md").write_text("# Roadmap\n\n## Q1\n\nMigrate the data pipeline from Python to Rust.\n\n"
                                               "## Q2\n\nBuild the search index. #project/search\n", encoding="utf-8")
    return v


@pytest.fixture
def app(vault_dir):
    a = WikiApp(load_settings(vault=vault_dir), webhook_sync=True)
    yield a
    a.close()
