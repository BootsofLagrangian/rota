"""OAuth client ids, read from what is already on this machine instead of being shipped with rota.

- Codex: the saved login's own tokens name their client (``client_id`` in the access token, ``aud`` in the
  id token), so every saved account refreshes as the client that issued it.
- Claude Code: the installed ``claude`` executable carries its client id. Up to 2.1.337 it reads
  ``CLIENT_ID:"<uuid>"``; from 2.1.339 the native binary keeps it in a string table right after its
  ``.../oauth/code/success?app=claude-code`` return URL. The scan takes about a second on the native binary, so
  the result is cached per executable (path, size, mtime) under the rota store. When the current executable
  reveals nothing (a new layout), the other installed versions are scanned, then the last id ever found is
  used: the client id has not changed across releases, and refreshing must not stop on an update.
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

_UUID = rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_CLAUDE_ID = (
    re.compile(rb'[,{]CLIENT_ID:"(' + _UUID + rb')"'),  # bundled cli.js and native builds up to 2.1.337
    # Native string table, 2.1.339+: strings sit back to back, so the marker can be followed by several UUIDs.
    # The first is often a placeholder (00000000-0000-4000-8000-...); the client id comes after it.
    re.compile(rb"oauth/code/success%3Fapp%3Dclaude-code((?:" + _UUID + rb"){1,4})"),
)
# Bump when _CLAUDE_ID changes: every cached result of an older scanner, found or not, is rescanned.
# 3: version 2 took the placeholder UUID that precedes the real id in the 2.1.339+ string table.
SCAN_VERSION = 3
_UUID_RUN = re.compile(_UUID)


def _real_id(run: bytes) -> str | None:
    """The first UUID in a back-to-back run that is not a zero placeholder."""
    for match in _UUID_RUN.finditer(run):
        uuid = match.group(0).decode("ascii")
        if not uuid.startswith("00000000-"):
            return uuid
    return None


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
    versions = home / ".local" / "share" / "claude" / "versions"
    try:
        installed = sorted(versions.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        installed = []
    for raw in (found, home / ".local" / "bin" / "claude", home / ".claude" / "local" / "claude", *installed):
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
    """The client id in a Claude Code executable or bundled ``cli.js``, in any layout rota knows."""
    try:
        with open(path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as data:
            for pattern in _CLAUDE_ID:
                for match in pattern.finditer(data):
                    cid = _real_id(bytes(match.group(1)))
                    if cid:
                        return cid
            return None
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
            cache = _read_cache()
            if cache.get("scan") != SCAN_VERSION or not isinstance(cache.get("entries"), dict):
                cache = {"scan": SCAN_VERSION, "entries": {}, "last_client_id": None}
            hit = cache["entries"].get(key[0])
            if isinstance(hit, dict) and [hit.get("size"), hit.get("mtime_ns")] == [key[1], key[2]]:
                cid = hit.get("client_id") or None
            else:
                cid = scan_claude_executable(path)
                cache["entries"][key[0]] = {"size": key[1], "mtime_ns": key[2], "client_id": cid}
                if cid:
                    cache["last_client_id"] = cid
                _write_cache(cache)
            _memo[key] = cid
            if cid:
                return cid
        cache = _read_cache()
        last = cache.get("last_client_id") if cache.get("scan") == SCAN_VERSION else None
        return last if isinstance(last, str) and last else None
