"""Command line interface: ``convertwiki <command>``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _app(args):
    from .app import WikiApp
    from .config import load_settings

    return WikiApp(load_settings(args.config, args.vault), webhook_sync=getattr(args, "sync_hooks", False))


def _print(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def cmd_serve(args) -> None:
    import uvicorn

    from .api import create_api

    app = _app(args)
    host = args.host or app.settings.host
    port = args.port or app.settings.port
    print(f"ConvertWiki on http://{host}:{port}  (vault: {app.vault.root}, {len(app.vault)} notes)", file=sys.stderr)
    print(f"MCP Streamable HTTP endpoint: http://{host}:{port}/mcp", file=sys.stderr)
    api = create_api(app)
    app.start_background()  # automatic cloud sync / vault copy
    uvicorn.run(api, host=host, port=port, log_level="info")


def cmd_mcp(args) -> None:
    from .integrations import MCPServer

    app = _app(args)
    MCPServer(app).serve_stdio()


def cmd_convert(args) -> None:
    from .converters import ConversionError, convert_file

    out_dir = Path(args.output) if args.output else None
    if args.vault_import:
        app = _app(args)
    for f in args.files:
        p = Path(f)
        paths = sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [p]
        for path in paths:
            try:
                if args.vault_import:
                    note, res = app.import_file(path.read_bytes(), path.name, args.folder)
                    print(f"✓ {path} -> {note.id} [{res.converter}]" + (f"  ⚠ {'; '.join(res.warnings)}" if res.warnings else ""))
                    continue
                res = convert_file(path, add_frontmatter=args.frontmatter)
            except ConversionError as e:
                print(f"✗ {path}: {e}", file=sys.stderr)
                continue
            if out_dir:
                out_dir.mkdir(parents=True, exist_ok=True)
                target = out_dir / f"{path.stem}.md"
                target.write_text(res.markdown, encoding="utf-8")
                if res.attachments:
                    att_dir = out_dir / "attachments"
                    att_dir.mkdir(exist_ok=True)
                    for name, blob in res.attachments.items():
                        (att_dir / name).write_bytes(blob)
                print(f"✓ {path} -> {target} [{res.converter}]")
            else:
                sys.stdout.write(res.markdown)


def cmd_formats(args) -> None:
    from .converters import supported_formats

    for f in supported_formats():
        flag = "✓" if f["available"] else f"✗ (pip install {' '.join(f['requires'])})"
        print(f"{f['name']:<18} {flag:<4} {', '.join(f['extensions'])}")


def cmd_search(args) -> None:
    app = _app(args)
    res = app.search.search(" ".join(args.query), limit=args.limit, source="cli")
    if args.json:
        return _print(res)
    print(f"{res['total']} results in {res['latency_ms']} ms")
    for h in res["hits"]:
        print(f"  {h['score']:>7.3f}  {h['id']}\n           {h['snippet'][:150]}")


def cmd_stats(args) -> None:
    app = _app(args)
    if args.csv:
        sys.stdout.write(app.stats.export_csv())
        return
    _print(app.search.summary(args.days))


def cmd_graph(args) -> None:
    from .vault import graph_stats

    _print(graph_stats(_app(args).vault))


def cmd_wiki(args) -> None:
    app = _app(args)
    if args.action == "build":
        _print(app.wiki.build(link_mentions=not args.no_mentions, related=not args.no_related,
                              moc=None if args.moc == "none" else args.moc))
    elif args.action == "link":
        _print([s.to_dict() for s in app.wiki.link_mentions(args.note, dry_run=args.dry_run)])
    elif args.action == "suggest":
        _print({"mentions": [s.to_dict() for s in app.wiki.unlinked_mentions(args.note)],
                "related": [s.to_dict() for s in app.wiki.related(args.note)] if args.note else []})
    elif args.action == "moc":
        _print(app.wiki.build_moc(by=args.moc if args.moc != "none" else "tag"))


def cmd_chunk(args) -> None:
    app = _app(args)
    over = dict(max_tokens=args.max_tokens, min_tokens=args.min_tokens, overlap_tokens=args.overlap, strategy=args.strategy)
    if args.stats:
        return _print(app.chunk_report(**over))
    chunks = app.chunks(args.note or None, **over)
    out = open(args.output, "w", encoding="utf-8") if args.output else sys.stdout
    for c in chunks:
        out.write(json.dumps(c, ensure_ascii=False) + "\n")
    if args.output:
        out.close()
        print(f"{len(chunks)} chunks -> {args.output}", file=sys.stderr)


def cmd_sync(args) -> None:
    app = _app(args)
    if args.action == "list":
        return _print(app.sync.targets())
    if args.action == "history":
        return _print(app.sync.history(args.target))
    if args.action == "status":
        return _print(app.auto_sync.status())
    if args.action == "copy":
        if not args.target:
            raise SystemExit("usage: convertwiki sync copy <target> [--folder NAME] [--interval SEC] [--disable]")
        if args.disable:
            return _print(app.sync.disable_vault_copy(args.target))
        _print(app.sync.enable_vault_copy(args.target, folder=args.folder, interval=args.interval))
        report = app.sync.run(args.target)  # backup + first full copy
        app.webhooks.flush()
        return _print(report.to_dict())
    if args.action == "watch":
        import time

        print("automatic sync running – Ctrl+C to stop", file=sys.stderr)
        for name in app.sync.settings.sync or {}:
            if args.target in (None, name) and not app.sync.config(name).get("auto_sync"):
                app.sync.update_target(name, auto_sync=True)
        app.start_background()
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            app.close()
        return
    if args.action == "auth":
        from .sync.oauth import authorization_url, exchange_code

        cfg = (app.settings.sync or {}).get(args.target) or {}
        provider = cfg.get("provider", "")
        redirect = args.redirect_uri
        print("Open this URL, authorize, then paste the 'code' parameter of the redirect:\n")
        print(authorization_url(provider, cfg, redirect))
        code = input("\ncode: ").strip()
        tokens = exchange_code(provider, cfg, code, redirect)
        print("\nAdd this to your sync target config:\n")
        print(f"refresh_token: {tokens.get('refresh_token')}")
        return
    reports = [app.sync.run(args.target, dry_run=args.dry_run)] if args.target else app.sync.run_all(dry_run=args.dry_run)
    app.webhooks.flush()
    _print([r.to_dict() for r in reports])


def cmd_backup(args) -> None:
    app = _app(args)
    if args.list:
        return _print(app.sync.backups())
    print(app.sync.backup(args.label))


def cmd_mcp_call(args) -> None:
    app = _app(args)
    client = app.mcp_clients.get(args.server)
    if not args.tool:
        _print(client.list_tools())
    else:
        arguments = json.loads(args.arguments or "{}")
        if args.save_as:
            _print(app.capture_mcp_tool(args.server, args.tool, arguments, args.save_as).summary())
        else:
            _print(client.call_tool(args.tool, arguments))
    app.mcp_clients.close_all()


def cmd_init(args) -> None:
    from .config import load_settings

    s = load_settings(args.config, args.vault)
    cfg = s.data_dir / "config.yaml"
    if cfg.exists() and not args.force:
        print(f"{cfg} already exists (use --force)")
        return
    cfg.write_text(DEFAULT_CONFIG, encoding="utf-8")
    welcome = s.vault / "Welcome.md"
    if not welcome.exists():
        welcome.write_text("---\ntags: [start]\n---\n# Welcome\n\nThis is your ConvertWiki vault. Link notes with "
                           "[[Getting Started]] and tag them with #ideas.\n", encoding="utf-8")
    print(f"Vault initialised at {s.vault}\nConfig: {cfg}")


DEFAULT_CONFIG = """# ConvertWiki vault configuration. See config.example.yaml in the repository for every option
# (cloud sync targets, external MCP servers, outgoing webhooks, API token, webhook secret).
chunking:
  max_tokens: 512
  min_tokens: 64
  overlap_tokens: 64
  include_breadcrumb: true
sync: {}
mcp_servers: {}
webhooks: []
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="convertwiki", description="Obsidian-like markdown wiki toolkit")
    p.add_argument("--vault", "-V", help="vault folder (default ./vault or $CONVERTWIKI_VAULT)")
    p.add_argument("--config", "-c", help="extra YAML config file")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="create a vault with an example config")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("serve", help="run web UI + REST API + MCP HTTP endpoint")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("mcp", help="run the MCP server over stdio")
    s.set_defaults(func=cmd_mcp)

    s = sub.add_parser("convert", help="convert files/folders to markdown")
    s.add_argument("files", nargs="+")
    s.add_argument("-o", "--output", help="output folder (default: stdout)")
    s.add_argument("--frontmatter", action="store_true", help="add YAML front matter with metadata")
    s.add_argument("--import", dest="vault_import", action="store_true", help="import into the vault as notes")
    s.add_argument("--folder", default="imported", help="vault folder for --import")
    s.set_defaults(func=cmd_convert)

    s = sub.add_parser("formats", help="list supported input formats")
    s.set_defaults(func=cmd_formats)

    s = sub.add_parser("search", help="search the vault")
    s.add_argument("query", nargs="+")
    s.add_argument("-n", "--limit", type=int, default=10)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("stats", help="search analytics")
    s.add_argument("--days", type=int, default=30)
    s.add_argument("--csv", action="store_true", help="export raw query log as CSV")
    s.set_defaults(func=cmd_stats)

    s = sub.add_parser("graph", help="graph statistics")
    s.set_defaults(func=cmd_graph)

    s = sub.add_parser("wiki", help="build wiki links between documents")
    s.add_argument("action", choices=["build", "link", "suggest", "moc"])
    s.add_argument("--note")
    s.add_argument("--moc", default="tag", choices=["tag", "folder", "none"])
    s.add_argument("--no-mentions", action="store_true")
    s.add_argument("--no-related", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_wiki)

    s = sub.add_parser("chunk", help="RAG chunks as JSONL")
    s.add_argument("--note", action="append")
    s.add_argument("--max-tokens", type=int)
    s.add_argument("--min-tokens", type=int)
    s.add_argument("--overlap", type=int)
    s.add_argument("--strategy", choices=["markdown", "sentence", "fixed"])
    s.add_argument("-o", "--output")
    s.add_argument("--stats", action="store_true")
    s.set_defaults(func=cmd_chunk)

    s = sub.add_parser("sync", help="cloud sync (Google Drive, OneDrive/SharePoint, Zoho WorkDrive)")
    s.add_argument("action", choices=["run", "list", "history", "auth", "status", "copy", "watch"])
    s.add_argument("target", nargs="?")
    s.add_argument("--folder", help="copy: remote folder for the vault copy (default 'ConvertWiki Vault')")
    s.add_argument("--interval", type=int, help="copy: seconds between automatic syncs (min 30)")
    s.add_argument("--disable", action="store_true", help="copy: stop maintaining the vault copy")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--redirect-uri", default="http://localhost:8765/oauth/callback")
    s.set_defaults(func=cmd_sync, sync_hooks=True)

    s = sub.add_parser("backup", help="zip the vault (notes + attachments) into .convertwiki/backups")
    s.add_argument("--label", default="manual")
    s.add_argument("--list", action="store_true")
    s.set_defaults(func=cmd_backup)

    s = sub.add_parser("mcp-call", help="list tools or call a tool on an external MCP server")
    s.add_argument("server")
    s.add_argument("tool", nargs="?")
    s.add_argument("--arguments", "-a", help="JSON arguments")
    s.add_argument("--save-as", help="save the result as a note with this title")
    s.set_defaults(func=cmd_mcp_call)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
