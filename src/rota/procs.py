"""Which local CLI processes still hold a previous login.

Codex reads `auth.json` when it starts and keeps the login in memory, so after a switch every Codex process that
predates the switch still works (and bills) as the old account; Codex (0.16x+) additionally runs one per-user
`codex app-server` daemon that every `codex` command attaches to, which makes the daemon the thing to restart.
Antigravity applies a new login from its next session. Claude Code is different: it re-reads
`~/.claude/.credentials.json` for each request, so running sessions follow a switch on their own (verified
2026-10-19: with only pre-switch sessions running, usage moved to the new account within minutes and the old
account stopped growing). This module lists processes from /proc (Linux/WSL); anywhere else it reports nothing.

One CLI session is several processes: the `node` wrapper, the native binary it executes and helpers such as
`codex-code-mode-host`. They are collapsed to the topmost matched ancestor so a session is counted once. The
managed daemon is `codex app-server` and its pid is in `app-server-daemon/daemon.pid`; `codex app-server daemon
<start|restart|stop|pid-update-loop>` are management commands (the last one is the package updater that Codex
keeps running), not the server, and are ignored.
"""

from __future__ import annotations

import functools
import json
import os
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Proc:
    pid: int
    started: float  # epoch
    role: str  # "app-server daemon" | "client"
    command: str  # short form for the UI
    ppid: int = 0


@dataclass(frozen=True)
class Stale:
    provider: str
    switched_at: float
    procs: tuple[Proc, ...]  # started before the switch, newest first

    @property
    def daemon(self) -> Proc | None:
        return next((p for p in self.procs if p.role == "app-server daemon"), None)

    @property
    def clients(self) -> int:
        return sum(1 for p in self.procs if p.role != "app-server daemon")


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


@functools.lru_cache(maxsize=1)
def _boot_time() -> float | None:
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except OSError:
        pass
    return None


@functools.lru_cache(maxsize=1)
def _ticks() -> float:
    try:
        return float(os.sysconf("SC_CLK_TCK"))
    except (ValueError, OSError, AttributeError):
        return 100.0


def start_time(pid: int, boot: float | None = None) -> float | None:
    """Process start as epoch seconds from /proc/<pid>/stat (field 22 is clock ticks since boot)."""
    boot = _boot_time() if boot is None else boot
    if boot is None:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return parse_start(stat, boot)


def _stat_fields(stat: str) -> list[str]:
    return stat[stat.rfind(")") + 2 :].split()  # the command name may contain spaces; skip past it


def parse_start(stat: str, boot: float, ticks: float | None = None) -> float | None:
    fields = _stat_fields(stat)
    try:
        return boot + float(fields[19]) / (
            ticks or _ticks()
        )  # field 22 overall → index 19 after pid, comm, state
    except (IndexError, ValueError):
        return None


def parse_ppid(stat: str) -> int | None:
    try:
        return int(_stat_fields(stat)[1])  # field 4 overall → index 1 after pid, comm, state
    except (IndexError, ValueError):
        return None


def parent_pid(pid: int) -> int | None:
    try:
        return parse_ppid(Path(f"/proc/{pid}/stat").read_text())
    except OSError:
        return None


def _cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


MATCHERS = {  # provider → (argv[0] basenames, path fragments) that identify its CLI
    "codex": ({"codex"}, ("/@openai/codex/", "app-server-daemon/releases")),
    "claude": ({"claude"}, ("/@anthropic-ai/claude-code/",)),
    "agy": ({"agy", "antigravity"}, ("/antigravity-cli/", "/@google/antigravity")),
}
WRAPPERS = {"bash", "sh", "zsh", "fish", "npm", "npx", "node", "env", "timeout"}


def classify(argv: list[str], provider: str = "codex") -> str | None:
    """Role of a `provider` CLI process from its argv, or None when it is not one (shells, npm, MCP helpers).
    `node <script>` counts when the script path belongs to the CLI package."""
    if not argv:
        return None
    names, fragments = MATCHERS.get(provider, (set(), ()))
    head = os.path.basename(argv[0])
    first = argv[1] if head == "node" and len(argv) > 1 else argv[0]
    base = os.path.basename(first)
    if base in WRAPPERS or base.startswith("python") or base.endswith("-mcp"):
        return None
    joined = " ".join(argv[:2])
    if base not in names and not any(f in joined for f in fragments):
        return None
    rest = argv[2:] if first is not argv[0] else argv[1:]  # arguments after the CLI entry point
    if provider == "codex" and rest[:1] == ["app-server"]:
        if rest[1:2] == ["daemon"]:
            return None  # `codex app-server daemon …`: start/restart/stop or the pid-update-loop updater, not the server
        return "app-server daemon"
    return "client"


def session_roots(found: dict[int, Proc], parent=parent_pid, limit: int = 64) -> list[Proc]:
    """One Proc per session: drop every matched process that has a matched ancestor (wrapper → binary → helper).
    `parent` maps a pid to its parent pid; the climb stops at pid 1 (orphans are re-parented there)."""
    roots = []
    for pid, proc in found.items():
        anc, hops, nested = parent(pid), 0, False
        while anc and anc > 1 and hops < limit:
            if anc in found:
                nested = True
                break
            anc = parent(anc)
            hops += 1
        if not nested:
            roots.append(proc)
    return roots


def _processes_many(providers) -> dict[str, list[Proc]]:
    targets = [p for p in dict.fromkeys(providers) if p in MATCHERS]
    if not targets:
        return {}
    boot = _boot_time()
    if boot is None or not Path("/proc").is_dir():
        return {p: [] for p in targets}
    found_by_provider: dict[str, dict[int, Proc]] = {p: {} for p in targets}
    try:
        scandir_it = os.scandir("/proc")
    except OSError:
        return {p: [] for p in targets}
    with (scandir_it if hasattr(scandir_it, "__enter__") else nullcontext(scandir_it)) as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            argv = _cmdline(pid)
            if not argv:
                continue
            matched = [(p, role) for p in targets if (role := classify(argv, p)) is not None]
            if not matched:
                continue
            try:
                stat = Path(f"/proc/{pid}/stat").read_text()
            except OSError:
                continue
            started = parse_start(stat, boot)
            if started is None:
                continue
            ppid = parse_ppid(stat) or 0
            shown = " ".join(os.path.basename(argv[0]) if i == 0 else a for i, a in enumerate(argv[:4]))[:60]
            for p, role in matched:
                found_by_provider[p][pid] = Proc(pid, started, role, shown, ppid)
    out: dict[str, list[Proc]] = {}
    for p, found in found_by_provider.items():
        if not found:
            out[p] = []
        else:
            parents = {pid: proc.ppid for pid, proc in found.items()}
            out[p] = session_roots(found, lambda pid, parents=parents: parents.get(pid) or parent_pid(pid))
    return out


def processes(provider: str = "codex") -> list[Proc]:
    return _processes_many((provider,)).get(provider, [])


codex_processes = processes  # backwards-compatible name


def daemon_pid() -> int | None:
    """The daemon every `codex` client attaches to, from the pid file Codex maintains."""
    try:
        data = json.loads((codex_home() / "app-server-daemon" / "daemon.pid").read_text())
        pid = int(data["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return pid if Path(f"/proc/{pid}").exists() else None


KEEPS_LOGIN = {"codex", "agy"}  # providers whose running processes do not pick up a switched login


def stale(provider: str, switched_at: float, procs: list[Proc] | None = None, now: float | None = None):
    """Processes of `provider` that were started before its last switch (None when nothing applies).

    Claude Code is never reported: its sessions re-read the credentials file per request. Only a switch within
    the last 7 days counts: older ones have long been restarted or do not matter."""
    if provider not in KEEPS_LOGIN or provider not in MATCHERS or not switched_at:
        return None
    now = time.time() if now is None else now
    if now - switched_at > 7 * 86400:
        return None
    procs = processes(provider) if procs is None else procs
    old = sorted((p for p in procs if p.started < switched_at), key=lambda p: -p.started)
    if not old:
        return None
    if provider == "codex":
        pid = daemon_pid()
        if pid is not None:  # the registered daemon first, whatever its argv looked like
            old.sort(key=lambda p: (p.pid != pid, -p.started))
    return Stale(provider, switched_at, tuple(old))


def stale_all(switches: dict[str, float], now: float | None = None) -> dict[str, Stale]:
    now = time.time() if now is None else now
    eligible = [
        p
        for p, at in switches.items()
        if p in KEEPS_LOGIN and p in MATCHERS and at and now - at <= 7 * 86400
    ]
    if not eligible:
        return {}
    scanned = _processes_many(eligible)
    out = {}
    for provider in eligible:
        s = stale(provider, switches[provider], procs=scanned.get(provider, []), now=now)
        if s is not None:
            out[provider] = s
    return out
