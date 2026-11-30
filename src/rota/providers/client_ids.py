"""OAuth client ids, read from what is already on this machine instead of being shipped with rota.

- Codex: the saved login's own tokens name their client (``client_id`` in the access token, ``aud`` in the
  id token), so every saved account refreshes as the client that issued it.
- Claude Code: the installed ``claude`` executable carries its client id. The scan takes about a second on the
  native binary, so the result is cached per executable (path, size, mtime) under the rota store.
  ``ROTA_CLAUDE_CLIENT_ID`` overrides both.
"""

from __future__ import annotations

import base64
import json
import mmap
import os
import re
import shutil
import threading
from pathlib import Path
from typing import Any

from rota.system.datadir import cc_root

_CLAUDE_ID = re.compile(
    rb'[,{]CLIENT_ID:"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"'
)
_lock = threading.Lock()
_memo: dict[tuple[str, int, int], str | None] = {}


def _jwt_payload(token: Any) -> dict[str, Any]:
    if not isinstance(token, str):
        return {}
    pieces = token.split(".")
    if len(pieces) != 3:
        return {}
    try:
        raw = base64.urlsafe_b64decode(pieces[1] + "=" * (-len(pieces[1]) % 4))
        claims = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


def codex_client_id(auth: dict[str, Any]) -> str | None:
    """The OAuth client that issued this Codex login, or None when the tokens do not say."""
    tokens = auth.get("tokens")
    if not isinstance(tokens, dict):
        return None
    cid = _jwt_payload(tokens.get("access_token")).get("client_id")
    if isinstance(cid, str) and cid:
        return cid
    aud = _jwt_payload(tokens.get("id_token")).get("aud")
    if isinstance(aud, list):
        aud = next((a for a in aud if isinstance(a, str) and a), None)
    return aud if isinstance(aud, str) and aud else None


def _claude_candidates() -> list[Path]:
    seen: list[Path] = []
    found = shutil.which("claude")
    home = Path.home()
    for raw in (found, home / ".local" / "bin" / "claude", home / ".claude" / "local" / "claude"):
        if not raw:
            continue
        try:
            path = Path(raw).resolve()
        except OSError:
            continue
        if path.is_file() and path not in seen:
            seen.append(path)
    return seen


def scan_claude_executable(path: Path) -> str | None:
    """The first ``CLIENT_ID:"<uuid>"`` in a Claude Code executable or bundled ``cli.js``."""
    try:
        with open(path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as data:
            match = _CLAUDE_ID.search(data)
            return bytes(match.group(1)).decode("ascii") if match else None
    except (OSError, ValueError):
        return None


def _cache_file() -> Path:
    return cc_root() / "cache" / "claude-client.json"


def _read_cache() -> dict[str, Any]:
    try:
        data = json.loads(_cache_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_cache(entry: dict[str, Any]) -> None:
    target = _cache_file()
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(entry), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        pass


def claude_client_id() -> str | None:
    """Claude Code's OAuth client id, or None when no installed executable reveals it."""
    override = os.environ.get("ROTA_CLAUDE_CLIENT_ID", "").strip()
    if override:
        return override
    with _lock:
        for path in _claude_candidates():
            try:
                st = path.stat()
            except OSError:
                continue
            key = (str(path), st.st_size, st.st_mtime_ns)
            if key in _memo:
                if _memo[key]:
                    return _memo[key]
                continue
            cached = _read_cache()
            if [cached.get("path"), cached.get("size"), cached.get("mtime_ns")] == list(key):
                cid = cached.get("client_id") or None
            else:
                cid = scan_claude_executable(path)
                _write_cache({"path": key[0], "size": key[1], "mtime_ns": key[2], "client_id": cid})
            _memo[key] = cid
            if cid:
                return cid
    return None
