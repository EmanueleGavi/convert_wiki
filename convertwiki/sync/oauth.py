"""OAuth2 authorization-code helpers to obtain refresh tokens for each provider."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

import httpx

AUTH = {
    "google_drive": {
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "scope": "https://www.googleapis.com/auth/drive",
        "extra": {"access_type": "offline", "prompt": "consent"},
    },
    "onedrive": {
        "authorize": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
        "token": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        "scope": "offline_access Files.ReadWrite.All Sites.ReadWrite.All",
        "extra": {},
    },
    "zoho_workdrive": {
        "authorize": "https://accounts.zoho.{dc}/oauth/v2/auth",
        "token": "https://accounts.zoho.{dc}/oauth/v2/token",
        "scope": "WorkDrive.files.ALL,WorkDrive.teamfolders.READ,WorkDrive.workspace.READ",
        "extra": {"access_type": "offline", "prompt": "consent"},
    },
}
AUTH["sharepoint"] = AUTH["onedrive"]


def _urls(provider: str, cfg: dict[str, Any]) -> dict[str, Any]:
    if provider not in AUTH:
        raise ValueError(f"no OAuth flow for provider {provider}")
    spec = AUTH[provider]
    fmt = {"tenant": cfg.get("tenant_id", "common"), "dc": cfg.get("data_center", "com")}
    return {**spec, "authorize": spec["authorize"].format(**fmt), "token": spec["token"].format(**fmt)}


def authorization_url(provider: str, cfg: dict[str, Any], redirect_uri: str, state: str = "convertwiki") -> str:
    spec = _urls(provider, cfg)
    params = {"client_id": cfg["client_id"], "redirect_uri": redirect_uri, "response_type": "code",
              "scope": cfg.get("scope") or spec["scope"], "state": state, **spec["extra"]}
    return f"{spec['authorize']}?{urlencode(params)}"


def exchange_code(provider: str, cfg: dict[str, Any], code: str, redirect_uri: str,
                  client: httpx.Client | None = None) -> dict[str, Any]:
    spec = _urls(provider, cfg)
    client = client or httpx.Client(timeout=30)
    r = client.post(spec["token"], data={"client_id": cfg["client_id"], "client_secret": cfg.get("client_secret", ""),
                                         "code": code, "redirect_uri": redirect_uri, "grant_type": "authorization_code"})
    r.raise_for_status()
    return r.json()
