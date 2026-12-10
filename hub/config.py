"""Load hub.yaml and channels.yaml with defaults."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml

REPO_CONFIG = Path(__file__).resolve().parent.parent / "config"


def _config_path() -> Path:
    env = os.environ.get("CAMPHUB_CONFIG")
    if env:
        return Path(env)
    etc = Path("/etc/camphub/hub.yaml")
    return etc if etc.exists() else REPO_CONFIG / "hub.yaml"


@lru_cache(maxsize=1)
def load() -> dict:
    with open(_config_path()) as f:
        return yaml.safe_load(f) or {}


def load_channels(path: str | Path | None = None) -> dict:
    if path is None:
        path = load().get("paths", {}).get("channels")
        if not path or not Path(path).exists():
            path = REPO_CONFIG / "channels.yaml"
    with open(path) as f:
        return yaml.safe_load(f) or {}


def channel_index(channels: dict | None = None) -> dict[str, dict]:
    """label -> channel dict (with dongle name added)."""
    channels = channels or load_channels()
    out = {}
    for d in channels.get("dongles", []):
        for ch in d.get("channels") or []:
            out[ch["label"]] = {**ch, "dongle": d["name"]}
    return out
