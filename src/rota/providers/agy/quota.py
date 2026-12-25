# Adapted from antigravity-swap 0.3.0 (MIT), Copyright (c) 2026 hrmasss.
# See LICENSES/antigravity-swap.txt and docs/upstream.md.

"""Quota readings, from the same two RPCs the Antigravity CLI uses.

    POST /v1internal:loadCodeAssist            -> {cloudaicompanionProject}
    POST /v1internal:retrieveUserQuotaSummary  -> {groups: [{displayName, buckets: [
           {bucketId, window, remainingFraction, resetTime}]}]}

Buckets seen so far: ``gemini-5h`` and ``gemini-weekly`` (Gemini models), ``3p-5h`` and
``3p-weekly`` (Claude and GPT models through agy). agy reports what is *left*; aswap shows
what is *used*, so the numbers read like claude-swap's.

Not every limit is visible here. Accounts also hit an "Individual quota reached" ceiling
that this endpoint does not report; ``aswap exec`` catches that one when it happens.
"""

from __future__ import annotations

import time
import urllib.error

from rota.domain.models import number, timestamp
from rota.providers.agy.credentials import parse_rfc3339

from .rpc import agy_rpc as _call

HOSTS = ("daily-cloudcode-pa.googleapis.com", "cloudcode-pa.googleapis.com")
TIMEOUT = 15
WINDOW_ORDER = ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly")


class UsageError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind  # "auth", "http-<code>", "network", "empty"


def fetch(token: str, project: str | None = None, track: str | None = None) -> dict:
    """Fetch and normalize one account's quota. Raises UsageError."""
    last: UsageError | None = None
    for host in HOSTS:
        proj = project
        for attempt in range(2):
            try:
                if not proj:
                    proj = _call(host, "/v1internal:loadCodeAssist", {}, token, track).get(
                        "cloudaicompanionProject"
                    )
                if not proj:
                    last = UsageError("empty", f"{host}: no project in loadCodeAssist")
                    break
                resp = _call(host, "/v1internal:retrieveUserQuotaSummary", {"project": proj}, token, track)
                return {
                    "ts": time.time(),
                    "project": proj,
                    "host": host,
                    "groups": normalize(resp),
                    "banked_resets": banked_resets(resp),
                }
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise UsageError("auth", "access token rejected (401)") from None
                if proj and attempt == 0 and e.code in (403, 404):
                    proj = None  # a stale cached project; ask for it again
                    continue
                last = UsageError(f"http-{e.code}", f"HTTP {e.code} from {host}")
                break
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                last = UsageError("network", f"{host}: {e}")
                break
    raise last or UsageError("network", "no host answered")


def normalize(resp: dict) -> list[dict]:
    groups = []
    for g in resp.get("groups") or []:
        buckets = []
        for b in g.get("buckets") or []:
            if b.get("disabled") or b.get("remainingFraction") is None:
                continue
            buckets.append(
                {
                    "bucket_id": b.get("bucketId") or "",
                    "window": b.get("window") or "",
                    "remaining_fraction": float(b["remainingFraction"]),
                    "reset_time": b.get("resetTime") or "",
                }
            )
        if buckets:
            groups.append({"display_name": g.get("displayName") or "", "buckets": buckets})
    return groups


def banked_resets(resp: dict) -> dict | None:
    """``{"available": n, "earliestExpiresAt": time}`` for resets Google granted, None when it sent none.

    agy 1.6.4 reads ``bankedResets: [{resetId, displayLabel, remainingCount, bucketIds, expireTime, claimable,
    ineligibleReason}]`` from this reply. The names come from its message definitions: on 2026-12-24 no account
    seen here had one. A zero count is left out of the JSON. rota only shows them and never claims one."""
    rows, now = resp.get("bankedResets"), time.time()
    available, expiries = 0, []
    for r in rows if isinstance(rows, list) else ():
        if not isinstance(r, dict):
            continue
        count, at = int(number(r.get("remainingCount")) or 0), r.get("expireTime")
        expires = timestamp(at) if isinstance(at, str) else None
        if count < 1 or (expires is not None and expires <= now):
            continue
        available += count
        if expires is not None:
            expiries.append((expires, at))
    if not available:
        return None
    return {"available": available, "earliestExpiresAt": min(expiries)[1] if expiries else None}


def windows(reading: dict | None) -> dict[str, dict]:
    """{bucket_id: {"used": pct, "resets_at": epoch|None}} for one reading."""
    out: dict[str, dict] = {}
    for g in (reading or {}).get("groups") or []:
        for b in g.get("buckets") or []:
            used = round((1.0 - float(b.get("remaining_fraction", 1.0))) * 100.0, 1)
            out[b.get("bucket_id", "")] = {
                "used": max(0.0, min(100.0, used)),
                "resets_at": parse_rfc3339(b.get("reset_time")),
            }
    return out
