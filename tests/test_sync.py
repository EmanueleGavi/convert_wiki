import json
import time

import httpx

from convertwiki.sync import (GoogleDriveProvider, GraphDriveProvider, LocalFolderProvider, OAuth2Token, SyncTarget,
                              ZohoWorkDriveProvider)


def test_local_bidirectional_sync(app, tmp_path):
    remote = tmp_path / "remote"
    (remote / "sub").mkdir(parents=True)
    (remote / "Remote Note.md").write_text("# Remote Note\n\nfrom the cloud [[Python]]", encoding="utf-8")
    (remote / "sub" / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (remote / "~$lock.docx").write_text("x")
    target = SyncTarget(name="t", provider=LocalFolderProvider(remote), local_folder="cloud")
    rep = app.sync.engine.run(target)
    assert rep.downloaded == ["Remote Note.md"]
    assert rep.converted == ["sub/data.csv"]
    assert "cloud/Remote Note" in app.vault and "cloud/sub/data (csv)" in app.vault
    assert app.vault.get("cloud/sub/data (csv)").frontmatter["remote_path"] == "sub/data.csv"
    assert not rep.errors

    # nothing changes -> nothing happens
    rep = app.sync.engine.run(target)
    assert not (rep.downloaded or rep.converted or rep.uploaded)

    # local edit + new local note -> pushed
    app.vault.append("cloud/Remote Note", "local addition")
    app.vault.create("Local Only", "made here", folder="cloud")
    rep = app.sync.engine.run(target)
    assert sorted(rep.uploaded) == ["Local Only.md", "Remote Note.md"]
    assert "local addition" in (remote / "Remote Note.md").read_text()
    assert (remote / "Local Only.md").exists()

    # conflict: both sides change
    time.sleep(0.01)
    (remote / "Remote Note.md").write_text("# Remote Note\n\nremote edit", encoding="utf-8")
    app.vault.append("cloud/Remote Note", "another local edit")
    rep = app.sync.engine.run(target)
    assert len(rep.conflicts) == 1
    assert any("(conflict t" in n.id for n in app.vault.notes())
    assert "another local edit" in (remote / "Remote Note.md").read_text()  # local wins, pushed back

    # remote deletion -> local trash
    (remote / "sub" / "data.csv").unlink()
    rep = app.sync.engine.run(target)
    assert rep.deleted_local == ["cloud/sub/data (csv)"]
    assert "cloud/sub/data (csv)" not in app.vault

    # local deletion -> remote deletion
    app.vault.delete("cloud/Local Only")
    rep = app.sync.engine.run(target)
    assert rep.deleted_remote == ["Local Only.md"]
    assert not (remote / "Local Only.md").exists()
    assert app.sync.history("t")


def test_sync_manager_from_settings(app, tmp_path):
    remote = tmp_path / "r2"
    remote.mkdir()
    (remote / "a.md").write_text("# A")
    app.settings.sync = {"nas": {"provider": "local", "path": str(remote), "mode": "pull"}}
    rep = app.sync.run("nas")
    assert rep.downloaded == ["a.md"] and "nas/a" in app.vault
    assert app.sync.targets()["nas"]["provider"] == "local"


def _mock(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_oauth_refresh_and_cache(tmp_path):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json={"access_token": "AT1", "expires_in": 3600, "refresh_token": "RT2"})

    tok = OAuth2Token("https://auth/token", "cid", "sec", refresh_token="RT1", cache_file=tmp_path / "t.json", client=_mock(handler))
    assert tok.get() == "AT1" and tok.get() == "AT1"
    assert len(calls) == 1 and b"refresh_token=RT1" in calls[0].content
    cached = json.loads((tmp_path / "t.json").read_text())
    assert cached["refresh_token"] == "RT2"


def test_google_drive_provider():
    def handler(req: httpx.Request):
        url = str(req.url)
        if "/files?" in url and req.method == "GET" and "root" in req.url.params.get("q", ""):
            return httpx.Response(200, json={"files": [
                {"id": "f1", "name": "Doc", "mimeType": "application/vnd.google-apps.document", "modifiedTime": "2024-01-01T00:00:00Z", "version": "7"},
                {"id": "d1", "name": "Folder", "mimeType": "application/vnd.google-apps.folder"},
                {"id": "f2", "name": "x.md", "mimeType": "text/markdown", "md5Checksum": "abc", "size": "3"}]})
        if "/files?" in url and "d1" in req.url.params.get("q", ""):
            return httpx.Response(200, json={"files": [{"id": "f3", "name": "in.pdf", "mimeType": "application/pdf", "md5Checksum": "z"}]})
        if url.endswith("/files/f1/export?mimeType=application%2Fvnd.openxmlformats-officedocument.wordprocessingml.document"):
            return httpx.Response(200, content=b"DOCX")
        if "/files/f2" in url and req.url.params.get("alt") == "media":
            return httpx.Response(200, content=b"# x")
        if "upload/drive/v3/files" in url and req.method == "POST":
            assert b"multipart" not in req.content[:5]
            return httpx.Response(200, json={"id": "new", "name": "n.md", "md5Checksum": "h"})
        return httpx.Response(404, text=url)

    p = GoogleDriveProvider("root", client=_mock(handler), token=OAuth2Token("", "", access_token="T", grant_type="static"))
    files = {f.path: f for f in p.list_files()}
    assert set(files) == {"Doc.docx", "x.md", "Folder/in.pdf"}
    assert files["Doc.docx"].export_as == "docx"
    assert p.download(files["Doc.docx"]) == b"DOCX"
    assert p.download(files["x.md"]) == b"# x"
    assert p.upload("n.md", b"hello").id == "new"


def test_graph_provider_sharepoint():
    seen = []

    def handler(req: httpx.Request):
        url = str(req.url)
        seen.append((req.method, url, req.headers.get("authorization")))
        if url == "https://graph.microsoft.com/v1.0/sites/contoso.sharepoint.com:/sites/kb":
            return httpx.Response(200, json={"id": "SITE"})
        if url.endswith("/sites/SITE/drives"):
            return httpx.Response(200, json={"value": [{"id": "DRV", "name": "Documents"}]})
        if "/drives/DRV/root:/Proc:/children" in url:
            return httpx.Response(200, json={"value": [
                {"id": "i1", "name": "a.docx", "size": 10, "lastModifiedDateTime": "2024-01-01T00:00:00Z", "file": {"hashes": {"quickXorHash": "q"}}},
                {"id": "i2", "name": "Sub", "folder": {}}]})
        if "/drives/DRV/root:/Proc/Sub:/children" in url:
            return httpx.Response(200, json={"value": [{"id": "i3", "name": "b.md", "size": 1, "file": {}}]})
        if url.endswith("/drives/DRV/items/i1/content"):
            return httpx.Response(200, content=b"bin")
        if req.method == "PUT" and "/drives/DRV/root:/Proc/new.md:/content" in url:
            return httpx.Response(201, json={"id": "i9", "name": "new.md", "size": 2, "file": {"hashes": {"sha1Hash": "s"}}})
        return httpx.Response(404, text=url)

    p = GraphDriveProvider("Proc", site_hostname="contoso.sharepoint.com", site_path="sites/kb", library="Documents",
                           client=_mock(handler), token=OAuth2Token("", "", access_token="T", grant_type="static"))
    assert p.name == "sharepoint"
    files = {f.path: f for f in p.list_files()}
    assert set(files) == {"a.docx", "Sub/b.md"} and files["a.docx"].hash == "q"
    assert p.download(files["a.docx"]) == b"bin"
    assert p.upload("new.md", b"hi").id == "i9"
    assert all(a == "Bearer T" for _, _, a in seen)


def test_zoho_provider():
    def handler(req: httpx.Request):
        url = str(req.url)
        assert req.headers["authorization"] == "Zoho-oauthtoken T"
        if "/files/ROOT/files" in url:
            return httpx.Response(200, json={"data": [
                {"id": "z1", "attributes": {"name": "Plan", "type": "zw", "modified_time_in_millisecond": 1700000000000}},
                {"id": "z2", "attributes": {"name": "notes.md", "type": "md", "storage_info": {"size_in_bytes": 5}}},
                {"id": "zf", "attributes": {"name": "Dir", "is_folder": True}}]})
        if "/files/zf/files" in url:
            return httpx.Response(200, json={"data": []})
        if "download.zoho.eu/v1/workdrive/download/z1" in url:
            assert req.url.params["format"] == "docx"
            return httpx.Response(200, content=b"docx-bytes")
        if url.endswith("/upload"):
            return httpx.Response(200, json={"data": [{"attributes": {"resource_id": "up1"}}]})
        return httpx.Response(404, text=url)

    p = ZohoWorkDriveProvider("ROOT", data_center="eu", client=_mock(handler),
                              token=OAuth2Token("", "", access_token="T", grant_type="static"))
    files = {f.path: f for f in p.list_files()}
    assert set(files) == {"Plan.docx", "notes.md"}
    assert p.download(files["Plan.docx"]) == b"docx-bytes"
    assert p.upload("x.md", b"1").id == "up1"
