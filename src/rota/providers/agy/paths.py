# Adapted from antigravity-swap 0.3.0 (MIT), Copyright (c) 2026 hrmasss.
# See LICENSES/antigravity-swap.txt and docs/upstream.md.

"""Where things live: rota's Antigravity store and agy's default directory."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from rota.system.datadir import agy_root

IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"


def data_dir() -> Path:
    """rota's Antigravity account store (``<rota store>/agy``, see :mod:`rota.system.datadir`)."""
    return agy_root()


def gemini_dir() -> Path:
    """agy's default directory (what plain ``agy`` uses). ``ROTA_GEMINI_DIR`` overrides it."""
    override = os.environ.get("ROTA_GEMINI_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".gemini"


def cli_dir(gdir: Path) -> Path:
    return gdir / "antigravity-cli"


def token_file(gdir: Path) -> Path:
    return cli_dir(gdir) / "antigravity-oauth-token"


def accounts_file() -> Path:
    return data_dir() / "accounts.json"


def credentials_dir() -> Path:
    return data_dir() / "credentials"


def usage_dir() -> Path:
    return data_dir() / "usage"


def sessions_dir() -> Path:
    return data_dir() / "sessions"


def session_dir(slot: int) -> Path:
    return sessions_dir() / str(slot)


def settings_file() -> Path:
    return data_dir() / "settings.json"


def state_file() -> Path:
    return data_dir() / "autoswitch_state.json"


def lock_file() -> Path:
    return data_dir() / ".lock"
