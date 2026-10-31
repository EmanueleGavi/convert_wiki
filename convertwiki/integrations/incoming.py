"""Incoming webhook actions: let external systems (Zapier, Make, n8n, CI, chat bots...) drive the wiki."""

from __future__ import annotations

import base64
from typing import Any

ACTIONS = ("create_note", "append", "write_note", "import", "sync", "search", "build_wiki")


def handle_incoming(app, action: str, payload: dict[str, Any]) -> dict[str, Any]:
    if action == "create_note":
        note = app.vault.create(payload.get("title") or "Untitled", payload.get("content", ""),
                                folder=payload.get("folder", "inbox"),
                                frontmatter={k: v for k, v in {"tags": payload.get("tags"),
                                                               "source": payload.get("source", "webhook")}.items() if v})
        return {"ok": True, "note": note.summary()}
    if action == "append":
        note = app.vault.append(payload["id"], payload["text"])
        return {"ok": True, "note": note.summary()}
    if action == "write_note":
        note = app.vault.write(payload["id"], payload["content"])
        return {"ok": True, "note": note.summary()}
    if action == "import":
        if payload.get("url"):
            note, res = app.import_url(payload["url"], payload.get("folder", "imported"))
        else:
            note, res = app.import_file(base64.b64decode(payload["content_base64"]), payload["name"],
                                        payload.get("folder", "imported"))
        return {"ok": True, "note": note.summary(), "converter": res.converter, "warnings": res.warnings}
    if action == "sync":
        target = payload.get("target")
        reports = [app.sync.run(target)] if target else app.sync.run_all()
        return {"ok": True, "reports": [r.to_dict() for r in reports]}
    if action == "search":
        return {"ok": True, **app.search.search(payload.get("q", ""), limit=int(payload.get("limit", 10)), source="webhook")}
    if action == "build_wiki":
        return {"ok": True, **app.wiki.build(moc=payload.get("moc", "tag"))}
    raise ValueError(f"unknown action '{action}', expected one of {ACTIONS}")
