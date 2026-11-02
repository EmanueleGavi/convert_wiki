"""REST API + web UI + MCP Streamable-HTTP endpoint + incoming webhooks."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import __version__
from ..app import WikiApp
from ..converters import ConversionError, supported_formats
from ..integrations import ACTIONS, MCPServer, Webhook, handle_incoming, verify
from ..integrations.webhooks import SIGNATURE_HEADER, TIMESTAMP_HEADER
from ..sync import SyncError
from ..vault import VaultError, build_graph, graph_stats
from .events import EventBroadcaster

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


# ---------------------------------------------------------------------------- models
class NoteIn(BaseModel):
    content: str


class NoteCreate(BaseModel):
    title: str
    content: str = ""
    folder: str = ""
    tags: list[str] | None = None


class RenameIn(BaseModel):
    new_id: str
    update_links: bool = True


class AppendIn(BaseModel):
    text: str


class ClickIn(BaseModel):
    query_id: int | None = None
    note_id: str
    position: int | None = None


class WebhookIn(BaseModel):
    url: str
    events: list[str] = Field(default_factory=lambda: ["*"])
    secret: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    description: str = ""


class McpServerIn(BaseModel):
    name: str
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)


class McpCallIn(BaseModel):
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    save_as: str | None = None
    folder: str = "mcp"


class BuildWikiIn(BaseModel):
    link_mentions: bool = True
    related: bool = True
    moc: str | None = "tag"


class VaultCopyIn(BaseModel):
    folder: str | None = None          # remote folder for the copy (default "ConvertWiki Vault")
    auto_sync: bool = True
    interval: int | None = None        # seconds between automatic syncs (min 30)
    run_now: bool = True


class AutoSyncIn(BaseModel):
    enabled: bool = True
    interval: int | None = None


class ImportUrlIn(BaseModel):
    url: str
    folder: str = "imported"


# ---------------------------------------------------------------------------- factory
def create_api(app: WikiApp) -> FastAPI:
    api = FastAPI(title="ConvertWiki", version=__version__,
                  description="Obsidian-like markdown wiki with MCP, webhooks, conversion, sync, search analytics and RAG chunking")
    mcp = MCPServer(app)
    broadcaster = EventBroadcaster(app.events)
    api.state.broadcaster = broadcaster
    api.state.wiki = app
    api.state.mcp = mcp

    def auth(request: Request) -> None:
        token = app.settings.api_token
        if not token:
            return
        header = request.headers.get("authorization", "")
        if header != f"Bearer {token}" and request.query_params.get("token") != token:
            raise HTTPException(401, "invalid or missing API token")

    @api.exception_handler(VaultError)
    async def _vault_err(_: Request, exc: VaultError):
        return JSONResponse({"detail": str(exc)}, status_code=404 if "not found" in str(exc) else 400)

    @api.exception_handler(ConversionError)
    async def _conv_err(_: Request, exc: ConversionError):
        return JSONResponse({"detail": str(exc)}, status_code=415)

    @api.exception_handler(SyncError)
    async def _sync_err(_: Request, exc: SyncError):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    A = [Depends(auth)]

    # ------------------------------------------------------------ vault
    @api.get("/api/info", dependencies=A)
    def info() -> dict[str, Any]:
        return {"version": __version__, "vault": str(app.vault.root), "notes": len(app.vault),
                "index": app.index.stats(), "graph": graph_stats(app.vault)}

    @api.get("/api/notes", dependencies=A)
    def list_notes(folder: str | None = None, tag: str | None = None) -> list[dict[str, Any]]:
        out = []
        for n in app.vault.notes():
            if folder and not n.id.startswith(folder.strip("/") + "/"):
                continue
            if tag and tag not in n.tags:
                continue
            out.append(n.summary())
        return out

    @api.get("/api/tree", dependencies=A)
    def tree() -> dict[str, Any]:
        return app.vault.tree()

    @api.get("/api/tags", dependencies=A)
    def tags() -> dict[str, int]:
        return app.vault.tags()

    @api.get("/api/notes/{note_id:path}", dependencies=A)
    def get_note(note_id: str, track: bool = True) -> dict[str, Any]:
        n = app.vault.get(note_id)
        if track:
            app.stats.log_view(n.id, "ui")
        return {**n.summary(), "content": n.content, "frontmatter": n.frontmatter, "outlinks": n.outlinks,
                "unresolved": n.unresolved, "backlinks": app.vault.backlinks(n.id),
                "headings": [{"level": h.level, "text": h.text} for h in n.parsed.headings]}

    @api.put("/api/notes/{note_id:path}", dependencies=A)
    def put_note(note_id: str, body: NoteIn) -> dict[str, Any]:
        return app.vault.write(note_id, body.content).summary()

    @api.post("/api/notes", dependencies=A)
    def create_note(body: NoteCreate) -> dict[str, Any]:
        fm = {"tags": body.tags} if body.tags else None
        return app.vault.create(body.title, body.content, folder=body.folder, frontmatter=fm).summary()

    @api.post("/api/notes/{note_id:path}/append", dependencies=A)
    def append(note_id: str, body: AppendIn) -> dict[str, Any]:
        return app.vault.append(note_id, body.text).summary()

    @api.post("/api/notes/{note_id:path}/rename", dependencies=A)
    def rename(note_id: str, body: RenameIn) -> dict[str, Any]:
        return app.vault.rename(note_id, body.new_id, update_links=body.update_links).summary()

    @api.delete("/api/notes/{note_id:path}", dependencies=A)
    def delete(note_id: str) -> dict[str, Any]:
        app.vault.delete(note_id)
        return {"deleted": note_id}

    @api.get("/api/files/{path:path}", dependencies=A)
    def raw_file(path: str):
        p = (app.vault.root / path).resolve()
        if app.vault.root not in p.parents or not p.is_file():
            raise HTTPException(404, "file not found")
        return FileResponse(p)

    @api.get("/api/resolve", dependencies=A)
    def resolve(target: str, source: str | None = None) -> dict[str, Any]:
        rid = app.vault.resolve(target, source)
        if rid:
            return {"id": rid}
        att = next(app.vault.root.rglob(Path(target).name), None) if "/" not in target else app.vault.root / target
        if att and att.exists():
            return {"file": att.relative_to(app.vault.root).as_posix()}
        return {"id": None}

    # ------------------------------------------------------------ graph & wiki
    @api.get("/api/graph", dependencies=A)
    def graph(focus: str | None = None, depth: int = 1, tags: bool = False, unresolved: bool = False) -> dict[str, Any]:
        return build_graph(app.vault, focus=focus, depth=depth, include_tags=tags, include_unresolved=unresolved)

    @api.get("/api/graph/stats", dependencies=A)
    def gstats() -> dict[str, Any]:
        return graph_stats(app.vault)

    @api.get("/api/wiki/suggestions/{note_id:path}", dependencies=A)
    def suggestions(note_id: str, limit: int = 5) -> dict[str, Any]:
        return {"mentions": [s.to_dict() for s in app.wiki.unlinked_mentions(note_id)],
                "related": [s.to_dict() for s in app.wiki.related(note_id, limit)]}

    @api.post("/api/wiki/link-mentions", dependencies=A)
    def link_mentions(note_id: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        return {"links": [s.to_dict() for s in app.wiki.link_mentions(note_id, dry_run=dry_run)]}

    @api.post("/api/wiki/build", dependencies=A)
    def build_wiki(body: BuildWikiIn) -> dict[str, Any]:
        return app.wiki.build(link_mentions=body.link_mentions, related=body.related,
                              moc=None if body.moc in (None, "none") else body.moc)

    # ------------------------------------------------------------ search & stats
    @api.get("/api/search", dependencies=A)
    def search(request: Request, q: str, limit: int = 20, offset: int = 0, source: str = "api") -> dict[str, Any]:
        user = request.headers.get("x-user")
        return app.search.search(q, limit=limit, offset=offset, source=source, user=user)

    @api.get("/api/search/suggest", dependencies=A)
    def suggest(q: str, limit: int = 8) -> list[str]:
        return app.index.suggest(q, limit)

    @api.post("/api/search/click", dependencies=A)
    def click(body: ClickIn) -> dict[str, Any]:
        app.stats.log_click(body.query_id, body.note_id, body.position)
        return {"ok": True}

    @api.get("/api/stats/search", dependencies=A)
    def search_stats(days: int = 30) -> dict[str, Any]:
        return app.search.summary(days)

    @api.get("/api/stats/search/recent", dependencies=A)
    def recent(limit: int = 50) -> list[dict[str, Any]]:
        return app.stats.recent(limit)

    @api.get("/api/stats/search/export.csv", dependencies=A)
    def export_stats() -> PlainTextResponse:
        return PlainTextResponse(app.stats.export_csv(), media_type="text/csv",
                                 headers={"Content-Disposition": "attachment; filename=search_stats.csv"})

    @api.post("/api/index/rebuild", dependencies=A)
    def rebuild() -> dict[str, Any]:
        app.vault.reload()
        app.index.rebuild()
        return app.index.stats()

    # ------------------------------------------------------------ conversion
    @api.get("/api/convert/formats", dependencies=A)
    def formats() -> list[dict[str, Any]]:
        return supported_formats()

    @api.post("/api/convert", dependencies=A)
    async def convert_upload(file: UploadFile = File(...), save: bool = Form(True), folder: str = Form("imported")) -> dict[str, Any]:
        data = await file.read()
        name = file.filename or "upload.bin"
        if not save:
            from ..converters import convert_bytes

            res = convert_bytes(data, name, mime=file.content_type)
            return {"title": res.title, "markdown": res.markdown, "metadata": res.metadata,
                    "converter": res.converter, "warnings": res.warnings, "attachments": list(res.attachments)}
        note, res = app.import_file(data, name, folder)
        return {"note": note.summary(), "converter": res.converter, "warnings": res.warnings,
                "attachments": list(res.attachments)}

    @api.post("/api/convert/url", dependencies=A)
    def convert_url(body: ImportUrlIn) -> dict[str, Any]:
        note, res = app.import_url(body.url, body.folder)
        return {"note": note.summary(), "converter": res.converter, "warnings": res.warnings}

    # ------------------------------------------------------------ RAG
    @api.get("/api/rag/chunks", dependencies=A)
    def chunks(note_id: list[str] | None = Query(None), max_tokens: int | None = None, min_tokens: int | None = None,
               overlap_tokens: int | None = None, strategy: str | None = None) -> list[dict[str, Any]]:
        return app.chunks(note_id, max_tokens=max_tokens, min_tokens=min_tokens, overlap_tokens=overlap_tokens,
                          strategy=strategy)

    @api.get("/api/rag/export.jsonl", dependencies=A)
    def export_jsonl(max_tokens: int | None = None, overlap_tokens: int | None = None, strategy: str | None = None):
        def gen():
            for c in app.chunks(None, max_tokens=max_tokens, overlap_tokens=overlap_tokens, strategy=strategy):
                yield json.dumps(c, ensure_ascii=False) + "\n"

        return StreamingResponse(gen(), media_type="application/x-ndjson",
                                 headers={"Content-Disposition": "attachment; filename=chunks.jsonl"})

    @api.get("/api/rag/stats", dependencies=A)
    def rag_stats(max_tokens: int | None = None, overlap_tokens: int | None = None, strategy: str | None = None) -> dict[str, Any]:
        return app.chunk_report(max_tokens=max_tokens, overlap_tokens=overlap_tokens, strategy=strategy)

    # ------------------------------------------------------------ sync
    @api.get("/api/sync/targets", dependencies=A)
    def sync_targets() -> dict[str, Any]:
        return app.sync.targets()

    @api.post("/api/sync/{target}", dependencies=A)
    def sync_run(target: str, dry_run: bool = False) -> dict[str, Any]:
        return app.sync.run(target, dry_run=dry_run).to_dict()

    @api.get("/api/sync/history", dependencies=A)
    def sync_history(target: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        return app.sync.history(target, limit)

    @api.get("/api/sync/status", dependencies=A)
    def sync_status() -> dict[str, Any]:
        return app.auto_sync.status()

    def _run_in_background(target: str) -> None:
        threading.Thread(target=app.auto_sync.run_now, args=(target,), daemon=True, name=f"sync-{target}").start()

    @api.post("/api/sync/{target}/vault-copy", dependencies=A)
    def enable_vault_copy(target: str, body: VaultCopyIn) -> dict[str, Any]:
        """Create a copy of the vault in the cloud folder of ``target`` and keep it synchronised automatically."""
        cfg = app.sync.enable_vault_copy(target, folder=body.folder, auto_sync=body.auto_sync, interval=body.interval)
        if body.run_now:
            _run_in_background(target)  # backup + first full copy without blocking the request
        return {"target": target, "config": cfg, "started": body.run_now}

    @api.delete("/api/sync/{target}/vault-copy", dependencies=A)
    def disable_vault_copy(target: str) -> dict[str, Any]:
        return {"target": target, "config": app.sync.disable_vault_copy(target)}

    @api.post("/api/sync/{target}/auto", dependencies=A)
    def set_auto_sync(target: str, body: AutoSyncIn) -> dict[str, Any]:
        changes: dict[str, Any] = {"auto_sync": body.enabled}
        if body.interval:
            changes["interval"] = max(30, body.interval)
        cfg = app.sync.update_target(target, **changes)
        app.auto_sync.next_run.pop(target, None)
        return {"target": target, "config": cfg}

    # ------------------------------------------------------------ backups
    @api.get("/api/vault/backups", dependencies=A)
    def list_backups() -> list[dict[str, Any]]:
        return app.sync.backups()

    @api.post("/api/vault/backups", dependencies=A)
    def create_backup(label: str = "manual") -> dict[str, Any]:
        p = app.sync.backup(label)
        return {"name": p.name, "size": p.stat().st_size}

    @api.get("/api/vault/backups/{name}", dependencies=A)
    def download_backup(name: str):
        p = (app.sync.backup_dir / name).resolve()
        if p.parent != app.sync.backup_dir.resolve() or not p.is_file():
            raise HTTPException(404, "backup not found")
        return FileResponse(p, media_type="application/zip", filename=p.name)

    # ------------------------------------------------------------ live events (web UI auto-refresh)
    @api.get("/api/events", dependencies=A)
    async def events(request: Request) -> StreamingResponse:
        return StreamingResponse(broadcaster.stream(request.is_disconnected), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------ webhooks
    @api.get("/api/webhooks", dependencies=A)
    def hooks() -> list[dict[str, Any]]:
        return app.webhooks.list()

    @api.post("/api/webhooks", dependencies=A)
    def add_hook(body: WebhookIn) -> dict[str, Any]:
        return app.webhooks.add(Webhook(**body.model_dump())).public()

    @api.delete("/api/webhooks/{hook_id}", dependencies=A)
    def del_hook(hook_id: str) -> dict[str, Any]:
        if not app.webhooks.remove(hook_id):
            raise HTTPException(404, "webhook not found")
        return {"deleted": hook_id}

    @api.post("/api/webhooks/{hook_id}/test", dependencies=A)
    def test_hook(hook_id: str) -> dict[str, Any]:
        if hook_id not in app.webhooks.hooks:
            raise HTTPException(404, "webhook not found")
        return app.webhooks.send_test(hook_id)

    @api.get("/api/webhooks/deliveries", dependencies=A)
    def deliveries() -> list[dict[str, Any]]:
        return list(app.webhooks.deliveries)

    @api.post("/hooks/{action}")
    async def incoming(action: str, request: Request) -> dict[str, Any]:
        """Incoming webhook. Authenticated by HMAC signature (webhook_secret) or API token."""
        body = await request.body()
        secret = app.settings.webhook_secret
        if secret:
            if not verify(secret, request.headers.get(TIMESTAMP_HEADER), body, request.headers.get(SIGNATURE_HEADER)):
                raise HTTPException(401, "invalid webhook signature")
        else:
            auth(request)
        if action not in ACTIONS:
            raise HTTPException(404, f"unknown action; available: {', '.join(ACTIONS)}")
        try:
            payload = json.loads(body or b"{}")
        except json.JSONDecodeError as e:
            raise HTTPException(400, "invalid JSON") from e
        try:
            return handle_incoming(app, action, payload)
        except (KeyError, ValueError) as e:
            raise HTTPException(400, f"bad payload: {e}") from e

    # ------------------------------------------------------------ MCP (server + clients)
    @api.post("/mcp", dependencies=A)
    async def mcp_http(request: Request) -> Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, 400)
        sid = request.headers.get("mcp-session-id")
        result, new_sid, status = mcp.handle_http(body, sid)
        headers = {"Mcp-Session-Id": new_sid} if new_sid else {}
        if status == 202:
            return Response(status_code=202, headers=headers)
        return JSONResponse(result, status_code=status, headers=headers)

    @api.get("/mcp")
    def mcp_get() -> Response:
        return Response(status_code=405, headers={"Allow": "POST, DELETE"})

    @api.delete("/mcp", dependencies=A)
    def mcp_delete(request: Request) -> Response:
        mcp.sessions.discard(request.headers.get("mcp-session-id", ""))
        return Response(status_code=204)

    @api.get("/api/mcp/tools", dependencies=A)
    def mcp_tools() -> list[dict[str, Any]]:
        return [t.spec() for t in mcp.tools.values()]

    @api.get("/api/mcp/servers", dependencies=A)
    def mcp_servers() -> list[dict[str, Any]]:
        return app.mcp_clients.servers()

    @api.post("/api/mcp/servers", dependencies=A)
    def add_mcp_server(body: McpServerIn) -> dict[str, Any]:
        cfg = {k: v for k, v in body.model_dump().items() if v and k != "name"}
        app.mcp_clients.add_server(body.name, cfg)
        return {"added": body.name}

    @api.delete("/api/mcp/servers/{name}", dependencies=A)
    def remove_mcp_server(name: str) -> dict[str, Any]:
        app.mcp_clients.remove_server(name)
        return {"removed": name}

    @api.get("/api/mcp/servers/{name}/tools", dependencies=A)
    def remote_tools(name: str) -> list[dict[str, Any]]:
        try:
            return app.mcp_clients.get(name).list_tools()
        except Exception as e:
            raise HTTPException(502, str(e)) from e

    @api.post("/api/mcp/servers/{name}/call", dependencies=A)
    def remote_call(name: str, body: McpCallIn) -> dict[str, Any]:
        try:
            if body.save_as:
                return {"note": app.capture_mcp_tool(name, body.tool, body.arguments, body.save_as, body.folder).summary()}
            return app.mcp_clients.get(name).call_tool(body.tool, body.arguments)
        except Exception as e:
            raise HTTPException(502, str(e)) from e

    # ------------------------------------------------------------ UI
    if WEB_DIR.exists():
        api.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

        @api.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(WEB_DIR / "index.html")

    return api
