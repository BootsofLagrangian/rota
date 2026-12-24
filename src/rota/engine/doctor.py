"""`rota doctor`: find what is wrong with this installation and say who fixes it.

Each check looks at local state only (the stores, rota's log, running processes, the installed binaries) and
reports findings in the board's message style (docs/maintenance.md §6): who · what → what to do. A finding names
who fixes it: ``rota`` (handled automatically, reported for the record), ``user`` (a person has to act, e.g. sign
in again) or ``agent`` (rota's own code needs a change: :mod:`rota.engine.doctor_fix` can hand it to a coding
agent and open a pull request). Consequences of a cause already reported are folded into that cause, not listed
again.

Evidence lines go into pull requests, so every line passes through :func:`sanitize` first.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..domain.diagnostics import status_label
from ..domain.models import ProviderState

LEVELS = ("warning", "caution", "advisory")  # most urgent first
LOG_WINDOW_S = 24 * 3600

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_SECRET = re.compile(
    r"\b(?:sk-ant-[\w-]+|ya29\.[\w.-]+|eyJ[\w-]+\.[\w-]+\.[\w-]+|gh[pousr]_\w{20,}|[A-Za-z0-9_-]{40,})"
)


def sanitize(text: str) -> str:
    """Mask emails, uuids, tokens and the home directory so a line can leave the machine."""
    text = _SECRET.sub("<secret>", text)
    text = _EMAIL.sub("<email>", text)
    text = _UUID.sub("<uuid>", text)
    home = str(Path.home())
    return text.replace(home, "~") if home not in {"", "/"} else text


@dataclass(frozen=True)
class Finding:
    level: str  # "warning" | "caution" | "advisory" (LEVELS)
    code: str  # stable id, e.g. "claude-client-id"
    who: str  # "Claude Code", "Antigravity #2"
    what: str
    action: str
    fix: str  # "agent" | "user" | "rota"
    evidence: tuple[str, ...] = field(default_factory=tuple)

    def line(self) -> str:
        return f"{self.level.upper():9} {self.who} · {self.what} → {self.action}"


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)
    states: list[ProviderState] = field(default_factory=list)  # the lookup the findings came from

    @property
    def ok(self) -> bool:
        return not any(f.level in {"warning", "caution"} for f in self.findings)

    @property
    def needs_agent(self) -> list[Finding]:
        return [f for f in self.findings if f.fix == "agent"]

    def sorted(self) -> list[Finding]:
        return sorted(self.findings, key=lambda f: (LEVELS.index(f.level), f.code, f.who))

    def text(self) -> str:
        if not self.findings:
            return "No problems found."
        out = []
        for f in self.sorted():
            out.append(f.line())
            out.extend(f"          {e}" for e in f.evidence)
        return "\n".join(out)

    def as_json(self) -> dict:
        return {"schemaVersion": 1, "ok": self.ok, "findings": [asdict(f) for f in self.sorted()]}


# ── checks ────────────────────────────────────────────────────────────────────────────────────────────


def check_claude_client_id(which=shutil.which) -> list[Finding]:
    """rota renews saved Claude logins with the client id it reads from the installed `claude` executable."""
    from ..providers import client_ids

    if os.environ.get("ROTA_CLAUDE_CLIENT_ID", "").strip() or not which("claude"):
        return []
    candidates = client_ids._claude_candidates()
    if not candidates:
        return []
    current = candidates[0]
    version = current.name if re.fullmatch(r"\d+(\.\d+)+", current.name) else "the installed version"
    if client_ids.scan_claude_executable(current):
        return []
    evidence = (sanitize(f"executable: {current}"),)
    if client_ids.claude_client_id():
        return [
            Finding(
                "caution",
                "claude-client-id-layout",
                "Claude Code",
                f"rota cannot read the OAuth client id from Claude Code {version}; it uses the last one found",
                "teach rota's scanner the new layout (providers/client_ids.py)",
                "agent",
                evidence,
            )
        ]
    return [
        Finding(
            "warning",
            "claude-client-id",
            "Claude Code",
            f"rota cannot renew saved Claude logins: no client id in Claude Code {version}",
            "teach rota's scanner the new layout (providers/client_ids.py)",
            "agent",
            evidence,
        )
    ]


_LOG_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def _recent_log_lines(
    path: Path, now: float, window: float = LOG_WINDOW_S, tail: int = 4000
) -> list[tuple[float, str]]:
    """(time of the entry, line) for the last day of the log; traceback lines inherit their entry's time."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-tail:]
    except OSError:
        return []
    out, ts = [], 0.0
    for line in lines:
        m = _LOG_TS.match(line)
        if m:
            try:
                ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                ts = 0.0
        if now - ts <= window:
            out.append((ts, line))
    return out


def installed_at() -> float | None:
    """When the current build was installed (the ~/.local/lib/rota link or folder), or None."""
    try:
        return (Path.home() / ".local" / "lib" / "rota").lstat().st_mtime
    except OSError:
        return None


def check_log(log: Path, now: float, since_install: float | None = None) -> list[Finding]:
    """Failures in rota's Claude/Codex log over the last day, summarised by kind."""
    entries = _recent_log_lines(log, now)
    if not entries:
        return []
    lines = [line for _, line in entries]
    findings = []
    # A board broken by a reinstall under it: only errors after the current install still need a restart.
    zlib = [line for ts, line in entries if "zlib.error" in line and ts >= (since_install or 0)]
    if zlib:
        findings.append(
            Finding(
                "caution",
                "board-broken-by-reinstall",
                "rota board",
                f"a running board failed {len(zlib)} imports after rota was reinstalled under it",
                "restart the board; install with scripts/install-local.sh",
                "user",
                ("log: zlib.error while decompressing data (PyInstaller archive replaced)",),
            )
        )
    kinds = {
        "http-401": sum("failed for account" in x and "http-401" in x for x in lines),
        "http-429": sum("failed for account" in x and "http-429" in x for x in lines),
        "no client id": sum("reveals its OAuth client id" in x for x in lines),
        "refresh refused": sum("Claude login refresh refused" in x for x in lines),
    }
    first = next((x for x in lines if "WARNING" in x), None)
    evidence = tuple(f"log, last 24h: {k} × {n}" for k, n in kinds.items() if n)
    if first:
        evidence += (sanitize("first warning: " + first[:200]),)
    # Refusals logged by an older build do not count: a new install may be the fix.
    refused = [
        line for ts, line in entries if "Claude login refresh refused" in line and ts >= (since_install or 0)
    ]
    if refused:
        last = refused[-1]
        findings.append(
            Finding(
                "warning",
                "claude-refresh-refused",
                "Claude Code",
                f"the login server refused to renew saved Claude logins {len(refused)} times in the last day",
                "check the client id rota reads from Claude Code (providers/client_ids.py, runbook row 1)",
                "agent",
                evidence + (sanitize("last refusal: " + last[:200]),),
            )
        )
    if kinds["http-429"] and not kinds["no client id"] and not refused:
        findings.append(
            Finding(
                "advisory",
                "usage-rate-limited",
                "Claude Code",
                f"the usage endpoint rate-limited rota {kinds['http-429']} times in the last day",
                "rota backs off on its own; look at the first warning if it keeps happening",
                "rota",
                evidence,
            )
        )
    return findings


def _rota_processes(self_pid: int | None = None) -> list[tuple[int, str]]:
    """(pid, executable) of other running rota builds."""
    self_pid = os.getpid() if self_pid is None else self_pid
    out = []
    proc = Path("/proc")
    if not proc.is_dir():
        return out
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == self_pid:
            continue
        try:
            exe = os.readlink(entry / "exe")
        except OSError:
            continue
        if re.search(r"/lib/rota(-releases/[^/]+)?/rota( \(deleted\))?$", exe):
            out.append((int(entry.name), exe))
    return out


def check_boards(current: Path | None = None, processes=_rota_processes) -> list[Finding]:
    """Boards still running a build that is no longer installed."""
    lib = Path.home() / ".local" / "lib" / "rota"
    try:
        current = current or (lib / "rota").resolve()
    except OSError:
        return []
    old = []
    for pid, exe in processes():
        path = exe.removesuffix(" (deleted)")
        if exe.endswith(" (deleted)") or Path(path).resolve() != current:
            old.append(pid)
    if not old:
        return []
    pids = ", ".join(map(str, sorted(old)))
    return [
        Finding(
            "advisory",
            "board-old-build",
            "rota board",
            f"pid {pids} runs an older build than the one installed",
            "restart it to pick up the update",
            "user",
        )
    ]


def check_install(frozen: bool | None = None) -> list[Finding]:
    """A build copied straight into ~/.local/lib/rota breaks any board running when it is replaced."""
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    lib = Path.home() / ".local" / "lib" / "rota"
    if not frozen or not lib.is_dir() or lib.is_symlink():
        return []
    return [
        Finding(
            "advisory",
            "install-in-place",
            "rota install",
            "~/.local/lib/rota is a plain folder; replacing it breaks boards that are running",
            "reinstall once with scripts/install-local.sh",
            "user",
        )
    ]


_AGY_AUTH = re.compile(r"authenticated successfully as (\S+)")


def agy_session_login(pid: int) -> str | None:
    """The account an agy process signed in as, from the log file it holds open (agy logs it at start)."""
    fd_dir = Path("/proc") / str(pid) / "fd"
    try:
        targets = [os.readlink(fd_dir / fd) for fd in os.listdir(fd_dir)]
    except OSError:
        return None
    for target in targets:
        if "/antigravity-cli/log/cli-" in target and target.endswith(".log"):
            try:
                found = _AGY_AUTH.findall(Path(target).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if found:
                return found[-1]
    return None


def check_agy_writebacks(
    last_switch: float | None, processes, live_login=None, session_login=None
) -> list[Finding]:
    """agy sessions started before the last switch on another account write their login back about hourly."""
    if not last_switch:
        return []
    live = live_login() if live_login else None
    session_login = session_login or agy_session_login
    old = []
    for p in processes():
        if p.started >= last_switch:
            continue
        login = session_login(p.pid)
        if live and login and login.lower() == live.lower():
            continue  # same account as the live login: its write-back changes nothing
        old.append(p)
    if not old:
        return []
    when = time.strftime("%m-%d %H:%M", time.localtime(last_switch))
    return [
        Finding(
            "advisory",
            "agy-pre-switch-sessions",
            "Antigravity",
            f"{len(old)} agy session{'s' if len(old) > 1 else ''} started before the last switch ({when}) "
            "on another account can write their login back",
            "restart them when convenient (pid " + ", ".join(str(p.pid) for p in old) + ")",
            "user",
        )
    ]


def check_accounts(states: list[ProviderState], now: float, causes: set[str]) -> list[Finding]:
    """Accounts the board shows in trouble. Claude login trouble caused by a missing client id is folded in."""
    findings = []
    for state in states:
        if state.error:
            findings.append(
                Finding("caution", "provider-lookup", state.title, state.error, "run rota list again", "rota")
            )
            continue
        for a in state.accounts:
            if a.api_key or a.disabled or a.fresh(now):
                continue
            label = status_label(a, now)
            who = f"{state.title} #{a.slot}"
            if state.provider == "claude" and causes & {"claude-client-id"}:
                continue  # a consequence of the missing client id, reported once there
            if state.provider == "agy" and any(b.label == "Gemini" for b in a.benefits) and a.status == "ok":
                continue  # reported by check_agy_gemini
            if label in {"sign in again", "no login", "wrong login"}:
                findings.append(
                    Finding("warning", "account-login", who, label, "press n on the board to sign in", "user")
                )
            elif label == "login expired":
                findings.append(
                    Finding(
                        "caution",
                        "account-login",
                        who,
                        "login expired",
                        "rota retries; sign in again (n) if it stays",
                        "user",
                    )
                )
            elif label.startswith(("backing off", "rate limited")):
                findings.append(
                    Finding("advisory", "account-backoff", who, label, "nothing; rota retries", "rota")
                )
            elif label != "stale":
                findings.append(Finding("caution", "account-lookup", who, label, "rota retries", "rota"))
    return findings


def check_agy_gemini(states: list[ProviderState]) -> list[Finding]:
    """Antigravity accounts whose quota came back without the Gemini group (User-Agent gating, see runbook)."""
    out = []
    for state in states:
        if state.provider != "agy":
            continue
        missing = [
            a.slot
            for a in state.accounts
            if a.status == "ok" and any(b.label == "Gemini" for b in a.benefits)
        ]
        if missing:
            out.append(
                Finding(
                    "caution",
                    "agy-gemini-missing",
                    "Antigravity",
                    "no Gemini 5h/weekly quota for #" + ", #".join(missing),
                    "match agy's own User-Agent in providers/agy (runbook: Gemini rows missing)",
                    "agent",
                )
            )
    return out


def check_prices(fetched_at: float | None, now: float, stale_after: float) -> list[Finding]:
    """API-equivalent cost on Pulse uses the fetched price table; say when it is old or was never fetched."""
    if fetched_at is None:
        what = "API prices come from the built-in table"
    elif now - fetched_at > stale_after:
        what = f"the API price table is {int((now - fetched_at) // 86400)} days old"
    else:
        return []
    return [Finding("advisory", "prices-stale", "Pulse", what, "run rota prices update", "user")]


# ── run ───────────────────────────────────────────────────────────────────────────────────────────────


def _guard(name: str, fn, *args) -> list[Finding]:
    try:
        return fn(*args)
    except Exception as exc:  # a broken check is itself a finding, never a crash
        return [
            Finding(
                "advisory",
                f"check-failed:{name}",
                "rota doctor",
                f"the {name} check failed ({type(exc).__name__})",
                "report it with rota doctor --json",
                "agent",
            )
        ]


def run(monitor, now: float | None = None, demo: bool = False) -> Report:
    """Run every check. `monitor` supplies providers and history; one lookup is made for account status.

    With ``demo`` only the account checks run, on the synthetic board: nothing on this machine is read."""
    from ..providers.agy.manager import last_switch as agy_last_switch
    from ..system import procs
    from ..system.datadir import cc_root

    now = time.time() if now is None else now
    report = Report()
    add = report.findings.extend
    if demo:
        report.states = states = monitor.refresh()
        add(_guard("accounts", check_accounts, states, now, set()))
        return report
    add(_guard("claude client id", check_claude_client_id))
    add(_guard("log", check_log, cc_root() / "rota-cc.log", now, installed_at()))
    add(_guard("boards", check_boards))
    add(_guard("install", check_install))

    def agy_switch_time():
        recorded = monitor.history.last_switch("agy") or 0
        last = agy_last_switch()
        return max(recorded, last[1] if last else 0) or None

    def agy_live_login():
        from ..providers.agy.manager import Manager

        cred = Manager().current_login()
        return cred.identity().email if cred else None

    if "agy" in monitor.providers:
        add(
            _guard(
                "agy sessions",
                lambda: check_agy_writebacks(
                    agy_switch_time(), lambda: procs.processes("agy"), agy_live_login
                ),
            )
        )
    report.states = states = monitor.refresh()
    causes = {f.code for f in report.findings}
    add(_guard("accounts", check_accounts, states, now, causes))
    add(_guard("agy gemini", check_agy_gemini, states))
    if getattr(monitor, "prices", None) is not None:
        from ..records.prices import STALE_AFTER

        add(_guard("prices", check_prices, monitor.prices.fetched_at, now, STALE_AFTER))
    return report
