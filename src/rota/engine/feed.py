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
from ..system.machine import machine

VERSION = 1
INDEX_S = 1800  # the first reading of all transcripts may take this long
LOOK_S, READ_S = 5, 60  # look at the processes, read the transcripts,
QUIET_S = 30  # and say something at least this often
TIDY_S = 3600
DAYS = 33  # of tokens: a month of the reader begins at most this long ago, whatever its time zone
FAMILIES = {"claude", "codex", "agy"}
ROWS_MAX = 20_000  # of tokens; a busy month has about 1,500
LIST_MAX = 2_000  # of anything else
_ODD = re.compile(r"[^\w .,+@/()\[\]:~-]")
# A public name: a family, then versions and variants. One dot between digits is a version, more
# of them are an address.
_FAMILY = r"(?:claude|gpt|chatgpt|codex|codeium|o[1-9]|gemini|gemma|llama|mistral|mixtral|deepseek|qwen|grok|glm|kimi|nova)"
_VENDORS = r"(?:anthropic|openai|google|meta|mistral|mistralai|amazon|deepseek|qwen|x-ai|moonshotai)"
_MODEL = re.compile(
    rf"(?:(?:[a-z]{{2,6}}\.)?{_VENDORS}\.)?{_FAMILY}(?:[a-z0-9]|[-_]|\.(?=\d))*(?:-v\d{{1,2}}:\d{{1,2}}|@\d{{8}}|@latest|@default)?",
    re.I | re.ASCII,
)


def model(name: str) -> str:
    """A model's name as it may leave the machine: a public one, else "other". A model can also be configured as a
    path, an address, or a cloud resource with an account in it."""
    if name.startswith("ft:"):  # a fine-tuned one: base model, organisation, own name
        name = name.split(":")[1]
    elif name.startswith("arn:") or re.fullmatch(rf"{_VENDORS}/[^/]+", name):
        name = name.rsplit("/", 1)[-1]
    if not name or len(name) <= 64 and _MODEL.fullmatch(name) and not re.search(r"\d{10}|\d\.\d+\.\d", name):
        return name
    return "other"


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
        "own": [(family, model(name), n) for family, name, n in r.own],
        "unknown": r.unknown,
        "live": sorted(r.live),
        "open": r.open,
        "spent": r.spent,
        "quarters": r.tally.quarters,
        "last": r.tally.last,
        "fresh": [(_opaque(key), pair) for key, pair in r.tally.fresh if key not in told][:LIST_MAX],
    }


def pack_tokens(rows) -> list[tuple]:
    """Rows of the token table, the oldest left out when there are too many."""
    return [(provider, model(name), *rest) for provider, name, *rest in rows[-ROWS_MAX:]]


def text(value) -> str:
    if not isinstance(value, str):
        raise ValueError("no text")
    return _ODD.sub("", value)[:80]


def _flag(value) -> bool:
    if not isinstance(value, bool):
        raise ValueError("neither yes nor no")
    return value


def _family(value) -> str:
    if value not in FAMILIES:
        raise ValueError("an unknown program")
    return value


def count(value, most: int = 10**9) -> int:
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
        numbers = amount(usd), count(threads), count(subagents), amount(subagents_usd)
        return Node(
            _family(provider),
            text(place),
            _flag(busy),
            *numbers,
            tuple(node(c, depth + 1) for c in _list(calls)),
        )

    def opened(row) -> tuple[str, int, int]:
        provider, working, total = row
        if count(working) > count(total):
            raise ValueError("more at work than there are")
        return _family(provider), working, total

    def pair(row) -> tuple[str, str]:
        caller, callee = row
        return "" if caller == "" else _family(caller), _family(callee)

    return Running(
        roots=tuple(node(r) for r in _list(data["roots"])),
        idle=tuple((_family(p), count(n)) for p, n in _list(data["idle"])),
        calls=tuple((_family(a), _family(b), count(n)) for a, b, n in _list(data["calls"])),
        own=tuple((_family(f), model(text(m)), count(n)) for f, m, n in _list(data["own"])),
        live=frozenset(pair(p) for p in _list(data["live"])),
        open=tuple(opened(row) for row in _list(data["open"])),
        unknown=tuple((_family(f), count(n)) for f, n in _list(data["unknown"])),
        spent=tuple((_family(p), amount(usd)) for p, usd in _list(data["spent"])),
        tally=Tally(
            quarters=tuple((count(q, 2**32 // QUARTER_S), count(n)) for q, n in _list(data["quarters"])),
            last=tuple((pair(p), amount(at, 1e11)) for p, at in _list(data["last"])),
            fresh=tuple((text(key), pair(p)) for key, p in _list(data["fresh"])),
        ),
    )


def tokens(rows) -> list[tuple]:
    """Rows of the token table as another device sent them, without those of a future hour."""
    out, latest = [], int(time.time() // 3600) + 1
    for provider, name, hour, *numbers in _list(rows, ROWS_MAX):
        if len(numbers) != 6:
            raise ValueError("another table")
        amounts = [amount(0 if n is None else n, 1e15) for n in numbers]  # a sum of nothing is null
        if count(hour) <= latest:
            out.append((_family(provider), model(text(name)), hour, *amounts))
    return out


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
    who, generation = machine(monitor.history.own_id())
    told = said = None
    said_at = read_at = tidied_at = float("-inf")  # on a clock that nobody sets back
    while not stop.is_set():
        clock = time.monotonic()
        if clock - tidied_at >= TIDY_S:  # a machine without a board has nothing else that does it
            tidied_at = clock
            monitor.history.forget_old_calls(time.time())
        if whole := clock - read_at >= READ_S:
            read_at = clock
            monitor.ledger.scan(time.time())
        for tries in range(10):
            version, now, found = monitor.history.changes(), time.time(), {}
            if whole:
                monitor.forget_models()  # they count the subagents, and may be a minute older than the tokens
                since = int((now - DAYS * 86400) // 3600)
                found["tokens"] = pack_tokens(monitor.ledger.rows_since(since))
            running = monitor.running(now, alone=True)
            ids = {key for key, _ in running.tally.fresh}  # one that is missing now is too old to come back
            counts = pack(running, ids if told is None else told)
            new = counts.pop("fresh")
            if not (whole or new or counts != said or clock - said_at >= QUIET_S):
                break
            # Of two feeds the one with the higher number never knows less. Another rota that writes all the time
            # cannot keep this one from answering: then the next minute puts it right.
            at = monitor.history.stamp(version if tries < 9 else None)
            if at is None:
                continue
            told, said, said_at = ids, counts, clock
            with turn:
                first.set()
                line = {"v": VERSION, "who": who, "at": [generation, at], "running": {**counts, "fresh": new}}
                write(json.dumps({**line, **found}))
            break
        stop.wait(LOOK_S)
