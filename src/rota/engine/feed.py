"""What one device tells the board of another: `rota feed`, one JSON object per line.

Counts, model names and the names of working directories. No account, no address, no login, no transcript and no
command. The board runs it over ssh and keeps the connection open, so that a change is there within seconds and
nothing has to be started again and again. It ends when its input closes, which is when the board is gone.
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime

from ..domain.running import Node, Running, Tally

VERSION = 1
LOOK_S, READ_S, QUIET_S = (
    5,
    60,
    30,
)  # look at the processes, read the transcripts, and say something at least this often
FAMILIES = {"claude", "codex", "agy"}
_ODD = re.compile(r"[^\w .,+@/()\[\]:-]")


def pack(r: Running) -> dict:
    def node(n: Node) -> list:
        row = [n.provider, n.place, n.busy, n.usd, n.threads, n.subagents, n.subagents_usd]
        return [*row, [node(c) for c in n.calls]]

    return {
        "roots": [node(n) for n in r.roots],
        "calls": r.calls,
        "own": r.own,
        "unknown": r.unknown,
        "live": sorted(r.live),
        "open": r.open,
        "days": r.tally.days,
        "recent": sorted(r.tally.recent),
        "fresh": r.tally.fresh,
    }


def _text(value) -> str:
    return _ODD.sub("", str(value))[:80]


def _family(value) -> str:
    if value not in FAMILIES:
        raise ValueError("an unknown program")
    return value


def unpack(data: dict) -> Running:
    """The other way round. The text comes from another machine: only what is expected gets through."""

    def node(row, depth: int = 0) -> Node:
        provider, place, busy, usd, threads, subagents, subagents_usd, calls = row
        below = tuple(node(c, depth + 1) for c in calls) if depth < 20 else ()
        numbers = float(usd), int(threads), int(subagents), float(subagents_usd)
        return Node(_family(provider), _text(place), bool(busy), *numbers, below)

    def pair(row) -> tuple[str, str]:
        caller, callee = row
        return caller and _family(caller), _family(callee)

    opened = tuple((_family(p), int(w), int(n)) for p, w, n in data["open"])
    return Running(
        tuple(node(r) for r in data["roots"]),
        tuple((p, n - w) for p, w, n in opened if n > w),
        tuple((_family(a), _family(b), int(n)) for a, b, n in data["calls"]),
        tuple((_family(f), _text(m), int(n)) for f, m, n in data["own"]),
        frozenset(pair(p) for p in data["live"]),
        opened,
        tuple((_family(f), int(n)) for f, n in data["unknown"]),
        Tally(
            days=tuple((_text(day), int(n)) for day, n in data["days"]),
            recent=frozenset(pair(p) for p in data["recent"]),
            fresh=tuple((_text(key), pair(p)) for key, p in data["fresh"]),
        ),
    )


def tokens(rows) -> list[tuple]:
    """Rows of the token table as another device sent them."""
    out = []
    for provider, model, hour, *numbers in rows:
        if len(numbers) != 6:
            raise ValueError("another table")
        out.append((_family(provider), _text(model), int(hour), *(float(n or 0) for n in numbers)))
    return out


def first_hour(now: float) -> int:
    """From where on a board needs the tokens: the month, and the last seven days."""
    month = datetime.fromtimestamp(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return int(min(month.timestamp(), now - 8 * 86400) // 3600)


def serve(monitor, write, stop: threading.Event) -> None:
    """Say what there is, and then what changes, until `stop`."""
    said, said_at, read_at = None, 0.0, 0.0
    while not stop.is_set():
        now = time.time()
        if now - read_at >= READ_S:
            read_at = now
            monitor.ledger.scan(now)
            write(json.dumps({"v": VERSION, "tokens": monitor.ledger.rows_since(first_hour(now))}))
        running = pack(monitor.running(now, alone=True))
        if running != said or now - said_at >= QUIET_S:
            said, said_at = running, now
            write(json.dumps({"v": VERSION, "running": running}))
        stop.wait(LOOK_S)
