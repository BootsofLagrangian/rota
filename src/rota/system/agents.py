"""Which coding agents run on this machine, and which one started which.

Everything comes from /proc (Linux/WSL) and file names: parent links, the working directory and the session files
a process holds open. No transcript and no command line is read, so a scan takes a few milliseconds. Anywhere
else `scan()` returns None.

How a process is tied to its session:

- Claude Code writes `~/.claude/sessions/<pid>.json` with the session id and a status (`busy`, `idle`, ...).
  `procStart` in that file is the start tick, which tells a live session from a file left by an older pid.
- Codex keeps the rollout file of every thread it runs open. The names do not say which thread started which.
- Antigravity holds `presence/<conversation>.lock`.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from . import procs

# Process name → provider. Where `agy` is a launcher script, the program itself runs as `agy-bin`.
NAMES = {"claude": "claude", "codex": "codex", "agy": "agy", "agy-bin": "agy"}
OWN = "rota"  # what rota starts itself (token renewal, `rota doctor`) works like any agent, but no agent called it
TOUCHED_S = 180  # a session file written this recently means that the agent is working


@dataclass(frozen=True)
class Agent:
    pid: int
    key: str  # stable for the life of the process, unique across reboots
    provider: str
    started: float  # epoch
    parent: int | None  # pid of the agent that started it
    place: str  # name of its working directory
    sessions: tuple[str, ...]  # session ids (Claude, Antigravity) or the rollout paths of its threads (Codex)
    busy: bool | None  # None: the CLI does not say


def available() -> bool:
    return Path("/proc/self/stat").exists()


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _link(path: str) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return ""


def _claude_session(pid: int, ticks: str) -> tuple[tuple[str, ...], bool | None]:
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    try:
        data = json.loads(_read(str(home / "sessions" / f"{pid}.json")))
        if str(data.get("procStart", ticks)) != ticks or not isinstance(data.get("sessionId"), str):
            return (), None
    except (ValueError, AttributeError):
        return (), None
    status = data.get("status")
    return (data["sessionId"],), None if status is None else status == "busy"


def _open_sessions(pid: int, provider: str, now: float) -> tuple[tuple[str, ...], bool | None]:
    try:
        targets = {_link(f"/proc/{pid}/fd/{fd}") for fd in os.listdir(f"/proc/{pid}/fd")}
    except OSError:
        return (), None
    if provider == "codex":
        files = sorted(t for t in targets if t.endswith(".jsonl") and "/sessions/" in t)
        ids = tuple(files)
    else:
        files = [t for t in targets if "/conversations/" in t]
        ids = tuple(sorted(Path(t).stem for t in targets if "/presence/" in t and t.endswith(".lock")))
    for f in files:
        try:
            if now - os.stat(f).st_mtime < TOUCHED_S:
                return ids, True
        except OSError:
            continue
    return ids, False


def scan(now: float | None = None) -> list[Agent] | None:
    """Every running agent, oldest first, or None where processes cannot be listed."""
    if not available():
        return None
    now = time.time() if now is None else now
    # Ages are taken on the clock that dates processes. The wall time of the boot is no fixed point: under WSL it
    # moves by minutes an hour, and a board that kept the one from its start took every new process for a future one.
    up, hz = time.clock_gettime(time.CLOCK_BOOTTIME), procs._ticks()
    boot_id = _read("/proc/sys/kernel/random/boot_id")[:8]
    table: dict[int, tuple[str, int, str]] = {}  # pid → (name, parent, start ticks)
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        stat = _read(f"/proc/{entry}/stat")
        fields = procs._stat_fields(stat)
        if len(fields) > 19 and fields[0] not in {"Z", "X"}:  # exited, only waiting to be reaped
            table[int(entry)] = (stat[stat.find("(") + 1 : stat.rfind(")")], int(fields[1]), fields[19])

    def caller(pid: int) -> int | None:
        up = table[pid][1]
        for _ in range(64):
            if up not in table or table[up][0] == OWN:
                return None
            if table[up][0] in NAMES:
                return up
            up = table[up][1]
        return None

    out, home = [], os.path.realpath(Path.home())  # as /proc gives it
    for pid, (name, _, ticks) in table.items():
        provider = NAMES.get(name)
        if provider is None:
            continue
        sessions, busy = (
            _claude_session(pid, ticks) if provider == "claude" else _open_sessions(pid, provider, now)
        )
        cwd = _link(f"/proc/{pid}/cwd")
        place = "~" if cwd == home else os.path.basename(cwd)  # the name of a home is that of its user
        started = now - (up - int(ticks) / hz)
        out.append(
            Agent(pid, f"{boot_id}:{pid}:{ticks}", provider, started, caller(pid), place, sessions, busy)
        )
    return sorted(out, key=lambda a: a.started)
