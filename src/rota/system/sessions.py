"""Which sessions a command or another session started, from what the CLIs already keep on disk.

Watching processes (`agents`) misses a call made while no board was open, and one that runs in a terminal of its
own (tmux, nohup), where the parent process is not the agent. The session it leaves behind still says so:

- Codex lists its threads in `state_<n>.sqlite`: source `exec`, or the thread that spawned it.
- Claude Code writes an `entrypoint` into the first record of a transcript: `sdk-cli` for `claude -p`.
- Antigravity lists its conversations in `conversation_summaries.db`, with the parent of a subagent. What
  `agy -p` starts carries no mark; only watching processes finds that.

A look costs a few milliseconds. These files belong to other programs: they are only read, they may be rewritten
at any moment, and anything unexpected in one means that it is skipped. `Callers` then finds who gave the command:
it reads the seconds around the start in the records of the agents that were at work, and keeps only whose record
it was.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from .shell import launches

HEAD = 65536
HEAD_MAX = 8 << 20  # a first message can be long, and the entrypoint follows it
# How long before the session the command is on record. Antigravity dates it when the model begins to answer.
BEFORE_S, AFTER_S = {"claude": 20.0, "codex": 20.0, "agy": 120.0}, 3.0
SLACK_S = 60.0  # records of parallel work can stand this far out of order
STAMP = re.compile(rb'"(?:timestamp|created_at)":\s*"(\d{4}-[^"]{10,40})"')
ENTRY = re.compile(rb'"entrypoint":\s*"([^"]+)"')
CWD = re.compile(rb'"cwd":\s*"([^"]+)"')
TEXT = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"""
CODE = re.compile(  # Codex runs commands from a script: tools.exec_command({workdir: "…", cmd: "…"})
    rf"""\bexec_command\s*\(\s*\{{(?:\s*["']?\w+["']?\s*:\s*(?:{TEXT}|[^,{{}}"'`]*),)*"""
    rf"""\s*["']?cmd["']?\s*:\s*(?:String\.raw\s*)?({TEXT})"""
    rf"""|{TEXT}|//[^\n]*|/\*.*?\*/""",  # other texts and comments, whole, so that nothing inside them is found
    re.S,
)
ESCAPES = {"n": "\n", "t": "\t", "\n": ""}


@dataclass(frozen=True)
class Started:
    provider: str
    session: str  # as in Agent.sessions: session id (Claude, Antigravity) or rollout path (Codex)
    at: float
    place: str = ""  # its working directory
    own: bool = False  # another session of the same CLI started it (a subagent)
    parent: str = ""  # that session, where the CLI names it in the same way


def _epoch(stamp) -> float | None:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (ValueError, TypeError):
        return None


def _dated(data: bytes) -> float | None:
    found = STAMP.search(data)
    return _epoch(found[1].decode("ascii", "replace")) if found else None


def _query(path: Path, sql: str, args: tuple) -> list[tuple]:
    """A file without a journal is at rest and is read as it is: opening it the usual way could create files next to
    it. With one, SQLite needs its usual locks to see what is committed; the data itself is only read."""
    active = any(os.path.exists(f"{path}{end}") for end in ("-wal", "-journal"))
    how = "mode=ro" if active else "mode=ro&immutable=1"
    with closing(sqlite3.connect(f"file:{quote(str(path))}?{how}", uri=True, timeout=1)) as db:
        return db.execute(sql, args).fetchall()


def _codex(root: Path, since: float) -> list[Started]:
    indexes = [
        (int(m[1]), p) for p in root.parent.glob("state_*.sqlite") if (m := re.search(r"_(\d+)\.", p.name))
    ]
    if not indexes:
        return []
    rows = _query(
        max(indexes)[1],
        "SELECT rollout_path, created_at, cwd, source FROM threads WHERE created_at >= ? "
        "AND (source = 'exec' OR source LIKE '%\"thread_spawn\"%')",
        (since,),
    )
    return [Started("codex", path, float(at), cwd or "", source != "exec") for path, at, cwd, source in rows]


def _claude(root: Path, since: float, known: dict[str, Started | int | None]) -> list[Started]:
    out = []
    for path in root.glob("*/*.jsonl"):
        try:
            stat, name = path.stat(), str(path)
            if stat.st_mtime < since:
                continue
            found = known.get(name, 0)
            if (
                isinstance(found, int) and stat.st_size > found
            ):  # so far the first `found` bytes did not say it
                found = known[name] = _claude_start(name, stat.st_size)
        except OSError:  # gone in the meantime
            continue
        if isinstance(found, Started) and found.at >= since:
            out.append(found)
    return out


def _claude_start(path: str, size: int) -> Started | int | None:
    """The session, None when a person opened it, or `size` while its first record does not say yet."""
    head = b""
    with open(path, "rb") as f:
        while more := f.read(max(HEAD, len(head))):
            head += more
            if (entry := ENTRY.search(head)) and (at := _dated(head)) is not None:
                if not entry[1].startswith(b"sdk"):
                    return None
                cwd = CWD.search(head)
                place = cwd[1].decode("utf-8", "replace") if cwd else ""
                return Started("claude", os.path.basename(path)[:-6], at, place)
            if len(head) >= HEAD_MAX:
                return None
    return size


def _agy(root: Path, since: float, known: dict[str, Started | int | None]) -> list[Started]:
    path = root.parent / "conversation_summaries.db"
    if not path.exists():
        return []
    day = datetime.fromtimestamp(since - 86400).strftime("%Y-%m-%d")  # stored as text, with a time zone
    out = []
    for name, parent in _query(
        path,
        "SELECT conversation_id, parent_conversation_id FROM conversation_summaries "
        "WHERE last_modified_time >= ? AND parent_conversation_id != ''",
        (day,),
    ):
        if name not in known:  # the list only has the last change; the first record has the start
            try:
                with open(_record_file("agy", str(root / f"{name}.db")), "rb") as f:
                    at = _dated(f.read(HEAD))
            except OSError:
                continue
            if at is None:
                continue
            known[name] = Started("agy", name, at, "", True, parent)
        if known[name].at >= since:
            out.append(known[name])
    return out


def started(roots: dict[str, Path], since: float, known: dict) -> list[Started]:
    """Sessions since then that no person opened, oldest first. `roots` are the transcript folders; `known` is kept
    by the caller between looks, so that a transcript is opened once."""
    out: list[Started] = []
    looks = {"codex": _codex, "claude": lambda *a: _claude(*a, known), "agy": lambda *a: _agy(*a, known)}
    for provider, look in looks.items():
        if provider in roots:
            try:
                out += look(roots[provider], since)
            except (
                OSError,
                sqlite3.Error,
                ValueError,
                TypeError,
                AttributeError,
            ):  # gone, or of another shape
                continue
    return sorted(out, key=lambda s: s.at)


def _unquote(literal: str) -> str:
    """The text of a quoted literal; whatever follows the closing quote is dropped."""
    body = re.match(rf"(?:\\.|[^\\{literal[0]}])*", literal[1:], re.S)[0]
    return re.sub(r"\\(u[0-9a-fA-F]{4}|.)", _unescape, body, flags=re.S)


def _unescape(m: re.Match) -> str:
    return chr(int(m[1][1:], 16)) if len(m[1]) == 5 else ESCAPES.get(m[1], m[1])


def _commands(provider: str, record: dict) -> list[str]:
    """The shell commands that a record runs; none for a tool that edits, writes or searches."""
    if provider == "claude":
        content = (record.get("message") or {}).get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        found = [
            b["input"].get("command")
            for b in blocks
            if b.get("type") == "tool_use" and b.get("name") == "Bash"
        ]
    elif provider == "agy":
        calls = [c for c in record.get("tool_calls") or [] if c.get("name") == "run_command"]
        found = [(c.get("args") or {}).get("CommandLine") for c in calls]
        # Quoted once more, and cut off when long: then the closing quote is missing.
        found = [_unquote(c + '"') if isinstance(c, str) and c[:1] == '"' else c for c in found]
    else:
        call = record.get("payload") or {}
        if call.get("type") == "custom_tool_call" and call.get("name") == "exec":
            return [_unquote(m[1]) for m in CODE.finditer(call.get("input") or "") if m[1]]
        if call.get("type") != "function_call" or call.get("name") not in {
            "exec_command",
            "shell",
            "shell_command",
        }:
            return []
        args = json.loads(call.get("arguments") or "{}")
        given = args.get("cmd") or args.get("command")
        found = [given[-1] if isinstance(given, list) and given else given]  # ["bash", "-lc", "…"]
    return [c for c in found if isinstance(c, str)]


def _record_file(provider: str, source: str) -> Path:
    path = Path(source)
    if provider != "agy":
        return path
    return path.parent.parent / "brain" / path.stem / ".system_generated" / "logs" / "transcript.jsonl"


def _around(f, first: float, last: float):
    """(position, record) of the records dated from `first` to `last`, give or take SLACK_S. A transcript is roughly
    in order of time, so the place is found by halving, without reading the rest."""
    lo, hi = 0, f.seek(0, os.SEEK_END)
    while hi - lo > HEAD:
        middle = (lo + hi) // 2
        f.seek(middle)
        f.readline()
        at = None
        while at is None and f.tell() < hi and (line := f.readline()):
            at = _dated(line)
        if at is None or at >= first - SLACK_S:
            hi = middle
        else:
            lo = middle
    f.seek(lo)
    if lo:
        f.readline()
    while True:
        position = f.tell()
        line = f.readline()
        if not line:
            return
        at = _dated(line)
        if at is not None and at > last + SLACK_S:
            return
        if at is not None and at >= first - SLACK_S:
            yield position, line


class Callers:
    """Finds who started a session. A command accounts for as many sessions as it starts, so sessions have to be
    asked for in order of time. `used` are the commands that sessions already on record were found to come from."""

    def __init__(self, used=()):
        self._used: Counter = Counter(used)

    def find(self, session: Started, at_work: list[tuple[str, str]], family) -> tuple[str, str, str] | None:
        """(provider, transcript, command) of the agent that started it, out of `at_work`: the (provider, transcript)
        pairs that used tokens then. The command is only a mark for `used`. None when no record has such a command,
        or when the sessions that gave one ran on models of more than one `family(provider, transcript)`: which of
        them it was would decide the line."""
        found: list[tuple[float, str, str, str]] = []
        for provider, source in at_work:
            if provider in BEFORE_S and session.session not in source:
                try:
                    found += self._in(provider, source, session)
                except (
                    OSError,
                    ValueError,
                    TypeError,
                    AttributeError,
                    KeyError,
                ):  # gone, or of another shape
                    continue
        if len({(provider, family(provider, source)) for _, provider, source, _ in found}) != 1:
            return None
        _, provider, source, command = min(found)
        self._used[command] += 1
        return provider, source, command

    def _in(self, provider: str, source: str, session: Started) -> list[tuple[float, str, str, str]]:
        path, first, last = (
            _record_file(provider, source),
            session.at - BEFORE_S[provider],
            session.at + AFTER_S,
        )
        if os.stat(path).st_mtime < first:
            return []
        out, name = [], session.provider.encode()
        with open(path, "rb") as f:
            for position, line in _around(f, first, last):
                if name not in line:
                    continue
                try:
                    record = json.loads(line)
                    texts = _commands(provider, record)
                except (ValueError, TypeError, AttributeError, KeyError):
                    continue
                at = _epoch(record.get("timestamp") or record.get("created_at"))
                if at is None or not first <= at <= last:
                    continue
                command = f"{session.provider}@{position}:{source}"
                if sum(launches(t, session.provider) for t in texts) > self._used[command]:
                    out.append((abs(session.at - at), provider, source, command))
        return out
