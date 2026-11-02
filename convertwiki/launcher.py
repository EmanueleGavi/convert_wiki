"""Entry point of the standalone executables (Windows / macOS / Linux).

* Started **without arguments** (double click): opens the default vault, starts the web server on a free port
  and opens the browser.
* Started **with arguments**: behaves exactly like the ``convertwiki`` CLI (``convertwiki.exe mcp``,
  ``convertwiki convert file.pdf``, ...).
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path


def default_vault() -> Path:
    env = os.environ.get("CONVERTWIKI_VAULT")
    if env:
        return Path(env).expanduser()
    docs = Path.home() / "Documents"
    return (docs if docs.is_dir() else Path.home()) / "ConvertWiki"


def free_port(preferred: int, host: str = "127.0.0.1") -> int:
    for port in [preferred, *range(preferred + 1, preferred + 50)]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def run_desktop(vault: Path | None = None, *, open_browser: bool = True) -> None:
    import uvicorn

    from .api import create_api
    from .app import WikiApp
    from .cli import DEFAULT_CONFIG
    from .config import load_settings

    vault = vault or default_vault()
    first_run = not (vault / ".convertwiki" / "config.yaml").exists()
    settings = load_settings(vault=vault)
    if first_run:
        (settings.data_dir / "config.yaml").write_text(DEFAULT_CONFIG, encoding="utf-8")
        welcome = settings.vault / "Welcome.md"
        if not welcome.exists():
            welcome.write_text("---\ntags: [start]\n---\n# Welcome\n\nThis is your ConvertWiki vault "
                               f"(`{settings.vault}`).\n\n- Drag files into **Importa** to convert them to Markdown\n"
                               "- Link notes with [[Getting Started]] and tag them with #ideas\n", encoding="utf-8")
    app = WikiApp(settings)
    port = free_port(settings.port, settings.host)
    url = f"http://{settings.host}:{port}/"
    print(f"ConvertWiki – vault: {settings.vault}\nWeb UI: {url}\nMCP endpoint: {url}mcp\n"
          "Close this window or press Ctrl+C to stop.", flush=True)
    if open_browser:
        def _open() -> None:
            time.sleep(1.2)
            webbrowser.open(url)

        threading.Thread(target=_open, daemon=True).start()
    api = create_api(app)
    app.start_background()  # automatic cloud sync / vault copy
    uvicorn.run(api, host=settings.host, port=port, log_level="warning")


def _utf8_stdio() -> None:
    """Windows consoles/pipes default to a legacy code page: force UTF-8 so ✓, accents and JSON never crash."""
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main() -> None:
    _utf8_stdio()
    if getattr(sys, "frozen", False):
        import multiprocessing

        multiprocessing.freeze_support()
    args = sys.argv[1:]
    if not args:
        run_desktop()
        return
    from .cli import main as cli_main

    cli_main(args)


if __name__ == "__main__":
    main()
