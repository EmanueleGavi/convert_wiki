"""Application configuration.

Configuration is resolved in this order (later wins):
defaults -> ``<vault>/.convertwiki/config.yaml`` -> explicit file -> environment variables.
Environment variables use the ``CONVERTWIKI_`` prefix, e.g. ``CONVERTWIKI_VAULT``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

import yaml


@dataclass
class ChunkingConfig:
    max_tokens: int = 512
    min_tokens: int = 64
    overlap_tokens: int = 64
    include_breadcrumb: bool = True


@dataclass
class Settings:
    vault: Path = Path("./vault")
    host: str = "127.0.0.1"
    port: int = 8765
    api_token: str | None = None          # if set, REST/MCP-HTTP require Bearer token
    webhook_secret: str | None = None     # secret used to verify incoming webhooks
    chunking: ChunkingConfig = field(default_factory=ChunkingConfig)
    sync: dict[str, dict[str, Any]] = field(default_factory=dict)
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    webhooks: list[dict[str, Any]] = field(default_factory=list)

    @property
    def data_dir(self) -> Path:
        d = self.vault / ".convertwiki"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["vault"] = str(self.vault)
        return d


def _merge(settings: Settings, data: dict[str, Any]) -> None:
    for key, value in data.items():
        if key == "vault":
            settings.vault = Path(value).expanduser()
        elif key == "chunking" and isinstance(value, dict):
            for k, v in value.items():
                if hasattr(settings.chunking, k):
                    setattr(settings.chunking, k, v)
        elif hasattr(settings, key):
            setattr(settings, key, value)


def load_settings(config_file: str | Path | None = None, vault: str | Path | None = None) -> Settings:
    settings = Settings()
    env_vault = os.environ.get("CONVERTWIKI_VAULT")
    if vault or env_vault:
        settings.vault = Path(vault or env_vault).expanduser()

    vault_cfg = settings.vault / ".convertwiki" / "config.yaml"
    for path in (vault_cfg, Path(config_file) if config_file else None):
        if path and path.exists():
            _merge(settings, yaml.safe_load(path.read_text(encoding="utf-8")) or {})

    if vault:  # explicit argument always wins
        settings.vault = Path(vault).expanduser()
    env_map = {
        "CONVERTWIKI_HOST": ("host", str),
        "CONVERTWIKI_PORT": ("port", int),
        "CONVERTWIKI_API_TOKEN": ("api_token", str),
        "CONVERTWIKI_WEBHOOK_SECRET": ("webhook_secret", str),
    }
    for env, (attr, cast) in env_map.items():
        if os.environ.get(env):
            setattr(settings, attr, cast(os.environ[env]))
    settings.vault.mkdir(parents=True, exist_ok=True)
    return settings
