"""What has to happen right after an account switch so the new login is actually the one being used.

The provider backends swap stored credentials. Codex read the old file when it started and keeps that
login in memory; this includes the shared `codex app-server` daemon that every later `codex` command attaches to,
so the daemon is restarted here, but only the one Codex registered in `daemon.pid` and only when it predates the
switch: `codex app-server daemon restart` starts a daemon when none runs, which is wrong for people who disabled
`daemon_auto_start` (the next `codex` command simply reads the new file). Interactive sessions are never killed,
they are counted and reported.
Antigravity has no daemon and applies the new login from its next session: its pre-switch processes are only
counted. They also write their own login back to the default store each time they renew their token (about
hourly), which can undo the switch; the AGY backend's reconcile step follows such a change as a new switch. Claude Code needs nothing: running sessions re-read the credentials file for each request (see procs).
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field

from ..system import procs
from ..system.procs import Stale

TITLES = {"claude": "Claude Code", "codex": "Codex", "agy": "Antigravity"}


@dataclass
class Report:
    provider: str
    actions: list[str] = field(
        default_factory=list
    )  # what was done, e.g. "codex daemon restarted (pid 274675)"
    leftovers: int = 0  # processes started before the switch that still hold the old login
    error: str | None = None

    @property
    def message(self) -> str:
        parts = list(self.actions)
        if self.leftovers:
            name = TITLES.get(self.provider, self.provider)
            parts.append(
                f"{self.leftovers} {name} process{'es' if self.leftovers > 1 else ''} started before the switch "
                f"still hold{'' if self.leftovers > 1 else 's'} the previous login until restarted"
            )
        if self.error:
            parts.append(f"cleanup failed · {self.error}")
        return " · ".join(parts)


def holders(switches: dict[str, float]) -> dict[str, Stale]:
    """Processes started before each provider's last switch (`switches`: provider -> switch time)."""
    return procs.stale_all(switches)


def _run(argv: list[str], timeout: float = 40.0) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


def run(
    provider: str,
    switched_at: float,
    runner=_run,
    processes=None,
    registered_daemon=procs.daemon_pid,
    which=shutil.which,
) -> Report:
    """Post-switch cleanup for `provider`. `runner`/`processes`/`registered_daemon`/`which` are injectable for tests."""
    report = Report(provider)
    stale = procs.stale(provider, switched_at, processes, now=switched_at + 1)
    if stale is None:
        return report
    leftovers = list(stale.procs)
    if provider == "codex":
        pid = registered_daemon()  # None: no managed daemon runs (daemon_auto_start off, or it died)
        daemon = next(
            (p for p in stale.procs if p.pid == pid), None
        )  # a daemon started after the switch is fine
        if daemon is not None:
            codex = which("codex")
            if codex is None:
                report.error = "codex not on PATH; restart the app-server daemon yourself"
            else:
                try:
                    done = runner([codex, "app-server", "daemon", "restart"])
                    if done.returncode == 0:
                        report.actions.append(f"Codex app-server daemon restarted (was pid {daemon.pid})")
                        leftovers.remove(daemon)
                    else:
                        report.error = (done.stderr or done.stdout or "daemon restart failed").strip()[:120]
                except (OSError, subprocess.TimeoutExpired) as exc:
                    report.error = f"daemon restart: {type(exc).__name__}"
    report.leftovers = len(leftovers)
    return report
