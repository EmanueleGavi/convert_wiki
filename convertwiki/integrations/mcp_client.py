"""Model Context Protocol client: talk to external MCP servers (stdio or Streamable HTTP).

Configured in ``mcp_servers`` settings::

    mcp_servers:
      filesystem: {command: npx, args: ["-y", "@modelcontextprotocol/server-filesystem", "/data"]}
      remote:     {url: "https://example.com/mcp", headers: {Authorization: "Bearer ..."}}
"""

from __future__ import annotations

import itertools
import json
import os
import queue
import subprocess
import threading
from typing import Any

import httpx

PROTOCOL_VERSION = "2025-06-18"
from .. import __version__

CLIENT_INFO = {"name": "convertwiki", "version": __version__}


class MCPError(Exception):
    pass


class _BaseClient:
    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        self.initialized = False

    def _send(self, message: dict[str, Any], expect_response: bool) -> dict[str, Any] | None:  # pragma: no cover
        raise NotImplementedError

    def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if not self.initialized and method != "initialize":
            self.initialize()
        msg = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params or {}}
        resp = self._send(msg, True)
        if resp is None:
            raise MCPError(f"no response to {method}")
        if "error" in resp:
            err = resp["error"]
            raise MCPError(f"{method}: {err.get('message')} ({err.get('code')})")
        return resp.get("result")

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}}, False)

    def initialize(self) -> dict[str, Any]:
        result = self.request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                             "clientInfo": CLIENT_INFO})
        self.server_info = result.get("serverInfo", {})
        self.capabilities = result.get("capabilities", {})
        self.initialized = True
        self.notify("notifications/initialized")
        return result

    # ---- convenience --------------------------------------------------------
    def list_tools(self) -> list[dict[str, Any]]:
        tools, cursor = [], None
        while True:
            res = self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(res.get("tools", []))
            cursor = res.get("nextCursor")
            if not cursor:
                return tools

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}})

    def list_resources(self) -> list[dict[str, Any]]:
        return self.request("resources/list", {}).get("resources", [])

    def read_resource(self, uri: str) -> dict[str, Any]:
        return self.request("resources/read", {"uri": uri})

    def list_prompts(self) -> list[dict[str, Any]]:
        return self.request("prompts/list", {}).get("prompts", [])

    def close(self) -> None:
        pass


class StdioMCPClient(_BaseClient):
    def __init__(self, command: str, args: list[str] | None = None, env: dict[str, str] | None = None,
                 cwd: str | None = None, timeout: float = 60) -> None:
        super().__init__()
        self.timeout = timeout
        self.proc = subprocess.Popen([command, *(args or [])], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, env={**os.environ, **(env or {})}, cwd=cwd,
                                     text=True, encoding="utf-8", bufsize=1)
        self._pending: dict[Any, queue.Queue[dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self.notifications: list[dict[str, Any]] = []
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()

    def _reader(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "id" in msg and ("result" in msg or "error" in msg):
                q = self._pending.pop(msg["id"], None)
                if q:
                    q.put(msg)
            elif "method" in msg and "id" in msg:  # server -> client request (e.g. ping)
                reply = {"jsonrpc": "2.0", "id": msg["id"], "result": {}}
                if msg["method"] != "ping":
                    reply = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "not supported"}}
                self._write(reply)
            else:
                self.notifications.append(msg)

    def _drain_stderr(self) -> None:
        assert self.proc.stderr is not None
        for _ in self.proc.stderr:
            pass

    def _write(self, msg: dict[str, Any]) -> None:
        with self._lock:
            assert self.proc.stdin is not None
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()

    def _send(self, message: dict[str, Any], expect_response: bool) -> dict[str, Any] | None:
        if self.proc.poll() is not None:
            raise MCPError(f"MCP server exited with code {self.proc.returncode}")
        q: queue.Queue[dict[str, Any]] | None = None
        if expect_response:
            q = queue.Queue()
            self._pending[message["id"]] = q
        self._write(message)
        if q is None:
            return None
        try:
            return q.get(timeout=self.timeout)
        except queue.Empty as e:
            raise MCPError(f"timeout waiting for {message.get('method')}") from e

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class HttpMCPClient(_BaseClient):
    """Streamable HTTP transport (JSON or SSE responses, Mcp-Session-Id handling)."""

    def __init__(self, url: str, headers: dict[str, str] | None = None, timeout: float = 60,
                 client: httpx.Client | None = None) -> None:
        super().__init__()
        self.url = url
        self.headers = headers or {}
        self.client = client or httpx.Client(timeout=timeout)
        self.session_id: str | None = None

    def _send(self, message: dict[str, Any], expect_response: bool) -> dict[str, Any] | None:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": PROTOCOL_VERSION, **self.headers}
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        r = self.client.post(self.url, json=message, headers=headers)
        if r.headers.get("mcp-session-id"):
            self.session_id = r.headers["mcp-session-id"]
        if r.status_code == 202 or not expect_response:
            return None
        if r.status_code >= 400:
            raise MCPError(f"HTTP {r.status_code}: {r.text[:300]}")
        ctype = r.headers.get("content-type", "")
        if "text/event-stream" in ctype:
            for block in r.text.split("\n\n"):
                data = "\n".join(ln[5:].lstrip() for ln in block.split("\n") if ln.startswith("data:"))
                if not data:
                    continue
                msg = json.loads(data)
                if msg.get("id") == message.get("id"):
                    return msg
            raise MCPError("no matching response in event stream")
        return r.json()

    def close(self) -> None:
        if self.session_id:
            try:
                self.client.delete(self.url, headers={"Mcp-Session-Id": self.session_id, **self.headers})
            except httpx.HTTPError:
                pass


def tool_result_text(result: dict[str, Any]) -> str:
    """Flatten an MCP ``tools/call`` result into markdown text."""
    parts = []
    for c in result.get("content", []):
        if c.get("type") == "text":
            parts.append(c.get("text", ""))
        elif c.get("type") == "resource":
            res = c.get("resource", {})
            parts.append(res.get("text") or f"[resource]({res.get('uri')})")
        elif c.get("type") == "resource_link":
            parts.append(f"[{c.get('name') or c.get('uri')}]({c.get('uri')})")
        elif c.get("type") == "image":
            parts.append(f"*(image {c.get('mimeType')})*")
    if not parts and result.get("structuredContent") is not None:
        parts.append("```json\n" + json.dumps(result["structuredContent"], indent=2, ensure_ascii=False) + "\n```")
    return "\n\n".join(parts)


class MCPClientManager:
    def __init__(self, servers: dict[str, dict[str, Any]] | None = None) -> None:
        self.config = dict(servers or {})
        self._clients: dict[str, _BaseClient] = {}
        self._lock = threading.Lock()

    def add_server(self, name: str, cfg: dict[str, Any]) -> None:
        with self._lock:
            old = self._clients.pop(name, None)
            if old:
                old.close()
            self.config[name] = cfg

    def remove_server(self, name: str) -> None:
        with self._lock:
            c = self._clients.pop(name, None)
            if c:
                c.close()
            self.config.pop(name, None)

    def servers(self) -> list[dict[str, Any]]:
        return [{"name": n, "transport": "http" if c.get("url") else "stdio",
                 "target": c.get("url") or " ".join([c.get("command", ""), *c.get("args", [])]),
                 "connected": n in self._clients} for n, c in self.config.items()]

    def get(self, name: str) -> _BaseClient:
        with self._lock:
            if name in self._clients:
                return self._clients[name]
            cfg = self.config.get(name)
            if not cfg:
                raise MCPError(f"unknown MCP server: {name}")
            client: _BaseClient
            if cfg.get("url"):
                client = HttpMCPClient(cfg["url"], cfg.get("headers"), cfg.get("timeout", 60))
            else:
                client = StdioMCPClient(cfg["command"], cfg.get("args"), cfg.get("env"), cfg.get("cwd"), cfg.get("timeout", 60))
            client.initialize()
            self._clients[name] = client
            return client

    def close_all(self) -> None:
        with self._lock:
            for c in self._clients.values():
                c.close()
            self._clients.clear()
