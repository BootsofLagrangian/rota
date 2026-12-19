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
    """The login file agy has always used (agy's own name for it is the "legacy" one since 1.6.1)."""
    return cli_dir(gdir) / "antigravity-oauth-token"


def unified_token_file(gdir: Path) -> Path:
    return cli_dir(gdir) / "antigravity-oauth-token-unified"


def unified_marker(gdir: Path) -> Path:
    return cli_dir(gdir) / "antigravity-oauth-token-unified-session"


def live_token_file(gdir: Path) -> Path:
    """The login file agy reads in ``gdir``.

    agy 1.6.1 added a "unified" Google sign-in. ``/logout`` followed by that sign-in deletes
    ``antigravity-oauth-token`` and writes ``antigravity-oauth-token-unified`` plus an empty
    ``antigravity-oauth-token-unified-session`` marker. agy then reads only the unified file while the
    marker exists, and only the old file while it does not; the other file is ignored either way.
    Both files hold the same JSON blob, and either kind of blob works in either file. Checked
    2026-12-19 with ``agy models`` on test directories holding each combination.
    """
    return unified_token_file(gdir) if unified_marker(gdir).exists() else token_file(gdir)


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
