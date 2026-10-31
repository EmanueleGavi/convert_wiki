"""Cloud providers: Google Drive, Microsoft OneDrive / SharePoint (Graph) and Zoho WorkDrive."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterator
from urllib.parse import quote

import httpx

from .base import LocalFolderProvider, OAuth2Token, Provider, RemoteFile, SyncError


def _iso_to_epoch(s: str | None) -> float:
    if not s:
        return 0.0
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


# =========================================================================== Google Drive
GOOGLE_EXPORTS = {
    "application/vnd.google-apps.document": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx"),
    "application/vnd.google-apps.spreadsheet": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
    "application/vnd.google-apps.presentation": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", "pptx"),
    "application/vnd.google-apps.drawing": ("image/svg+xml", "svg"),
    "application/vnd.google-apps.script": ("application/vnd.google-apps.script+json", "json"),
}


class GoogleDriveProvider(Provider):
    """Google Drive API v3.

    Config: ``folder_id`` (root folder to sync, default ``root``), ``client_id``, ``client_secret``,
    ``refresh_token`` (OAuth "installed app" flow, scope ``https://www.googleapis.com/auth/drive``) or
    ``access_token``; optional ``shared_drive_id`` for Shared Drives.
    """

    name = "google_drive"
    API = "https://www.googleapis.com/drive/v3"
    UPLOAD = "https://www.googleapis.com/upload/drive/v3"
    TOKEN_URL = "https://oauth2.googleapis.com/token"

    def __init__(self, folder_id: str = "root", *, shared_drive_id: str | None = None, **kw: Any) -> None:
        super().__init__(**kw)
        self.folder_id = folder_id
        self.shared_drive_id = shared_drive_id
        self._folder_cache: dict[str, str] = {"": folder_id}

    def _common(self) -> dict[str, Any]:
        p: dict[str, Any] = {"supportsAllDrives": "true"}
        if self.shared_drive_id:
            p.update(includeItemsFromAllDrives="true", corpora="drive", driveId=self.shared_drive_id)
        return p

    def _children(self, folder_id: str) -> Iterator[dict[str, Any]]:
        token = None
        while True:
            params = {**self._common(), "q": f"'{folder_id}' in parents and trashed = false", "pageSize": 1000,
                      "fields": "nextPageToken, files(id, name, mimeType, modifiedTime, md5Checksum, size, version)"}
            if token:
                params["pageToken"] = token
            data = self.request("GET", f"{self.API}/files", params=params).json()
            yield from data.get("files", [])
            token = data.get("nextPageToken")
            if not token:
                break

    def list_files(self) -> Iterator[RemoteFile]:
        stack = [(self.folder_id, "")]
        while stack:
            fid, prefix = stack.pop()
            for f in self._children(fid):
                path = f"{prefix}{f['name']}"
                if f["mimeType"] == "application/vnd.google-apps.folder":
                    self._folder_cache[path] = f["id"]
                    stack.append((f["id"], path + "/"))
                    continue
                export = GOOGLE_EXPORTS.get(f["mimeType"])
                if f["mimeType"].startswith("application/vnd.google-apps.") and not export:
                    continue  # forms, maps, shortcuts ...
                yield RemoteFile(
                    id=f["id"], path=path + (f".{export[1]}" if export else ""), name=f["name"],
                    size=int(f.get("size", 0) or 0), modified=_iso_to_epoch(f.get("modifiedTime")),
                    hash=f.get("md5Checksum") or (f"v{f['version']}" if f.get("version") else None),
                    mime=f["mimeType"], export_as=export[1] if export else None)

    def download(self, f: RemoteFile) -> bytes:
        export = GOOGLE_EXPORTS.get(f.mime or "")
        if export:
            r = self.request("GET", f"{self.API}/files/{f.id}/export", params={"mimeType": export[0]})
        else:
            r = self.request("GET", f"{self.API}/files/{f.id}", params={"alt": "media", **self._common()})
        return r.content

    def _ensure_folder(self, folder_path: str) -> str:
        if folder_path in self._folder_cache:
            return self._folder_cache[folder_path]
        parent = str(PurePosixPath(folder_path).parent)
        parent_id = self._ensure_folder("" if parent == "." else parent)
        name = PurePosixPath(folder_path).name
        q = f"'{parent_id}' in parents and name = '{name.replace(chr(39), chr(92) + chr(39))}' and " \
            f"mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        found = self.request("GET", f"{self.API}/files", params={**self._common(), "q": q, "fields": "files(id)"}).json()
        if found.get("files"):
            fid = found["files"][0]["id"]
        else:
            fid = self.request("POST", f"{self.API}/files", params={"supportsAllDrives": "true"},
                               json={"name": name, "mimeType": "application/vnd.google-apps.folder",
                                     "parents": [parent_id]}).json()["id"]
        self._folder_cache[folder_path] = fid
        return fid

    def upload(self, path: str, data: bytes, existing: RemoteFile | None = None) -> RemoteFile:
        fields = "id, name, mimeType, modifiedTime, md5Checksum, size"
        if existing and not existing.export_as:
            r = self.request("PATCH", f"{self.UPLOAD}/files/{existing.id}",
                             params={"uploadType": "media", "fields": fields, "supportsAllDrives": "true"},
                             content=data, headers={"Content-Type": "text/markdown"})
        else:
            parent = str(PurePosixPath(path).parent)
            meta = {"name": PurePosixPath(path).name, "parents": [self._ensure_folder("" if parent == "." else parent)]}
            boundary = f"cw{uuid.uuid4().hex}"
            body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
                    f"--{boundary}\r\nContent-Type: text/markdown\r\n\r\n").encode() + data + f"\r\n--{boundary}--".encode()
            r = self.request("POST", f"{self.UPLOAD}/files",
                             params={"uploadType": "multipart", "fields": fields, "supportsAllDrives": "true"},
                             content=body, headers={"Content-Type": f"multipart/related; boundary={boundary}"})
        f = r.json()
        return RemoteFile(id=f["id"], path=path, name=f["name"], size=int(f.get("size", 0) or 0),
                          modified=_iso_to_epoch(f.get("modifiedTime")), hash=f.get("md5Checksum"), mime=f.get("mimeType"))

    def delete(self, f: RemoteFile) -> None:
        self.request("PATCH", f"{self.API}/files/{f.id}", params={"supportsAllDrives": "true"}, json={"trashed": True})


# =========================================================================== OneDrive / SharePoint
class GraphDriveProvider(Provider):
    """Microsoft Graph drives: OneDrive personal/business and SharePoint document libraries.

    Drive selection (first match wins):
    ``drive_id`` | ``site_id`` (+ optional ``library``) | ``site_hostname`` + ``site_path`` | ``user`` | ``/me/drive``.
    ``folder`` is the path inside the drive to sync (default: root).
    Auth: delegated (``refresh_token``) or app-only client credentials (``tenant_id`` + secret) for SharePoint.
    """

    name = "onedrive"
    GRAPH = "https://graph.microsoft.com/v1.0"
    SIMPLE_UPLOAD_LIMIT = 4 * 1024 * 1024
    CHUNK = 320 * 1024 * 10  # must be a multiple of 320 KiB

    def __init__(self, folder: str = "", *, drive_id: str | None = None, site_id: str | None = None,
                 site_hostname: str | None = None, site_path: str | None = None, library: str | None = None,
                 user: str | None = None, **kw: Any) -> None:
        super().__init__(**kw)
        self.folder = folder.strip("/")
        self._drive_id = drive_id
        self.site_id = site_id
        self.site_hostname = site_hostname
        self.site_path = site_path
        self.library = library
        self.user = user
        if site_id or site_hostname:
            self.name = "sharepoint"

    @property
    def drive_base(self) -> str:
        if self._drive_id:
            return f"{self.GRAPH}/drives/{self._drive_id}"
        if self.site_hostname and not self.site_id:
            path = "/" + self.site_path.strip("/") if self.site_path else ""
            self.site_id = self.request("GET", f"{self.GRAPH}/sites/{self.site_hostname}:{path}").json()["id"]
        if self.site_id:
            if self.library:
                drives = self.request("GET", f"{self.GRAPH}/sites/{self.site_id}/drives").json().get("value", [])
                match = next((d for d in drives if d.get("name") == self.library), None)
                if not match:
                    raise SyncError(f"SharePoint library not found: {self.library}")
                self._drive_id = match["id"]
                return f"{self.GRAPH}/drives/{self._drive_id}"
            return f"{self.GRAPH}/sites/{self.site_id}/drive"
        if self.user:
            return f"{self.GRAPH}/users/{self.user}/drive"
        return f"{self.GRAPH}/me/drive"

    def _item_url(self, rel_path: str = "") -> str:
        full = "/".join(p for p in (self.folder, rel_path.strip("/")) if p)
        return f"{self.drive_base}/root" if not full else f"{self.drive_base}/root:/{quote(full)}:"

    def list_files(self) -> Iterator[RemoteFile]:
        base = self.drive_base
        stack = [""]
        select = "id,name,size,lastModifiedDateTime,file,folder,eTag,cTag,package"
        while stack:
            rel = stack.pop()
            url: str | None = f"{self._item_url(rel)}/children?$top=999&$select={select}"
            if not rel and not self.folder:
                url = f"{base}/root/children?$top=999&$select={select}"
            while url:
                data = self.request("GET", url).json()
                for it in data.get("value", []):
                    path = f"{rel}/{it['name']}".strip("/")
                    if "folder" in it:
                        stack.append(path)
                    elif "file" in it:
                        hashes = it["file"].get("hashes", {}) or {}
                        yield RemoteFile(
                            id=it["id"], path=path, name=it["name"], size=int(it.get("size", 0)),
                            modified=_iso_to_epoch(it.get("lastModifiedDateTime")),
                            hash=hashes.get("quickXorHash") or hashes.get("sha1Hash") or it.get("cTag") or it.get("eTag"),
                            mime=it["file"].get("mimeType"))
                url = data.get("@odata.nextLink")

    def download(self, f: RemoteFile) -> bytes:
        return self.request("GET", f"{self.drive_base}/items/{f.id}/content").content

    def upload(self, path: str, data: bytes, existing: RemoteFile | None = None) -> RemoteFile:
        if len(data) <= self.SIMPLE_UPLOAD_LIMIT:
            url = (f"{self.drive_base}/items/{existing.id}/content" if existing
                   else f"{self._item_url(path)}/content")
            it = self.request("PUT", url, content=data, headers={"Content-Type": "text/markdown"}).json()
        else:
            session_url = (f"{self.drive_base}/items/{existing.id}/createUploadSession" if existing
                           else f"{self._item_url(path)}/createUploadSession")
            upload_url = self.request("POST", session_url, json={"item": {"@microsoft.graph.conflictBehavior": "replace"}}).json()["uploadUrl"]
            it: dict[str, Any] = {}
            for start in range(0, len(data), self.CHUNK):
                chunk = data[start:start + self.CHUNK]
                end = start + len(chunk) - 1
                r = self.client.put(upload_url, content=chunk, headers={
                    "Content-Length": str(len(chunk)), "Content-Range": f"bytes {start}-{end}/{len(data)}"})
                if r.status_code >= 400:
                    raise SyncError(f"upload session failed: {r.status_code} {r.text[:200]}")
                if r.status_code in (200, 201):
                    it = r.json()
        hashes = (it.get("file") or {}).get("hashes", {}) or {}
        return RemoteFile(id=it["id"], path=path, name=it.get("name", PurePosixPath(path).name), size=int(it.get("size", 0)),
                          modified=_iso_to_epoch(it.get("lastModifiedDateTime")),
                          hash=hashes.get("quickXorHash") or hashes.get("sha1Hash") or it.get("cTag") or it.get("eTag"))

    def delete(self, f: RemoteFile) -> None:
        self.request("DELETE", f"{self.drive_base}/items/{f.id}")


# =========================================================================== Zoho WorkDrive
ZOHO_NATIVE = {"zw": "docx", "writer": "docx", "zohosheet": "xlsx", "sheet": "xlsx", "zohoshow": "pptx", "show": "pptx"}


class ZohoWorkDriveProvider(Provider):
    """Zoho WorkDrive REST API v1 (JSON:API).

    Config: ``folder_id`` (team folder or folder resource id), ``client_id``, ``client_secret``,
    ``refresh_token`` (scopes ``WorkDrive.files.ALL,WorkDrive.teamfolders.READ``) and ``data_center``
    (``com``, ``eu``, ``in``, ``com.au``, ``jp``, ``ca``, ``sa``).
    """

    name = "zoho_workdrive"

    def __init__(self, folder_id: str, *, data_center: str = "com", **kw: Any) -> None:
        kw.setdefault("auth_scheme", "Zoho-oauthtoken")
        super().__init__(**kw)
        self.folder_id = folder_id
        self.dc = data_center
        self.api = f"https://www.zohoapis.{data_center}/workdrive/api/v1"
        self.download_base = f"https://download.zoho.{data_center}/v1/workdrive/download"
        self._folder_cache: dict[str, str] = {"": folder_id}

    @staticmethod
    def token_url(data_center: str = "com") -> str:
        return f"https://accounts.zoho.{data_center}/oauth/v2/token"

    def _headers(self) -> dict[str, str]:
        return {"Accept": "application/vnd.api+json"}

    def _children(self, folder_id: str) -> Iterator[dict[str, Any]]:
        offset = 0
        while True:
            data = self.request("GET", f"{self.api}/files/{folder_id}/files", headers=self._headers(),
                                params={"page[limit]": 50, "page[offset]": offset}).json()
            items = data.get("data", [])
            yield from items
            if len(items) < 50:
                break
            offset += 50

    def list_files(self) -> Iterator[RemoteFile]:
        stack = [(self.folder_id, "")]
        while stack:
            fid, prefix = stack.pop()
            for it in self._children(fid):
                a = it.get("attributes", {})
                name = a.get("name", it["id"])
                path = f"{prefix}{name}"
                if a.get("is_folder") or a.get("type") == "folder":
                    self._folder_cache[path] = it["id"]
                    stack.append((it["id"], path + "/"))
                    continue
                ftype = (a.get("type") or "").lower()
                export = ZOHO_NATIVE.get(ftype) if not Path(name).suffix else None
                size = (a.get("storage_info") or {}).get("size_in_bytes") or a.get("size_in_bytes") or 0
                modified = float(a.get("modified_time_in_millisecond", 0) or 0) / 1000
                yield RemoteFile(id=it["id"], path=path + (f".{export}" if export else ""), name=name, size=int(size),
                                 modified=modified, hash=str(a.get("version_id") or a.get("modified_time_in_millisecond") or "") or None,
                                 mime=a.get("type"), export_as=export)

    def download(self, f: RemoteFile) -> bytes:
        params = {"format": f.export_as} if f.export_as else None
        try:
            return self.request("GET", f"{self.download_base}/{f.id}", params=params).content
        except SyncError:
            return self.request("GET", f"{self.api}/download/{f.id}", params=params).content

    def _ensure_folder(self, folder_path: str) -> str:
        if folder_path in self._folder_cache:
            return self._folder_cache[folder_path]
        parent = str(PurePosixPath(folder_path).parent)
        parent_id = self._ensure_folder("" if parent == "." else parent)
        name = PurePosixPath(folder_path).name
        for it in self._children(parent_id):
            if it.get("attributes", {}).get("name") == name and it.get("attributes", {}).get("is_folder"):
                self._folder_cache[folder_path] = it["id"]
                return it["id"]
        body = {"data": {"attributes": {"name": name, "parent_id": parent_id}, "type": "files"}}
        fid = self.request("POST", f"{self.api}/files", json=body,
                           headers={**self._headers(), "Content-Type": "application/vnd.api+json"}).json()["data"]["id"]
        self._folder_cache[folder_path] = fid
        return fid

    def upload(self, path: str, data: bytes, existing: RemoteFile | None = None) -> RemoteFile:
        parent = str(PurePosixPath(path).parent)
        parent_id = self._ensure_folder("" if parent == "." else parent)
        name = PurePosixPath(path).name
        r = self.request("POST", f"{self.api}/upload", headers=self._headers(),
                         data={"parent_id": parent_id, "filename": name, "override-name-exist": "true"},
                         files={"content": (name, data, "text/markdown")})
        body = r.json().get("data", [])
        item = body[0] if isinstance(body, list) and body else body
        attrs = item.get("attributes", {}) if isinstance(item, dict) else {}
        rid = attrs.get("resource_id") or item.get("id")
        return RemoteFile(id=rid, path=path, name=name, size=len(data),
                          modified=float(attrs.get("modified_time_in_millisecond", 0) or 0) / 1000,
                          hash=str(attrs.get("version_id") or "") or None)

    def delete(self, f: RemoteFile) -> None:
        body = {"data": {"attributes": {"status": "51"}, "type": "files"}}  # 51 = move to trash
        self.request("PATCH", f"{self.api}/files/{f.id}", json=body,
                     headers={**self._headers(), "Content-Type": "application/vnd.api+json"})


# =========================================================================== factory
def build_provider(cfg: dict[str, Any], *, cache_dir: Path | None = None, client: httpx.Client | None = None) -> Provider:
    """Create a provider from a config dict (see README for the keys)."""
    kind = cfg.get("provider", "").lower()
    name = cfg.get("name", kind)
    cache = (cache_dir / f"token-{name}.json") if cache_dir else None

    def token(url: str, **extra: Any) -> OAuth2Token | None:
        if cfg.get("access_token") and not cfg.get("refresh_token") and not cfg.get("client_secret"):
            return OAuth2Token(url, cfg.get("client_id", ""), access_token=cfg["access_token"], grant_type="static")
        if not cfg.get("client_id"):
            return None
        return OAuth2Token(url, cfg["client_id"], cfg.get("client_secret"), refresh_token=cfg.get("refresh_token"),
                           access_token=cfg.get("access_token"), cache_file=cache, client=client, **extra)

    if kind in ("google_drive", "gdrive", "google"):
        return GoogleDriveProvider(cfg.get("folder_id", "root"), shared_drive_id=cfg.get("shared_drive_id"),
                                   client=client, token=token(GoogleDriveProvider.TOKEN_URL))
    if kind in ("onedrive", "sharepoint", "graph"):
        tenant = cfg.get("tenant_id", "common")
        tok = token(f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
                    scope=cfg.get("scope") or ("https://graph.microsoft.com/.default" if not cfg.get("refresh_token")
                                               else "offline_access Files.ReadWrite.All Sites.ReadWrite.All"))
        return GraphDriveProvider(cfg.get("folder", ""), drive_id=cfg.get("drive_id"), site_id=cfg.get("site_id"),
                                  site_hostname=cfg.get("site_hostname"), site_path=cfg.get("site_path"),
                                  library=cfg.get("library"), user=cfg.get("user"), client=client, token=tok)
    if kind in ("zoho_workdrive", "zoho", "workdrive"):
        dc = cfg.get("data_center", "com")
        return ZohoWorkDriveProvider(cfg["folder_id"], data_center=dc, client=client,
                                     token=token(ZohoWorkDriveProvider.token_url(dc)))
    if kind == "local":
        return LocalFolderProvider(cfg["path"])
    raise SyncError(f"unknown provider: {kind}")
