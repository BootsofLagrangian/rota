"""Which coding agent works for rota: the installed CLIs that are signed in, their models and reasoning levels.

Nothing about models is written down here, because it would be out of date within weeks. Each vendor is asked:
Codex keeps the list it was served (`models_cache.json`), Antigravity prints one (`agy models`), and Anthropic's
models API answers the saved Claude login. The first entry is always the CLI's own default.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..domain.models import Account, ProviderState
from ..system.procs import codex_home

EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")  # low → high
VENDORS = {"codex": "OpenAI", "claude": "Anthropic", "agy": "Google"}  # the order on screen
PREFERRED = ("claude", "codex", "agy")  # who works when nobody chooses
SHELL = ("uv", "git", "grep", "python3")  # commands a repairing agent may run
# Claude's aliases always mean the newest model; used when the models API does not answer.
_CLAUDE_ALIASES = ("fable", "opus", "sonnet", "haiku")
_CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class Model:
    id: str
    name: str
    efforts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Choice:
    """Who works, and with what. Empty model or effort: whatever the CLI itself is set to."""

    agent: str
    model: str = ""
    effort: str = ""
    message: str = ""  # what the user added for this run

    def __str__(self) -> str:
        return " ".join(x for x in (self.agent, self.model, self.effort) if x)


@dataclass(frozen=True)
class Vendor:
    agent: str
    title: str
    ready: bool
    note: str  # "", "not installed", "no login", or the fullest quota window


def as_choice(agent: Choice | str) -> Choice:
    return agent if isinstance(agent, Choice) else Choice(agent)


def _quota(account: Account) -> str:
    used = [(w.used, w.label) for w in account.windows if w.used is not None and w.pool != "3p"]
    if not used:
        return ""
    value, label = max(used)
    return f"{label} {value:.0f}%"


def _agy() -> list[str]:
    """The same agy everywhere: rota's own setting (ROTA_AGY) counts, not only PATH."""
    from ..providers.agy.binary import AgyNotFound, find_agy

    try:
        return find_agy()
    except AgyNotFound:
        return []


def installed(agent: str) -> bool:
    return bool(_agy() if agent == "agy" else shutil.which(agent))


def vendors(states: list[ProviderState], which: Callable = installed) -> list[Vendor]:
    """The three vendors, and whether their CLI is installed and signed in here (as the board sees it)."""
    by_id = {s.provider: s for s in states}
    out = []
    for agent, title in VENDORS.items():
        state = by_id.get(agent)
        active = next((a for a in state.accounts if a.active), None) if state else None
        if not which(agent):
            out.append(Vendor(agent, title, False, "not installed"))
        elif active is None or active.status in {
            "relogin_required",
            "dead_login",
            "no_credentials",
            "no_login",
        }:
            # An unregistered login still works, so only a board that knows better rules the CLI out.
            known = state is not None and state.accounts and not state.error
            out.append(Vendor(agent, title, not known, "no login" if known else ""))
        else:
            out.append(Vendor(agent, title, True, _quota(active)))
    return out


def default_agent(found: list[Vendor]) -> str | None:
    ready = {v.agent for v in found if v.ready}
    return next((a for a in PREFERRED if a in ready), None)


# ── models ────────────────────────────────────────────────────────────────────────────────────────────


def models(agent: str) -> list[Model]:
    """What the vendor offers this login right now; empty when it does not say."""
    try:
        return {"codex": _codex_models, "claude": _claude_models, "agy": _agy_models}[agent]()
    except Exception:  # a list that cannot be read must not stop a repair: the default still works
        return []


def _codex_models() -> list[Model]:
    return parse_codex((codex_home() / "models_cache.json").read_text(encoding="utf-8"))


def parse_codex(text: str) -> list[Model]:
    rows = [m for m in json.loads(text)["models"] if m.get("slug") and m.get("visibility", "list") == "list"]
    rows.sort(key=lambda m: m.get("priority") or 0)
    out = []
    for m in rows:
        levels = [x.get("effort") for x in m.get("supported_reasoning_levels") or ()]
        out.append(Model(m["slug"], m.get("display_name") or m["slug"], _known(levels)))
    return out


def _known(levels) -> tuple[str, ...]:
    return tuple(sorted({x for x in levels if x in EFFORTS}, key=EFFORTS.index))


def _claude_models() -> list[Model]:
    from ..providers.claude import oauth
    from ..providers.claude.switcher.core import ClaudeAccountSwitcher

    try:
        saved = ClaudeAccountSwitcher()._read_active_credentials().value or ""
        token = oauth.extract_access_token(saved)
        found = parse_claude(oauth.request_models(token)) if token else []
    except Exception:
        found = []
    return found or [Model(x, x.capitalize() + " (newest)", _CLAUDE_EFFORTS) for x in _CLAUDE_ALIASES]


def parse_claude(data: dict) -> list[Model]:
    out = []
    for m in data.get("data") or ():
        effort = (m.get("capabilities") or {}).get("effort") or {}
        levels = [k for k, v in effort.items() if isinstance(v, dict) and v.get("supported")]
        out.append(Model(m["id"], m.get("display_name") or m["id"], _known(levels)))
    return out


def _agy_models() -> list[Model]:
    done = subprocess.run(
        [*_agy(), "models"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    return parse_agy(done.stdout) if done.returncode == 0 else []


def parse_agy(text: str) -> list[Model]:
    """`id<TAB>name` lines, one per reasoning level: gemini-x-low, gemini-x-high → gemini-x with two levels."""
    found: dict[str, tuple[str, list[str]]] = {}
    for line in text.splitlines():
        ident, tab, name = line.strip().partition("\t")
        if not tab or not re.fullmatch(r"[\w.-]+", ident):
            continue
        base, _, level = ident.rpartition("-")
        if not base or level not in EFFORTS:
            base, level = ident, ""
        entry = found.setdefault(base, (re.sub(r"\s*\([^)]*\)$", "", name) if level else name, []))
        if level:
            entry[1].append(level)
    return [Model(base, name, _known(levels)) for base, (name, levels) in found.items()]


# ── commands ──────────────────────────────────────────────────────────────────────────────────────────


def _selection(choice: Choice) -> list[str]:
    """The model and effort flags of the choice's CLI."""
    model, effort = choice.model, choice.effort
    if choice.agent == "codex":
        return [
            *(["-m", model] if model else []),
            *(["-c", f'model_reasoning_effort="{effort}"'] if effort else []),
        ]
    return [*(["--model", model] if model else []), *(["--effort", effort] if effort else [])]


def repair_argv(choice: Choice, prompt: str, writable: tuple[Path, ...] = ()) -> list[str]:
    """The non-interactive command that may edit the worktree. ``writable``: directories outside the worktree it
    must write (uv's cache). The agent never needs .git: rota commits its changes."""
    flags = _selection(choice)
    extra = [x for d in writable for x in ("--add-dir", str(d))]
    if choice.agent == "claude":
        # Edits are accepted; shell use is limited to what the runbook's procedure needs.
        tools = ["Read", "Edit", "Write", "Glob", "Grep"]
        tools += [f"Bash({cmd} *)" for cmd in (*SHELL, "claude --version")]
        return ["claude", "-p", prompt, *flags, "--permission-mode", "acceptEdits", "--allowedTools", *tools]
    if choice.agent == "codex":
        # Writes stay inside the worktree; rota re-runs the tests itself afterwards in any case.
        # `codex exec` (0.175) rejects --approve-for-me together with --sandbox: never ask, stay in the sandbox.
        return [
            "codex",
            "exec",
            *flags,
            "--sandbox",
            "workspace-write",
            "-c",
            "approval_policy=never",
            *extra,
            prompt,
        ]
    if choice.agent == "agy":
        # agy 1.6 has no "ask nobody" mode short of approving everything. A session-only allow list keeps it
        # scoped; it gives up the whole run at the first other command, so the prompt names the allowed ones.
        allow = json.dumps({"permissions": {"allow": [f"command({cmd})" for cmd in SHELL]}})
        prompt += (
            f"\nYour shell runs only {', '.join(SHELL)}. Any other command ends your run at once with all work "
            "lost, so use your file tools for everything else. Commands can write only below /tmp: run the checks as\n"
            "    uv run --cache-dir /tmp/rota-uv --offline --no-sync pytest -q -p no:cacheprovider\n"
            "    uv run --cache-dir /tmp/rota-uv --offline --no-sync ruff check --no-cache .\n"
            "    uv run --cache-dir /tmp/rota-uv --offline --no-sync ruff format --check --no-cache .\n"
        )
        return [
            *(_agy() or ["agy"]),
            "-p",
            prompt,
            *flags,
            "--mode",
            "accept-edits",
            "--sandbox",
            "--settings",
            allow,
            *extra,
        ]
    raise ValueError(f"unknown agent {choice.agent}")


def question_argv(choice: Choice, text: str) -> list[str]:
    """One question, nothing to change: claude gets no tools at all, codex a read-only sandbox, agy no commands."""
    flags = _selection(choice)
    if choice.agent == "claude":
        return [
            "claude",
            "-p",
            text,
            *flags,
            "--strict-mcp-config",
            "--no-session-persistence",
            "--tools",
            "",
        ]
    if choice.agent == "codex":
        return [
            "codex",
            "exec",
            *flags,
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--ephemeral",
            text,
        ]
    if choice.agent == "agy":
        return [*(_agy() or ["agy"]), "-p", text, *flags, "--sandbox"]
    raise ValueError(f"unknown agent {choice.agent}")


def gave_up(output: str) -> bool:
    """agy reports a refused command on its output and still exits with 0."""
    return output.lstrip().startswith("agy: no output produced")
