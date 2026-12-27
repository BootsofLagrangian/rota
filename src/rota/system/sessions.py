"""Which sessions a command or another session started, from what the CLIs already keep on disk.

Watching processes (`agents`) misses a call made while no board was open, and one that runs in a terminal of its
own (tmux, nohup), where the parent process is not the agent. The session it leaves behind still says so:

- Codex lists its threads in `state_<n>.sqlite`: source `exec`, or the thread that spawned it.
- Claude Code writes an `entrypoint` into the first lines of a transcript: `sdk-cli` for `claude -p`.
- Antigravity lists its conversations in `conversation_summaries.db`, with the parent of a subagent. What
  `agy -p` starts carries no mark; only watching processes finds that.

A look costs a few milliseconds. These files belong to other programs, so anything unexpected in one means that
it is skipped. `caller` then finds who gave the command: it reads the few seconds around the start in the records
of the agents that were at work, and returns only whose record it was.
"""

from __future__ import annotations

import mmap
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

HEAD = 65536  # the entrypoint stands in the first records of a transcript
# How long before the session the command is on record. Antigravity dates it when the model begins to answer.
BEFORE_S, AFTER_S = {"claude": 20.0, "codex": 20.0, "agy": 120.0}, 3.0
LAUNCH = {
    "codex": re.compile(rb"\bcodex\b[^|;&\n]{0,200}?\bexec\b"),
    "claude": re.compile(rb"\bclaude\b[^|;&\n]{0,200}?(?:\s-p\b|--print\b)"),
}
TOOL = {  # what marks a record that runs a command
    "claude": re.compile(rb'"type":\s*"tool_use"'),
    "codex": re.compile(rb'"type":\s*"(?:function|custom_tool|local_shell)_call"'),
    "agy": re.compile(rb'"name":\s*"run_command"'),
}
STAMP = re.compile(rb'"(?:timestamp|created_at)":\s*"(\d{4}-[^"]{10,40})"')
ENTRY = re.compile(rb'"entrypoint":\s*"([^"]+)"')
CWD = re.compile(rb'"cwd":\s*"([^"]+)"')


@dataclass(frozen=True)
class Started:
    provider: str
    session: str  # as in Agent.sessions: session id (Claude, Antigravity) or rollout path (Codex)
    at: float
    place: str  # its working directory
    own: bool  # another session of the same CLI started it (a subagent)


def _epoch(stamp: str) -> float | None:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


def _query(path: Path, sql: str, args: tuple) -> list[tuple]:
    try:
        with closing(sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=1)) as db:
            return db.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []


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


def _claude(root: Path, since: float, known: dict[str, Started | None]) -> list[Started]:
    out = []
    try:
        folders = [e.path for e in os.scandir(root) if e.is_dir()]
    except OSError:
        return []
    for folder in folders:
        try:
            files = [
                e for e in os.scandir(folder) if e.name.endswith(".jsonl") and e.stat().st_mtime >= since
            ]
        except OSError:
            continue
        for e in files:
            if e.path not in known:
                try:
                    with open(e.path, "rb") as f:
                        head = f.read(HEAD)
                except OSError:
                    continue
                entry, stamp, cwd = ENTRY.search(head), STAMP.search(head), CWD.search(head)
                if entry is None or stamp is None:
                    if len(head) == HEAD:
                        known[e.path] = None
                    continue
                at = _epoch(stamp[1].decode("ascii", "replace"))
                place = cwd[1].decode("utf-8", "replace") if cwd else ""
                called = at is not None and entry[1].startswith(b"sdk")
                known[e.path] = Started("claude", e.name[:-6], at, place, False) if called else None
            if (found := known[e.path]) is not None and found.at >= since:
                out.append(found)
    return out


def _agy(root: Path, since: float) -> list[Started]:
    day = datetime.fromtimestamp(since - 86400).strftime("%Y-%m-%d")  # stored as text, with a time zone
    rows = _query(
        root.parent / "conversation_summaries.db",
        "SELECT conversation_id, last_modified_time FROM conversation_summaries "
        "WHERE last_modified_time >= ? AND parent_conversation_id != ''",
        (day,),
    )
    dated = [(c, _epoch(str(t))) for c, t in rows]
    return [Started("agy", c, at, "", True) for c, at in dated if at is not None and at >= since]


def started(roots: dict[str, Path], since: float, known: dict[str, Started | None]) -> list[Started]:
    """Sessions since then that no person opened. `roots` are the transcript folders; `known` is kept by the
    caller between looks, so that a transcript is opened once."""
    out: list[Started] = []
    if "codex" in roots:
        out += _codex(roots["codex"], since)
    if "claude" in roots:
        out += _claude(roots["claude"], since, known)
    if "agy" in roots:
        out += _agy(roots["agy"], since)
    return out


def _record(provider: str, source: str) -> Path:
    path = Path(source)
    if provider != "agy":
        return path
    return path.parent.parent / "brain" / path.stem / ".system_generated" / "logs" / "transcript.jsonl"


def _around(data, first: float, last: float):
    """(time, record) of the records dated from `first` to `last`. A transcript is in order of time, so the place
    is found by halving, without reading the rest."""
    lo, hi = 0, len(data)
    while hi - lo > HEAD:
        middle = (lo + hi) // 2
        stamp = STAMP.search(data, middle, hi)
        at = _epoch(stamp[1].decode("ascii", "replace")) if stamp else None
        if at is None or at >= first:
            hi = middle
        else:
            lo = middle
    pos = data.rfind(b"\n", 0, lo) + 1
    while pos < len(data):
        end = data.find(b"\n", pos)
        end = len(data) if end < 0 else end
        stamp = STAMP.search(data, pos, end)
        at = _epoch(stamp[1].decode("ascii", "replace")) if stamp else None
        if at is not None and at > last:
            return
        if at is not None and at >= first:
            yield at, data[pos:end]
        pos = end + 1


def caller(session: Started, at_work: list[tuple[str, str]]) -> tuple[str, str] | None:
    """(provider, source) of the agent that gave the command, out of `at_work`: the (provider, transcript) pairs
    that used tokens around that time. None when no record has it, or records of two CLIs do."""
    launch = LAUNCH.get(session.provider)
    if launch is None:
        return None
    found: list[tuple[float, str, str]] = []
    for provider, source in at_work:
        path = _record(provider, source)
        if provider not in TOOL or session.session in source:
            continue
        try:
            first = session.at - BEFORE_S[provider]
            if os.stat(path).st_mtime < first:
                continue
            with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
                for at, record in _around(data, first, session.at + AFTER_S):
                    if TOOL[provider].search(record) and launch.search(record):
                        found.append((abs(session.at - at), provider, source))
        except (OSError, ValueError):  # gone, or empty
            continue
    if len({provider for _, provider, _ in found}) != 1:
        return None
    return min(found)[1:]
