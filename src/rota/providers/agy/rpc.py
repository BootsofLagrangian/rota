# Adapted from antigravity-swap 0.3.0 (MIT), Copyright (c) 2026 hrmasss.
# See LICENSES/antigravity-swap.txt and docs/upstream.md.

"""AGY RPC transport with the installed CLI User-Agent."""

import json
import re
import subprocess
import time
import urllib.request

AGY_UA_VERSION_FALLBACK = "1.4.2"
AGY_VERSION_TTL = 3600  # agy auto-updates in place; re-read the version so the User-Agent follows it
_agy_version: tuple[float, str] | None = None


def agy_version(now: float | None = None) -> str:
    """Installed agy CLI version (`agy --version`), re-read hourly; falls back to a known release."""
    global _agy_version
    now = time.time() if now is None else now
    if _agy_version is None or _agy_version[0] <= now:
        version = ""
        try:
            out = subprocess.run(
                ["agy", "--version"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL
            )
            if out.returncode == 0 and out.stdout.strip():
                version = out.stdout.strip().splitlines()[-1].strip()
        except (OSError, subprocess.TimeoutExpired):
            version = ""
        good = version if re.fullmatch(r"\d+(\.\d+)*", version) else AGY_UA_VERSION_FALLBACK
        _agy_version = (now + AGY_VERSION_TTL, good)
    return _agy_version[1]


def agy_rpc(host: str, path: str, body: dict, token: str, track: str | None = None) -> dict:
    """The call aswap makes, identified as the agy CLI. `daily-cloudcode-pa` (the host agy itself uses) lists
    the Gemini quota group only to a `antigravity/cli/<version>` User-Agent; any other client gets just the
    Claude/GPT group. Verified 2026-10-19 by capturing agy's own `/usage` requests: the UA was the sole
    difference.

    ``track`` is the login's ``auth_method`` (:attr:`Credential.account_track`), sent as agy 1.6.1 sends it,
    in ``X-Aicode-Account-Track``. A login from agy's unified sign-in (a different OAuth client) gets no
    Code Assist project from ``loadCodeAssist`` without it, so no quota. Captured 2026-12-19 with
    `agy -p /quota` through a local proxy; the header alone made the difference, and older logins answer
    the same with or without it."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": f"antigravity/cli/{agy_version()}",
    }
    if track:
        headers["X-Aicode-Account-Track"] = track
    req = urllib.request.Request(
        f"https://{host}{path}",
        data=json.dumps(body).encode(),
        method="POST",
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))
