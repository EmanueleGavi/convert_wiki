import asyncio
import zipfile

from convertwiki.api.events import EventBroadcaster
from convertwiki.events import EventBus
from convertwiki.sync import LocalFolderProvider, SyncTarget

COPY = "ConvertWiki Vault"


def _setup(app, tmp_path):
    cloud = tmp_path / "drive"
    cloud.mkdir()
    (cloud / "Budget.csv").write_text("voce,importo\naffitto,1000\n", encoding="utf-8")
    (cloud / "Meeting.md").write_text("# Meeting\n\nnotes from the cloud", encoding="utf-8")
    target = SyncTarget(name="gdrive", provider=LocalFolderProvider(cloud), local_folder="drive", mode="pull",
                        vault_copy=True, vault_copy_folder=COPY)
    return cloud, target


def test_vault_copy_full_cycle(app, tmp_path):
    cloud, t = _setup(app, tmp_path)
    copy = cloud / COPY
    app.vault.save_attachment("logo.png", b"\x89PNG-fake")

    rep = app.sync.engine.run(t)
    assert not rep.errors, rep.errors
    # documents converted into the vault ...
    assert "drive/Budget (csv)" in app.vault and "drive/Meeting" in app.vault
    # ... and the whole vault (original notes, converted notes, attachments) copied to the cloud
    for rel in ["Python.md", "Rust.md", "projects/Roadmap.md", "drive/Budget (csv).md", "drive/Meeting.md",
                "attachments/logo.png"]:
        assert (copy / rel).exists(), rel
    assert "| affitto | 1000 |" in (copy / "drive/Budget (csv).md").read_text()
    # a local backup was taken before the first copy
    assert rep.backup and zipfile.ZipFile(rep.backup).namelist()
    assert "Python.md" in zipfile.ZipFile(rep.backup).namelist()

    # second run: nothing to do, and the copy folder is never re-imported as documents
    rep = app.sync.engine.run(t)
    assert rep.changes == 0, rep.to_dict()
    assert not any(n.id.startswith(f"drive/{COPY}") for n in app.vault.notes())

    # a new document in the cloud is converted and lands in the copy in the same run
    (cloud / "Plan.html").write_text("<h1>Plan</h1><p>Q1 goals</p>", encoding="utf-8")
    rep = app.sync.engine.run(t)
    assert rep.converted == ["Plan.html"]
    assert "Q1 goals" in (copy / "drive/Plan (html).md").read_text()

    # local edit -> pushed to the copy
    app.vault.append("Python", "edited in the web app")
    app.sync.engine.run(t)
    assert "edited in the web app" in (copy / "Python.md").read_text()

    # edit in the cloud copy -> pulled into the vault
    (copy / "Rust.md").write_text("# Rust\n\nedited on Google Drive\n", encoding="utf-8")
    rep = app.sync.engine.run(t)
    assert "Rust.md" in rep.copy_downloaded
    assert "edited on Google Drive" in app.vault.get("Rust").content

    # new note created directly in the cloud copy -> appears in the web app
    (copy / "inbox").mkdir()
    (copy / "inbox" / "From phone.md").write_text("# From phone\n\nhello", encoding="utf-8")
    app.sync.engine.run(t)
    assert "inbox/From phone" in app.vault

    # conflict: both sides changed -> local wins, cloud version kept as conflict note
    app.vault.append("projects/Roadmap", "local change")
    (copy / "projects" / "Roadmap.md").write_text("# Roadmap\n\ncloud change\n", encoding="utf-8")
    rep = app.sync.engine.run(t)
    assert len(rep.conflicts) == 1 and "cloud change" in app.vault.get(rep.conflicts[0]).content
    assert "local change" in (copy / "projects" / "Roadmap.md").read_text()

    # deletion in the vault -> removed from the copy
    app.vault.delete("inbox/From phone")
    rep = app.sync.engine.run(t)
    assert "cloud:inbox/From phone.md" in rep.copy_deleted
    assert not (copy / "inbox" / "From phone.md").exists()

    # deletion in the copy -> note moved to the vault trash
    (copy / "Rust.md").unlink()
    rep = app.sync.engine.run(t)
    assert "vault:Rust.md" in rep.copy_deleted
    assert "Rust" not in app.vault and (app.vault.root / ".trash" / "Rust.md").exists()


def test_existing_identical_copy_is_adopted(app, tmp_path):
    cloud, t = _setup(app, tmp_path)
    (cloud / COPY).mkdir()
    (cloud / COPY / "Python.md").write_bytes(app.vault.get("Python").path.read_bytes())
    rep = app.sync.engine.run(t)
    assert "Python.md" not in rep.copy_uploaded and not rep.conflicts


def test_manager_overrides_and_auto_sync(app, tmp_path):
    cloud = tmp_path / "share"
    cloud.mkdir()
    (cloud / "Doc.md").write_text("# Doc", encoding="utf-8")
    app.settings.sync = {"sp": {"provider": "local", "path": str(cloud), "mode": "pull"}}
    cfg = app.sync.enable_vault_copy("sp", folder="Wiki Copy", interval=60)
    assert cfg["vault_copy"] and cfg["auto_sync"] and cfg["interval"] == 60 and cfg["vault_copy_folder"] == "Wiki Copy"
    assert app.sync.targets()["sp"]["vault_copy"]  # persisted override, config.yaml untouched

    svc = app.auto_sync
    assert svc.tick() == ["sp"]                      # due immediately
    assert (cloud / "Wiki Copy" / "sp" / "Doc.md").exists()
    assert (cloud / "Wiki Copy" / "Python.md").exists()
    assert svc.tick() == []                          # not due again before the interval
    assert svc.status()["sp"]["last"]["ok"]

    # a local edit marks the target dirty and triggers a quick push after push_delay
    app.sync.update_target("sp", push_delay=0)
    app.vault.append("Python", "auto pushed")
    assert svc.status()["sp"]["pending_local_changes"]
    assert svc.tick() == ["sp"]
    assert "auto pushed" in (cloud / "Wiki Copy" / "Python.md").read_text()
    # the writes performed by the sync itself do not re-trigger it
    assert not svc.status()["sp"]["pending_local_changes"]

    app.sync.disable_vault_copy("sp")
    assert not app.sync.targets()["sp"]["vault_copy"]
    assert app.sync.backups()


def test_sync_api_endpoints(app, tmp_path):
    from fastapi.testclient import TestClient

    from convertwiki.api import create_api

    cloud = tmp_path / "od"
    cloud.mkdir()
    app.settings.sync = {"od": {"provider": "local", "path": str(cloud), "mode": "pull", "client_secret": "hidden"}}
    c = TestClient(create_api(app))
    r = c.post("/api/sync/od/vault-copy", json={"interval": 120, "run_now": False}).json()
    assert r["config"]["vault_copy"] and "client_secret" not in r["config"]
    st = c.get("/api/sync/status").json()["od"]
    assert st["vault_copy"] and st["auto_sync"] and st["interval"] == 120
    rep = c.post("/api/sync/od").json()
    assert "Python.md" in rep["copy_uploaded"] and rep["backup"]
    assert c.post("/api/sync/od/auto", json={"enabled": False}).json()["config"]["auto_sync"] is False
    backups = c.get("/api/vault/backups").json()
    assert backups and c.get(f"/api/vault/backups/{backups[0]['name']}").status_code == 200
    assert c.get("/api/vault/backups/..%2Fsync.sqlite").status_code == 404
    assert c.delete("/api/sync/od/vault-copy").json()["config"]["vault_copy"] is False
    assert c.post("/api/sync/nope/vault-copy", json={}).status_code == 502


def test_event_broadcaster_forwards_vault_events():
    bus = EventBus()
    b = EventBroadcaster(bus, heartbeat=0.05)

    async def scenario():
        async def never_disconnected():
            return False

        gen = b.stream(never_disconnected)
        assert (await gen.__anext__()).startswith("retry:")
        bus.emit("search.performed", {"q": "x"})       # not forwarded
        bus.emit("note.updated", {"id": "A"})
        msg = await gen.__anext__()
        while msg.startswith(":"):
            msg = await gen.__anext__()
        await gen.aclose()
        return msg

    msg = asyncio.run(scenario())
    assert msg == 'event: note.updated\ndata: {"id": "A"}\n\n'
    assert b.clients == 0
