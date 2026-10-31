import io
import json
import sys
import time

import httpx
from fastapi.testclient import TestClient

from convertwiki.api import create_api
from convertwiki.integrations import MCPServer, StdioMCPClient, Webhook, WebhookManager, sign, verify
from convertwiki.events import EventBus


def test_mcp_server_protocol(app):
    s = MCPServer(app)
    init = s.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["serverInfo"]["name"] == "convertwiki"
    assert s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    tools = s.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    names = {t["name"] for t in tools}
    assert {"search_notes", "read_note", "create_note", "get_graph", "convert_document", "get_chunks",
            "search_stats", "sync_run", "build_wiki", "call_external_mcp"} <= names
    res = s.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "search_notes", "arguments": {"query": "memory"}}})["result"]
    assert res["structuredContent"]["hits"][0]["id"] == "Rust"
    res = s.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "create_note", "arguments": {"title": "From Agent", "content": "hi", "tags": ["ai"]}}})["result"]
    assert not res["isError"] and "From Agent" in app.vault
    bad = s.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "read_note", "arguments": {"id": "nope"}}})
    assert bad["result"]["isError"]
    rl = s.handle({"jsonrpc": "2.0", "id": 6, "method": "resources/list"})["result"]["resources"]
    assert any(r["uri"] == "note://Python" for r in rl)
    rr = s.handle({"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "note://Python"}})
    assert "Python is a programming" in rr["result"]["contents"][0]["text"]
    pr = s.handle({"jsonrpc": "2.0", "id": 8, "method": "prompts/get", "params": {"name": "answer_from_wiki", "arguments": {"question": "memory safety"}}})
    assert "[[Rust]]" in pr["result"]["messages"][0]["content"]["text"]
    err = s.handle({"jsonrpc": "2.0", "id": 9, "method": "nope"})
    assert err["error"]["code"] == -32601
    assert app.stats.summary()["by_source"]["mcp"] >= 1


def test_mcp_stdio_transport(app):
    s = MCPServer(app)
    inp = io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\nnot json\n[{"jsonrpc":"2.0","id":2,"method":"tools/list"}]\n')
    out = io.StringIO()
    s.serve_stdio(inp, out)
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert lines[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert lines[1]["error"]["code"] == -32700
    assert isinstance(lines[2], list) and lines[2][0]["result"]["tools"]


def test_mcp_client_against_own_stdio_server(vault_dir):
    client = StdioMCPClient(sys.executable, ["-m", "convertwiki.cli", "--vault", str(vault_dir), "mcp"], timeout=30)
    try:
        client.initialize()
        assert client.server_info["name"] == "convertwiki"
        tools = client.list_tools()
        assert any(t["name"] == "search_notes" for t in tools)
        res = client.call_tool("read_note", {"id": "Rust"})
        assert "memory safety" in res["content"][0]["text"]
    finally:
        client.close()


def test_webhook_signature_and_delivery():
    received = []

    def handler(req: httpx.Request):
        received.append(req)
        return httpx.Response(200)

    bus = EventBus()
    wm = WebhookManager(bus, client=httpx.Client(transport=httpx.MockTransport(handler)), synchronous=True)
    wm.add(Webhook(url="https://hook/a", events=["note.*"], secret="s3cret"), persist=False)
    wm.add(Webhook(url="https://hook/b", events=["sync.completed"]), persist=False)
    bus.emit("note.created", {"id": "X"})
    assert len(received) == 1
    req = received[0]
    body = req.content
    assert json.loads(body)["data"] == {"id": "X"}
    assert verify("s3cret", req.headers["X-ConvertWiki-Timestamp"], body, req.headers["X-ConvertWiki-Signature"])
    assert not verify("wrong", req.headers["X-ConvertWiki-Timestamp"], body, req.headers["X-ConvertWiki-Signature"])
    assert wm.deliveries[0]["ok"]


def test_webhook_retries_on_5xx():
    attempts = []

    def handler(req):
        attempts.append(1)
        return httpx.Response(503 if len(attempts) < 3 else 200)

    bus = EventBus()
    wm = WebhookManager(bus, client=httpx.Client(transport=httpx.MockTransport(handler)), synchronous=True, max_retries=3)
    wm.add(Webhook(url="https://x"), persist=False)
    bus.emit("anything", {})
    assert len(attempts) == 3 and wm.deliveries[0]["ok"]


def test_rest_api(app):
    c = TestClient(create_api(app))
    assert c.get("/api/info").json()["notes"] == 3
    assert c.get("/api/notes/Python").json()["backlinks"] == []
    assert c.get("/api/notes/Rust").json()["backlinks"] == ["Python"]
    r = c.post("/api/notes", json={"title": "API Note", "content": "body text", "folder": "x"}).json()
    assert r["id"] == "x/API Note"
    assert c.put("/api/notes/x/API Note", json={"content": "# API Note\n\nupdated [[Rust]]"}).status_code == 200
    assert "x/API Note" in c.get("/api/notes/Rust").json()["backlinks"]
    assert c.post("/api/notes/x/API Note/rename", json={"new_id": "y/Renamed"}).json()["id"] == "y/Renamed"
    assert c.get("/api/notes/missing").status_code == 404
    s = c.get("/api/search", params={"q": "memory"}).json()
    assert s["hits"][0]["id"] == "Rust"
    assert c.post("/api/search/click", json={"query_id": s["query_id"], "note_id": "Rust", "position": 0}).json()["ok"]
    stats = c.get("/api/stats/search").json()
    assert stats["click_through_rate"] == 1.0
    assert c.get("/api/graph").json()["edges"]
    assert c.get("/api/graph/stats").json()["notes"] == 4
    up = c.post("/api/convert", files={"file": ("t.csv", b"a,b\n1,2\n", "text/csv")}, data={"folder": "imp"}).json()
    assert up["note"]["id"] == "imp/t" and up["converter"] == "csv"
    prev = c.post("/api/convert", files={"file": ("t.json", b'{"a":1}', "application/json")}, data={"save": "false"}).json()
    assert "| a | 1 |" in prev["markdown"]
    assert c.post("/api/convert", files={"file": ("x.bin", b"\x00\xff" * 50, "application/octet-stream")}).status_code == 415
    chunks = c.get("/api/rag/chunks", params={"note_id": "projects/Roadmap", "max_tokens": 64}).json()
    assert chunks and chunks[0]["heading_path"][0] == "Roadmap"
    jsonl = c.get("/api/rag/export.jsonl").text.strip().splitlines()
    assert len(jsonl) >= 4 and json.loads(jsonl[0])["note_id"]
    assert c.get("/api/rag/stats").json()["chunks"] >= 4
    assert c.post("/api/wiki/build", json={"moc": "folder"}).json()["mentions_linked"] >= 2
    assert {f["name"] for f in c.get("/api/convert/formats").json()} >= {"pdf", "docx"}
    assert c.get("/").status_code == 200
    assert c.get("/static/app.js").status_code == 200


def test_mcp_http_endpoint(app):
    c = TestClient(create_api(app))
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    sid = r.headers["mcp-session-id"]
    assert r.json()["result"]["protocolVersion"]
    assert c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                  headers={"Mcp-Session-Id": sid}).status_code == 202
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                             "params": {"name": "get_backlinks", "arguments": {"id": "Rust"}}}, headers={"Mcp-Session-Id": sid})
    assert r.json()["result"]["structuredContent"]["backlinks"] == ["Python"]


def test_mcp_http_client_against_api(app):
    from convertwiki.integrations import HttpMCPClient

    tc = TestClient(create_api(app))
    client = HttpMCPClient("http://testserver/mcp", client=tc)
    client.initialize()
    assert client.session_id
    assert any(t["name"] == "list_tags" for t in client.list_tools())


def test_incoming_webhooks_and_auth(app):
    app.settings.webhook_secret = "whsec"
    c = TestClient(create_api(app))
    body = json.dumps({"title": "Inbox item", "content": "from zapier", "tags": ["inbox"]}).encode()
    ts = str(int(time.time()))
    r = c.post("/hooks/create_note", content=body, headers={"X-ConvertWiki-Timestamp": ts,
                                                             "X-ConvertWiki-Signature": sign("whsec", ts, body)})
    assert r.status_code == 200 and r.json()["note"]["id"] == "inbox/Inbox item"
    bad = c.post("/hooks/create_note", content=body, headers={"X-ConvertWiki-Timestamp": ts, "X-ConvertWiki-Signature": "sha256=00"})
    assert bad.status_code == 401
    app.settings.api_token = "tok"
    assert c.get("/api/info").status_code == 401
    assert c.get("/api/info", headers={"Authorization": "Bearer tok"}).status_code == 200


def test_outgoing_webhooks_via_api(app):
    received = []
    app.webhooks.client = httpx.Client(transport=httpx.MockTransport(lambda r: received.append(r) or httpx.Response(204)))
    c = TestClient(create_api(app))
    hook = c.post("/api/webhooks", json={"url": "https://hook", "events": ["note.created"], "secret": "x"}).json()
    assert hook["secret"] == "***"
    c.post("/api/notes", json={"title": "Triggers hook"})
    assert received and json.loads(received[-1].content)["event"] == "note.created"
    assert c.post(f"/api/webhooks/{hook['id']}/test").json()["status"] == 204
    assert c.get("/api/webhooks/deliveries").json()
    assert c.delete(f"/api/webhooks/{hook['id']}").status_code == 200
