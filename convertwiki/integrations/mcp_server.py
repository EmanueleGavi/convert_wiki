"""Model Context Protocol server exposing the wiki to AI agents.

Transports:
* **stdio** – ``convertwiki mcp`` (newline-delimited JSON-RPC, for Claude Desktop / Claude Code / IDEs)
* **Streamable HTTP** – ``POST /mcp`` on the API server (JSON responses, ``Mcp-Session-Id`` sessions)

Exposes tools (search, read/write notes, graph, wiki building, conversion, RAG chunks, statistics, sync,
calls to other MCP servers), ``note://`` resources and prompts.
"""

from __future__ import annotations

import base64
import json
import logging
import sys
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from .. import __version__
from ..vault import build_graph, graph_stats

log = logging.getLogger(__name__)
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


@dataclass
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    handler: Callable[..., Any]
    read_only: bool = True

    def spec(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "inputSchema": self.schema,
                "annotations": {"readOnlyHint": self.read_only}}


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or []}


S = {"type": "string"}
I = {"type": "integer"}
B = {"type": "boolean"}


class MCPServer:
    def __init__(self, app) -> None:
        self.app = app
        self.tools: dict[str, Tool] = {}
        self.sessions: set[str] = set()
        self._register()

    # ------------------------------------------------------------------ tools
    def _register(self) -> None:
        a = self.app
        t = self._tool
        t("search_notes", "Full-text search (BM25F) over the wiki. Supports \"phrases\", -exclude, OR, tag:, folder:, title:, prefix*.",
          _obj({"query": S, "limit": I}, ["query"]),
          lambda query, limit=10: a.search.search(query, limit=limit, source="mcp"))
        t("read_note", "Read a note (markdown, front matter, links, backlinks).", _obj({"id": S}, ["id"]), self._read_note)
        t("list_notes", "List notes, optionally filtered by folder or tag.", _obj({"folder": S, "tag": S, "limit": I}),
          self._list_notes)
        t("create_note", "Create a new note.", _obj({"title": S, "content": S, "folder": S,
                                                      "tags": {"type": "array", "items": S}}, ["title"]),
          self._create_note, read_only=False)
        t("write_note", "Create or overwrite a note by id (vault path without .md).", _obj({"id": S, "content": S}, ["id", "content"]),
          lambda id, content: a.vault.write(id, content).summary(), read_only=False)
        t("append_to_note", "Append markdown to an existing note.", _obj({"id": S, "text": S}, ["id", "text"]),
          lambda id, text: a.vault.append(id, text).summary(), read_only=False)
        t("rename_note", "Rename/move a note and update every wikilink pointing to it.", _obj({"id": S, "new_id": S}, ["id", "new_id"]),
          lambda id, new_id: a.vault.rename(id, new_id).summary(), read_only=False)
        t("get_backlinks", "Notes linking to the given note.", _obj({"id": S}, ["id"]),
          lambda id: {"id": id, "backlinks": a.vault.backlinks(id)})
        t("get_graph", "Link graph (nodes/edges). Optional focus note and depth for a local graph.",
          _obj({"focus": S, "depth": I, "include_tags": B}),
          lambda focus=None, depth=1, include_tags=False: build_graph(a.vault, focus=focus, depth=depth, include_tags=include_tags))
        t("graph_stats", "Wiki graph statistics: hubs, orphans, components, density.", _obj({}), lambda: graph_stats(a.vault))
        t("list_tags", "All tags with usage counts.", _obj({}), lambda: a.vault.tags())
        t("suggest_links", "Suggest links for a note: unlinked mentions and similar notes.", _obj({"id": S, "limit": I}, ["id"]),
          lambda id, limit=5: {"mentions": [s.to_dict() for s in a.wiki.unlinked_mentions(id)],
                               "related": [s.to_dict() for s in a.wiki.related(id, limit)]})
        t("build_wiki", "Turn the vault into an interlinked wiki: link mentions, add Related sections, build MOC index notes.",
          _obj({"link_mentions": B, "related": B, "moc": {"type": "string", "enum": ["tag", "folder", "none"]}}),
          lambda link_mentions=True, related=True, moc="tag": a.wiki.build(link_mentions=link_mentions, related=related,
                                                                          moc=None if moc == "none" else moc),
          read_only=False)
        t("convert_document", "Convert a file (base64 content or URL) to markdown and store it as a note.",
          _obj({"name": S, "content_base64": S, "url": S, "folder": S, "save": B}), self._convert, read_only=False)
        t("get_chunks", "RAG-ready chunks for notes (heading-aware, token-budgeted, with metadata).",
          _obj({"ids": {"type": "array", "items": S}, "max_tokens": I, "overlap_tokens": I,
                "strategy": {"type": "string", "enum": ["markdown", "fixed", "sentence"]}}),
          lambda ids=None, max_tokens=None, overlap_tokens=None, strategy=None: a.chunks(
              ids, max_tokens=max_tokens, overlap_tokens=overlap_tokens, strategy=strategy))
        t("search_stats", "Search analytics: volume, zero-result queries, CTR, latency, top queries/notes.",
          _obj({"days": I}), lambda days=30: a.search.summary(days))
        t("sync_run", "Run a configured cloud sync target (Google Drive, OneDrive/SharePoint, Zoho WorkDrive).",
          _obj({"target": S, "dry_run": B}, ["target"]),
          lambda target, dry_run=False: a.sync.run(target, dry_run=dry_run).to_dict(), read_only=False)
        t("list_sync_targets", "Configured sync targets.", _obj({}), lambda: a.sync.targets())
        t("call_external_mcp", "Call a tool on another configured MCP server; optionally save the result as a note.",
          _obj({"server": S, "tool": S, "arguments": {"type": "object"}, "save_as": S}, ["server", "tool"]),
          self._call_external, read_only=False)

    def _tool(self, name: str, desc: str, schema: dict[str, Any], handler: Callable[..., Any], read_only: bool = True) -> None:
        self.tools[name] = Tool(name, desc, schema, handler, read_only)

    def _read_note(self, id: str) -> dict[str, Any]:
        n = self.app.vault.get(id)
        self.app.stats.log_view(n.id, "mcp")
        return {**n.summary(), "content": n.content, "frontmatter": n.frontmatter, "outlinks": n.outlinks,
                "unresolved": n.unresolved, "backlinks": self.app.vault.backlinks(n.id),
                "headings": [h.text for h in n.parsed.headings]}

    def _list_notes(self, folder: str | None = None, tag: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        out = []
        for n in self.app.vault.notes():
            if folder and not n.id.startswith(folder.strip("/") + "/"):
                continue
            if tag and tag.lstrip("#") not in n.tags:
                continue
            out.append(n.summary())
        return out[:limit]

    def _create_note(self, title: str, content: str = "", folder: str = "", tags: list[str] | None = None) -> dict[str, Any]:
        fm = {"tags": tags} if tags else None
        return self.app.vault.create(title, content, folder=folder, frontmatter=fm).summary()

    def _convert(self, name: str | None = None, content_base64: str | None = None, url: str | None = None,
                 folder: str = "imported", save: bool = True) -> dict[str, Any]:
        from ..converters import convert_bytes

        if url:
            note, res = self.app.import_url(url, folder)
            return {"note": note.summary(), "converter": res.converter, "warnings": res.warnings}
        if not (name and content_base64):
            raise ValueError("provide url, or name + content_base64")
        data = base64.b64decode(content_base64)
        if not save:
            res = convert_bytes(data, name)
            return {"markdown": res.markdown, "title": res.title, "converter": res.converter, "warnings": res.warnings}
        note, res = self.app.import_file(data, name, folder)
        return {"note": note.summary(), "converter": res.converter, "warnings": res.warnings}

    def _call_external(self, server: str, tool: str, arguments: dict[str, Any] | None = None,
                       save_as: str | None = None) -> Any:
        from .mcp_client import tool_result_text

        if save_as:
            return self.app.capture_mcp_tool(server, tool, arguments or {}, save_as).summary()
        res = self.app.mcp_clients.get(server).call_tool(tool, arguments or {})
        return {"text": tool_result_text(res), "isError": res.get("isError", False)}

    # ------------------------------------------------------------------ protocol
    def handle(self, msg: dict[str, Any], session_id: str | None = None) -> dict[str, Any] | None:
        """Process one JSON-RPC message. Returns the response (or None for notifications)."""
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method is None:
            return None  # a response from the client; ignore
        try:
            result = self._dispatch(method, params)
        except _RpcError as e:
            return None if mid is None else {"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": str(e)}}
        except Exception as e:  # unexpected server error
            log.exception("MCP method %s failed", method)
            return None if mid is None else {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}
        if mid is None:
            return None
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return {"protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False},
                                     "prompts": {"listChanged": False}, "logging": {}},
                    "serverInfo": {"name": "convertwiki", "title": "ConvertWiki", "version": __version__},
                    "instructions": "Markdown knowledge base. Use search_notes to find notes, read_note to open them "
                                    "and get_chunks for RAG-ready passages. Notes link with [[wikilinks]]."}
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return {}
        if method == "logging/setLevel":
            return {}
        if method == "tools/list":
            return {"tools": [t.spec() for t in self.tools.values()]}
        if method == "tools/call":
            name = params.get("name")
            tool = self.tools.get(name)
            if not tool:
                raise _RpcError(-32602, f"unknown tool: {name}")
            try:
                data = tool.handler(**(params.get("arguments") or {}))
            except TypeError as e:
                return {"content": [{"type": "text", "text": f"Invalid arguments: {e}"}], "isError": True}
            except Exception as e:
                return {"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True}
            text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2, default=str)
            result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": False}
            if isinstance(data, dict):
                result["structuredContent"] = json.loads(json.dumps(data, default=str))
            return result
        if method == "resources/list":
            return {"resources": [{"uri": f"note://{n.id}", "name": n.title, "mimeType": "text/markdown",
                                   "description": ", ".join(f"#{t}" for t in n.tags) or None}
                                  for n in self.app.vault.notes()]}
        if method == "resources/templates/list":
            return {"resourceTemplates": [{"uriTemplate": "note://{id}", "name": "Wiki note", "mimeType": "text/markdown"},
                                          {"uriTemplate": "search://{query}", "name": "Search results",
                                           "mimeType": "application/json"}]}
        if method == "resources/read":
            uri = params.get("uri", "")
            if uri.startswith("note://"):
                n = self.app.vault.get(uri[len("note://"):])
                return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": n.content}]}
            if uri.startswith("search://"):
                res = self.app.search.search(uri[len("search://"):], source="mcp")
                return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(res)}]}
            raise _RpcError(-32002, f"resource not found: {uri}")
        if method == "prompts/list":
            return {"prompts": [
                {"name": "answer_from_wiki", "description": "Answer a question using wiki search results with citations",
                 "arguments": [{"name": "question", "required": True}]},
                {"name": "summarize_note", "description": "Summarize a note and its linked notes",
                 "arguments": [{"name": "id", "required": True}]},
            ]}
        if method == "prompts/get":
            return self._prompt(params.get("name"), params.get("arguments") or {})
        if method == "completion/complete":
            value = (params.get("argument") or {}).get("value", "")
            return {"completion": {"values": self.app.index.suggest(value, 20), "hasMore": False}}
        raise _RpcError(-32601, f"method not found: {method}")

    def _prompt(self, name: str | None, args: dict[str, Any]) -> dict[str, Any]:
        if name == "answer_from_wiki":
            q = args.get("question", "")
            hits = self.app.search.search(q, limit=5, source="mcp")["hits"]
            context = []
            for h in hits:
                n = self.app.vault.get(h["id"])
                context.append(f"### [[{n.id}]]\n{n.parsed.body[:3000]}")
            text = (f"Answer the question using only the wiki notes below. Cite notes as [[note id]].\n\n"
                    f"Question: {q}\n\n" + "\n\n".join(context))
            return {"description": "Wiki-grounded answer", "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
        if name == "summarize_note":
            n = self.app.vault.get(args.get("id", ""))
            linked = "\n".join(f"- [[{o}]]" for o in n.outlinks)
            text = f"Summarize this note in 5 bullet points, then list related topics.\n\n{n.content}\n\nLinked notes:\n{linked}"
            return {"description": "Note summary", "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
        raise _RpcError(-32602, f"unknown prompt: {name}")

    # ------------------------------------------------------------------ transports
    def handle_http(self, body: Any, session_id: str | None) -> tuple[Any, str | None, int]:
        """Streamable-HTTP helper: returns (response_body, session_id, status)."""
        messages = body if isinstance(body, list) else [body]
        new_session = None
        if any(isinstance(m, dict) and m.get("method") == "initialize" for m in messages):
            new_session = uuid.uuid4().hex
            self.sessions.add(new_session)
        responses = [r for m in messages if isinstance(m, dict) for r in [self.handle(m, session_id)] if r is not None]
        if not responses:
            return None, new_session, 202
        return (responses if isinstance(body, list) else responses[0]), new_session, 200

    def serve_stdio(self, stdin=None, stdout=None) -> None:
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                stdout.write(json.dumps({"jsonrpc": "2.0", "id": None,
                                         "error": {"code": -32700, "message": "parse error"}}) + "\n")
                stdout.flush()
                continue
            batch = msg if isinstance(msg, list) else [msg]
            out = [r for m in batch for r in [self.handle(m)] if r is not None]
            if out:
                stdout.write(json.dumps(out if isinstance(msg, list) else out[0], ensure_ascii=False, default=str) + "\n")
                stdout.flush()


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
