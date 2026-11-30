"""Where rota keeps its saved accounts.

``ROTA_HOME`` overrides the platform default:

- Linux / WSL: ``$XDG_DATA_HOME/rota`` (default ``~/.local/share/rota``)
- macOS: ``~/Library/Application Support/rota``
- Windows: ``%LOCALAPPDATA%\\rota``

Claude Code and Codex accounts live under ``cc/``, Antigravity accounts under ``agy/``.
History and the token ledger are separate (``--data-dir``, ``$XDG_STATE_HOME/rota``).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def store_root() -> Path:
    override = os.environ.get("ROTA_HOME", "")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "rota"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "rota"
    xdg = Path(os.path.expanduser(os.environ.get("XDG_DATA_HOME", "")))
    base = xdg if xdg.is_absolute() else Path.home() / ".local" / "share"
    return base / "rota"


def cc_root() -> Path:
    return store_root() / "cc"


def agy_root() -> Path:
    return store_root() / "agy"
