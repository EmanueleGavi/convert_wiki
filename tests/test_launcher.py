import socket

from convertwiki.launcher import default_vault, free_port


def test_free_port_skips_busy_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        busy = s.getsockname()[1]
        assert free_port(busy) != busy


def test_default_vault_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CONVERTWIKI_VAULT", str(tmp_path / "v"))
    assert default_vault() == tmp_path / "v"
    monkeypatch.delenv("CONVERTWIKI_VAULT")
    assert default_vault().name == "ConvertWiki"
