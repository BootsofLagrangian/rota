"""What one device tells the board of another: `rota feed`, one JSON object per line.

Counts, amounts, model names and the names of working directories. No account, address, login, transcript, path or
command. The board runs it over ssh and keeps the connection open, so that a change is there within seconds and
nothing has to be started again and again. It ends when its input closes, which is when the board is gone.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time

from ..domain.running import QUARTER_S, Node, Running, Tally

VERSION = 1
INDEX_S = 1800  # the first reading of all transcripts may take this long
LOOK_S, READ_S = 5, 60  # look at the processes, read the transcripts,
QUIET_S = 30  # and say something at least this often
DAYS = 33  # of tokens: a month of the reader begins at most this long ago, whatever its time zone
FAMILIES = {"claude", "codex", "agy"}
ROWS_MAX = 20_000  # of tokens; a busy month has about 1,500
LIST_MAX = 2_000  # of anything else
_ODD = re.compile(r"[^\w .,+@/()\[\]:~-]")


def _opaque(key: str) -> str:
    """An id that stays the same and says nothing: the real one can be the path of a transcript."""
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def pack(r: Running, told=()) -> dict:
    """The counts, without the new calls whose ids are in `told`."""

    def node(n: Node) -> list:
        row = [n.provider, n.place, n.busy, n.usd, n.threads, n.subagents, n.subagents_usd]
        return [*row, [node(c) for c in n.calls]]

    return {
        "roots": [node(n) for n in r.roots],
        "idle": r.idle,
        "calls": r.calls,
        "own": r.own,
        "unknown": r.unknown,
        "live": sorted(r.live),
        "open": r.open,
        "spent": r.spent,
        "quarters": r.tally.quarters,
        "recent": sorted(r.tally.recent),
        "fresh": [(_opaque(key), pair) for key, pair in r.tally.fresh if key not in told][:LIST_MAX],
    }


def text(value) -> str:
    return _ODD.sub("", str(value))[:80]


def _family(value) -> str:
    if value not in FAMILIES:
        raise ValueError("an unknown program")
    return value


def _count(value, most: int = 10**9) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= most:
        raise ValueError("no count")
    return value


def amount(value, most: float = 1e7) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= most:
        raise ValueError("no amount")  # nor is NaN, which is not in any range
    return float(value)


def _list(value, most: int = LIST_MAX) -> list:
    if not isinstance(value, list) or len(value) > most:
        raise ValueError("no list, or too long a one")
    return value


def unpack(data: dict) -> Running:
    """The other way round. This comes from another machine: only what is expected gets through."""
    left = [LIST_MAX]

    def node(row, depth: int = 0) -> Node:
        provider, place, busy, usd, threads, subagents, subagents_usd, calls = row
        left[0] -= 1
        if left[0] < 0 or depth > 20:
            raise ValueError("too many agents")
        numbers = amount(usd), _count(threads), _count(subagents), amount(subagents_usd)
        return Node(
            _family(provider),
            text(place),
            bool(busy),
            *numbers,
            tuple(node(c, depth + 1) for c in _list(calls)),
        )

    def pair(row) -> tuple[str, str]:
        caller, callee = row
        return "" if caller == "" else _family(caller), _family(callee)

    return Running(
        roots=tuple(node(r) for r in _list(data["roots"])),
        idle=tuple((_family(p), _count(n)) for p, n in _list(data["idle"])),
        calls=tuple((_family(a), _family(b), _count(n)) for a, b, n in _list(data["calls"])),
        own=tuple((_family(f), text(m), _count(n)) for f, m, n in _list(data["own"])),
        live=frozenset(pair(p) for p in _list(data["live"])),
        open=tuple((_family(p), _count(w), _count(n)) for p, w, n in _list(data["open"])),
        unknown=tuple((_family(f), _count(n)) for f, n in _list(data["unknown"])),
        spent=tuple((_family(p), amount(usd)) for p, usd in _list(data["spent"])),
        tally=Tally(
            quarters=tuple((_count(q, 2**32 // QUARTER_S), _count(n)) for q, n in _list(data["quarters"])),
            recent=frozenset(pair(p) for p in _list(data["recent"])),
            fresh=tuple((text(key), pair(p)) for key, p in _list(data["fresh"])),
        ),
    )


def tokens(rows) -> list[tuple]:
    """Rows of the token table as another device sent them, without those of a future hour."""
    out, latest = [], int(time.time() // 3600) + 1
    for provider, model, hour, *numbers in _list(rows, ROWS_MAX):
        if len(numbers) != 6:
            raise ValueError("another table")
        amounts = (amount(n or 0, 1e15) for n in numbers)
        if _count(hour) <= latest:
            out.append((_family(provider), text(model), hour, *amounts))
    return out


def _look(monitor, now: float, whole: bool) -> tuple[Running, dict, float]:
    """The counts, if `whole` with the tokens, and when they were taken. They are of that moment: when another rota
    wrote in between, they are read again. So of two feeds the later one never knows less."""
    for _ in range(10):
        before, found = monitor.history.changes(), {}
        if whole:
            monitor.forget_models()  # they count the subagents, and may be a minute older than the tokens
            since = int((now - DAYS * 86400) // 3600)
            found["tokens"] = monitor.ledger.rows_since(since)[-ROWS_MAX:]
        running = monitor.running(now, alone=True)
        taken = time.time()
        if not whole or monitor.history.changes() == before:
            break
    return running, found, taken


def serve(monitor, write, stop: threading.Event) -> None:
    """Say what there is, and then what changes, until `stop`. Tokens never come without the counts of the same
    moment. The first reading can take minutes: empty lines meanwhile show that it goes on. After it only counts
    are a sign of life, so that the reader notices when they stop. A call is told as new once; those from before the
    first counts never are."""
    first, turn = threading.Event(), threading.Lock()

    def reading() -> None:
        for _ in range(int(INDEX_S / QUIET_S)):
            if first.wait(QUIET_S) or stop.is_set():
                return
            with turn:
                if first.is_set():
                    return
                try:
                    write(json.dumps({"v": VERSION}))
                except OSError:
                    return stop.set()

    threading.Thread(target=reading, daemon=True).start()
    who, told, said, said_at, read_at = monitor.history.machine_id(), None, None, 0.0, 0.0
    while not stop.is_set():
        now = time.time()
        if whole := now - read_at >= READ_S:
            read_at = now
            monitor.ledger.scan(now)
        running, found, taken = _look(monitor, now, whole)
        ids = {
            key for key, _ in running.tally.fresh
        }  # one that is not among them any more is too old to come back
        found["running"] = pack(running, ids if told is None else told)
        new = found["running"].pop("fresh")
        if whole or new or found["running"] != said or now - said_at >= QUIET_S:
            told, said, said_at = ids, dict(found["running"]), now
            found["running"]["fresh"] = new
            with turn:
                first.set()
                write(json.dumps({"v": VERSION, "who": who, "at": taken, **found}))
        stop.wait(LOOK_S)
