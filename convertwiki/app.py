"""Application container wiring every subsystem together (used by API, MCP server and CLI)."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from .config import Settings, load_settings
from .events import EventBus
from .integrations.mcp_client import MCPClientManager, tool_result_text
from .integrations.webhooks import WebhookManager
from .rag import ChunkerConfig, MarkdownChunker, chunk_stats
from .search import SearchIndex, SearchService, SearchStats
from .sync import AutoSyncService, SyncManager
from .vault import Vault, WikiBuilder


class WikiApp:
    def __init__(self, settings: Settings | None = None, *, webhook_sync: bool = False) -> None:
        self.settings = settings or load_settings()
        self.events = EventBus()
        self.vault = Vault(self.settings.vault, self.events)
        self.index = SearchIndex(self.vault)
        self.stats = SearchStats(self.settings.data_dir / "search_stats.sqlite")
        self.search = SearchService(self.index, self.stats)
        self.wiki = WikiBuilder(self.vault)
        self.sync = SyncManager(self.vault, self.settings)
        self.webhooks = WebhookManager(self.events, self.settings.data_dir / "webhooks.json",
                                       initial=self.settings.webhooks, synchronous=webhook_sync)
        self.mcp_clients = MCPClientManager(self.settings.mcp_servers)
        self.auto_sync = AutoSyncService(self.sync)

    def start_background(self) -> None:
        """Start background services (automatic cloud sync). Called by ``serve`` and the desktop launcher."""
        self.auto_sync.start()

    # ------------------------------------------------------------------ helpers shared by API/MCP
    def chunker(self, **overrides: Any) -> MarkdownChunker:
        c = self.settings.chunking
        cfg = ChunkerConfig(max_tokens=c.max_tokens, min_tokens=c.min_tokens, overlap_tokens=c.overlap_tokens,
                            include_breadcrumb=c.include_breadcrumb)
        for k, v in overrides.items():
            if v is not None and hasattr(cfg, k):
                setattr(cfg, k, v)
        return MarkdownChunker(cfg)

    def chunks(self, note_ids: list[str] | None = None, **overrides: Any) -> list[dict[str, Any]]:
        chunker = self.chunker(**overrides)
        notes = [self.vault.get(n) for n in note_ids] if note_ids else self.vault.notes()
        out = []
        for n in notes:
            for c in chunker.chunk_note(n):
                c.metadata.setdefault("folder", n.folder)
                c.metadata.setdefault("backlinks", len(self.vault._backlinks.get(n.id, ())))
                out.append(c.to_dict())
        return out

    def chunk_report(self, **overrides: Any) -> dict[str, Any]:
        chunker = self.chunker(**overrides)
        chunks = [c for n in self.vault.notes() for c in chunker.chunk_note(n)]
        return chunk_stats(chunks)

    def import_file(self, data: bytes, name: str, folder: str = "imported", **kw: Any):
        from .converters import import_into_vault

        return import_into_vault(self.vault, data, name, folder=folder, **kw)

    def import_url(self, url: str, folder: str = "imported"):
        import httpx

        r = httpx.get(url, follow_redirects=True, timeout=60, headers={"User-Agent": "ConvertWiki/0.1"})
        r.raise_for_status()
        name = url.rstrip("/").split("/")[-1].split("?")[0] or "page"
        ctype = r.headers.get("content-type", "").split(";")[0]
        if "." not in name or ctype == "text/html":
            import mimetypes

            ext = mimetypes.guess_extension(ctype) or ".html"
            name = f"{name.rsplit('.', 1)[0] if '.' in name else name}{'.html' if ctype == 'text/html' else ext}"
        return self.import_file(r.content, name, folder, extra_meta={"url": url})

    def capture_mcp_tool(self, server: str, tool: str, arguments: dict[str, Any], title: str,
                         folder: str = "mcp") -> Any:
        """Call a tool on an external MCP server and save the result as a note."""
        client = self.mcp_clients.get(server)
        result = client.call_tool(tool, arguments)
        body = tool_result_text(result)
        return self.vault.create(title, body, folder=folder,
                                 frontmatter={"source": f"mcp://{server}/{tool}", "arguments": arguments})

    @staticmethod
    def decode_payload(content_base64: str) -> bytes:
        return base64.b64decode(content_base64)

    def close(self) -> None:
        self.auto_sync.stop()
        self.webhooks.close()
        self.mcp_clients.close_all()
        self.stats.close()


def create_app_from_path(vault: str | Path | None = None, config: str | Path | None = None) -> WikiApp:
    return WikiApp(load_settings(config, vault))
