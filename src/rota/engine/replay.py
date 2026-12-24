"""A masked copy of the board's real readings that anyone can draw again: `rota list --replay FILE`.

A repairing agent must see the user's board, not imagine one, and must not get near the stores or logins. The
copy keeps what the drawing depends on (values, plans, name lengths, ages) and replaces who the accounts are.
Times move with the clock, so a copy drawn an hour later shows the same ages and countdowns. Usage history is
not part of it, so trends and forecasts can differ from the live board.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, replace
from datetime import datetime

from ..domain.models import Account, ProviderState, state_from_dict
from .inbox import scrub

VERSION = 1
_EXPIRY = re.compile(r"expiry \d\d/\d\d \d\d:\d\d")  # written in the time zone of the board it came from
_TIMES = ("observed_at", "limited_until", "access_expires_at", "login_expires_at", "retry_at", "fresh_until")


def alias(label: str, n: int) -> str:
    """A made-up address of the same length, so that what gets cut off on the real board is cut off here."""
    tail = f"{n}@example.test"
    return "a" * max(1, len(label) - len(tail)) + tail


def masked(states: list[ProviderState]) -> list[ProviderState]:
    """The same board with made-up account names. Identities stay, for looking up history on this machine."""
    out, n = [], 0
    for state in states:
        accounts = []
        for a in state.accounts:
            n += 1
            accounts.append(replace(a, label=alias(a.label, n)))
        out.append(replace(state, accounts=accounts, notice=None))
    return out


def pack(states: list[ProviderState], now: float, pool: str = "all", identities=()) -> str:
    rows = []
    for state in masked(states):
        accounts = [replace(a, identity=f"account-{a.slot}", account_id="") for a in state.accounts]
        row = asdict(replace(state, accounts=accounts))
        rows.append(_clean(row, identities))
    return json.dumps(
        {"schemaVersion": VERSION, "savedAt": now, "pool": pool, "providers": rows},
        ensure_ascii=False,
        indent=1,
    )


def _clean(value, identities, key=""):
    if isinstance(value, dict):
        return {k: _clean(v, identities, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v, identities) for v in value]
    if isinstance(value, str) and key != "label":
        return scrub(value, identities)
    return value


def unpack(text: str, now: float) -> tuple[list[ProviderState], str]:
    """(states with their times moved to ``now``, pool). Raises ValueError for anything else than a copy."""
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("schemaVersion") != VERSION or "savedAt" not in data:
        raise ValueError("not a rota replay file")
    shift = now - float(data["savedAt"])
    states = []
    for row in data["providers"]:
        state = state_from_dict(row)
        states.append(replace(state, accounts=[_moved(a, shift) for a in state.accounts]))
    return states, str(data.get("pool") or "all")


def _moved(a: Account, shift: float) -> Account:
    times = {k: v + shift for k in _TIMES if (v := getattr(a, k)) is not None}
    windows = tuple(
        w if w.resets_at is None else replace(w, resets_at=w.resets_at + shift) for w in a.windows
    )
    benefits = tuple(
        b
        if b.expires_at is None
        else replace(
            b,
            expires_at=b.expires_at + shift,
            value=_EXPIRY.sub(f"expiry {datetime.fromtimestamp(b.expires_at + shift):%m/%d %H:%M}", b.value),
        )
        for b in a.benefits
    )
    return replace(a, windows=windows, benefits=benefits, **times)
