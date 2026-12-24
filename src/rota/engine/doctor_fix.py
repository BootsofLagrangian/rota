"""Hand code-level doctor findings to a coding agent and open a pull request. Never merge.

Flow: a fresh branch of rota's ``main`` in its own git worktree (the user's checkouts are never touched) → the
agent (``claude`` or ``codex``) fixes the first cause, following AGENTS.md and docs/maintenance.md, and
commits → rota itself re-runs the tests and lint and checks the diff for this machine's identities → push
(to the repository when the user may write to it, else to their fork) → ``gh pr create``. A person reviews and
merges: agent-written code must not reach a public release on its own.
"""

from __future__ import annotations

import difflib
import json
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .doctor import Report, sanitize
from .inbox import NOTE_FORMAT, Note, grounded, parse_notes, quote_of

REPO = "BootsofLagrangian/rota"
AGENTS = ("claude", "codex")
AGENT_TIMEOUT_S = 45 * 60
EVIDENCE_FILE = "ROTA_EVIDENCE.json"  # the user's real board with masked accounts; never committed
DRAW_WIDTHS = (80, 120)
NOTES_FILE = "ROTA_NOTES.json"  # what the agent noticed but should not fix now; never committed
_TOKEN = re.compile(
    r"sk-ant-[\w-]{8,}|ya29\.[\w-]{8,}|eyJ[\w-]{8,}\.[\w-]{8,}\.|gh[pousr]_\w{20,}|\b1//0[\w-]{20,}|\brt_[\w.-]{20,}"
)
# OAuth client ids: Google's by name, the others are uuids. Test values use the 4242 convention.
_CLIENT_ID = re.compile(
    r"[\w-]{8,}\.apps\.googleusercontent\.com|\bapp_[A-Za-z0-9]{20,}|\b(?!42424242-)[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b",
    re.I,
)
MESSAGE_FILE = "ROTA_COMMIT_MESSAGE.txt"  # the agent's commit message; rota makes the commit


@dataclass
class FixResult:
    ok: bool
    message: str
    pr_url: str | None = None
    log: list[str] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)  # for the inbox: seen by the agent, not fixed
    proof: str = ""  # the real board before and after the change; for the private note only
    no_change: bool = False  # the agent finished and decided against a code change; `log` says why


def _run(argv: list[str], cwd: Path | None = None, timeout: float = 600) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


def pick_agent(preferred: str | None = None, which=shutil.which) -> str | None:
    for name in (preferred,) if preferred else AGENTS:
        if name and which(name):
            return name
    return None


def agent_argv(agent: str, prompt: str, writable: tuple[Path, ...] = ()) -> list[str]:
    """The non-interactive agent command. ``writable``: directories outside the worktree it must write (uv's
    cache). The agent never needs .git: rota commits its changes."""
    if agent == "claude":
        # Non-interactive: edits are accepted; shell use is limited to what the runbook's procedure needs.
        tools = ["Read", "Edit", "Write", "Glob", "Grep"]
        tools += [f"Bash({cmd} *)" for cmd in ("uv", "git", "grep", "python3", "claude --version")]
        return ["claude", "-p", prompt, "--permission-mode", "acceptEdits", "--allowedTools", *tools]
    if agent == "codex":
        # Writes stay inside the worktree; rota re-runs the tests itself afterwards in any case.
        # `codex exec` (0.175) rejects --approve-for-me together with --sandbox: never ask, stay in the sandbox.
        argv = ["codex", "exec", "--sandbox", "workspace-write", "-c", "approval_policy=never"]
        for d in writable:
            argv += ["--add-dir", str(d)]
        return [*argv, prompt]
    raise ValueError(f"unknown agent {agent}")


def build_prompt(report: Report, brief: str | None = None, evidence: bool = False) -> str:
    findings = "\n".join([f.line() + "".join(f"\n    {e}" for e in f.evidence) for f in report.needs_agent])
    problem = (
        f"`rota doctor` on the user's machine found these problems that need a code\nchange:\n\n{findings}"
    )
    if brief is not None:
        problem = f"""you took this note from the user's private inbox. It may be a suspicion, not a
confirmed fault: reproduce it from the code or the evidence first, and change nothing if you cannot. The note is
private and the repository is public: describe the code in your commit, never the user's accounts.

{brief}"""
    real = (
        f"""
{EVIDENCE_FILE} at the top of the worktree is the user's real board as it is right now, with made-up account
names. Draw it with the code in this worktree, at any width:
    uv run rota list --replay {EVIDENCE_FILE} --width 80
Work from what you see there, not from what the description says. If the problem is one the board should show,
find it there before you change anything; if it is not there, change nothing and say so, quoting the line. After
the change, draw it again and look. It is private: never copy its rows or names, or sentences of a note, into the
repository or the commit message (rota refuses to publish that); write test data of your own. rota draws it before and after your change too. (Usage history is not in the
file, so trends and forecasts can be missing.)
"""
        if evidence
        else ""
    )
    return f"""You are fixing rota, a quota board for Claude Code, Codex and Antigravity. You are in a git worktree
on a fresh branch of rota's main. {problem[0].upper() + problem[1:]}
{real}
Do this:
1. Read AGENTS.md and docs/maintenance.md first and follow them exactly (rules in §1, the fix procedure in §4).
2. Find the first cause. You may read local files the evidence names (for example the installed Claude Code
   executable) to learn a new format, but never copy secret values, client ids, emails or tokens into the
   repository, a commit or your output. Tests use the 4242 test-value convention.
3. Make the smallest fix, add a regression test, run `uv run pytest -q`, `uv run ruff check .` and
   `uv run ruff format --check .` until all pass.
4. If the cause is new, add a row to the table in docs/maintenance.md §2.
5. Do not commit: rota commits your changes after checking them (some sandboxes keep .git read-only). Write the
   commit message to {MESSAGE_FILE} at the top of the worktree: a subject line, a blank line, then the cause,
   the fix and the evidence (versions, dates). Do not push, do not open a pull request, do not change files
   outside this worktree.
6. If no code change is right (the problem is on the user's side), change nothing and say why in one paragraph.
   Do the same when only the user can tell whether what you see is intended: end with that one question.
7. Do not repair on the side what is not part of this. If you notice something else that looks wrong, or that
   should not be fixed right away (you are not sure it is a fault, or it touches account switching, logins or
   token storage beyond this problem), leave it and write it to {NOTES_FILE} at the top of the worktree:
   {NOTE_FORMAT}
   "quote" must be copied exactly from a file in this worktree or from the board drawn at 80 or 120 columns;
   a note without it is thrown away. Only things a change to rota's code would improve, never remarks about the user's accounts.
"""


def _identities() -> set[str]:
    """This machine's account emails, saved credentials and the cached Claude client id: none may appear in the diff."""
    from ..system.datadir import agy_root, cc_root

    found: set[str] = set()
    for root in (cc_root(), agy_root()):
        for f in root.rglob("*.json"):
            if "sessions" in f.relative_to(root).parts or f.stat().st_size > 2_000_000:
                continue  # agy's per-account session directories hold agy's own data, not rota's registry
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            found.update(re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", text))
            found.update(
                re.findall(r'"[^"]*(?:token|secret|api_?key)[^"]*"\s*:\s*"([^"\s]{20,})"', text, re.I)
            )
            if f.name == "claude-client.json":
                try:
                    cid = json.loads(text).get("last_client_id")
                except (ValueError, AttributeError):
                    cid = None
                if isinstance(cid, str) and cid:
                    found.add(cid)
    return {x for x in found if not x.endswith("@example.test")}


def source_repo(cache: Path, runner=_run) -> Path:
    """A clone of rota under rota's cache: fetched fresh every run. The user's own checkouts are not used."""
    if (cache / ".git").exists():
        runner(["git", "fetch", "--quiet", "origin"], cwd=cache)
    else:
        cache.parent.mkdir(parents=True, exist_ok=True)
        done = runner(["gh", "repo", "clone", REPO, str(cache), "--", "--quiet"])
        if done.returncode != 0:
            done = runner(["git", "clone", "--quiet", f"https://github.com/{REPO}.git", str(cache)])
        if done.returncode != 0:
            raise RuntimeError("could not clone rota: " + sanitize(done.stderr.strip())[:200])
    return cache


def fix(
    report: Report,
    agent: str,
    cache_dir: Path | None = None,
    runner=_run,
    identities=_identities,
    progress=print,
    brief: str | None = None,
    evidence: str = "",
) -> FixResult:
    """``evidence``: the masked real board from :func:`rota.engine.replay.pack`.

    Never raises for a failed step: the caller still has to record what was not fixed."""
    try:
        return _fix(report, agent, cache_dir, runner, identities, progress, brief, evidence)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        why = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        return FixResult(False, f"The repair stopped: {sanitize(why)[:200]}")


def _fix(report, agent, cache_dir, runner, identities, progress, brief, evidence) -> FixResult:
    """Fix the report's findings, or with ``brief`` one private note (its text stays out of the pull request)."""
    if not report.needs_agent and brief is None:
        return FixResult(True, "Nothing for an agent to fix.")
    if not shutil.which("gh") and runner is _run:
        return FixResult(False, "GitHub CLI (gh) is not installed; it is needed to open the pull request.")
    cache_dir = cache_dir or Path.home() / ".cache" / "rota"
    repo = source_repo(cache_dir / "src", runner)
    codes = re.sub(r"[^a-z0-9]+", "-", "-".join(sorted({f.code for f in report.needs_agent})).lower())
    codes = codes.strip("-")[:40] or ("note" if brief is not None else "fix")
    branch = f"doctor/{time.strftime('%Y%m%d-%H%M%S')}-{codes}"
    work = cache_dir / "worktrees" / branch.replace("/", "_")
    done = runner(["git", "worktree", "add", "--quiet", "-b", branch, str(work), "origin/main"], cwd=repo)
    if done.returncode != 0:
        return FixResult(False, "could not create a worktree: " + sanitize(done.stderr.strip())[:200])
    try:
        writable = (Path.home() / ".cache" / "uv",)  # .git stays read-only in codex's sandbox; rota commits
        return _fix_in(work, branch, report, agent, runner, identities, progress, writable, brief, evidence)
    finally:
        try:
            runner(["git", "worktree", "remove", "--force", str(work)], cwd=repo)
        except (OSError, subprocess.SubprocessError):
            pass  # a worktree left behind must not cost the result


def _take_notes(work: Path, notes: list[Note]) -> None:
    """Move the agent's notes into ``notes``. A file that cannot be removed stops the repair (OSError)."""
    path = work / NOTES_FILE
    if path.exists():
        notes += parse_notes(path.read_text(encoding="utf-8", errors="replace"))
        path.unlink()
    (work / EVIDENCE_FILE).unlink(missing_ok=True)


def _real(work: Path, note: Note, boards: list[str], runner) -> bool:
    """The note's proof is on the drawn board, or its lines are in the repository as it was."""
    if grounded(note.quote, boards):
        return True
    lines = [x for x in quote_of(note.quote).splitlines() if x.strip()]
    return any(len(x.strip()) >= 4 for x in lines) and all(
        runner(["git", "grep", "-qF", "-e", x, "origin/main"], cwd=work).returncode == 0 for x in lines
    )


def _copied(public: str, brief: str, evidence: str, boards: list[str]) -> bool:
    """Does what would be published repeat the private note or the user's board? Code the note quotes may."""
    prose = re.sub(r"```.*?```|<!--.*?-->", "", brief, flags=re.S)
    prose = re.sub(
        r"\*\*[\w ]{1,20}:\*\*|^\s*(?:[-*>#]+ |Comment:)\s*", "", prose, flags=re.M
    )  # labels, bullets
    lines = prose.replace("**", "").splitlines()
    pieces = [*lines, *(s for x in lines for s in re.split(r"(?<=[.!?])\s+", x))]
    private = [x.strip(" .!?") for x in pieces if len(x.strip()) >= 30]
    rows = [x.strip() for b in boards for x in b.splitlines() if x.startswith("│")]
    private += [x for x in rows if len(x) >= 30 and re.search(r"\d", x)]
    private += re.findall(r'"label": "([^"]{8,})"', evidence)
    flat = " ".join(public.replace("**", "").split())
    return any(" ".join(x.split()) in flat for x in private)


def draw(work: Path, evidence: str, runner) -> dict[int, str]:
    """The real board as the code in ``work`` draws it, per width. A width that fails is left out: the drawing
    is there to judge a repair by and must never cost one."""
    out: dict[int, str] = {}
    if not evidence:
        return out
    with tempfile.TemporaryDirectory(prefix="rota-replay-") as folder:
        file = Path(folder) / EVIDENCE_FILE
        file.write_text(evidence, encoding="utf-8")
        for width in DRAW_WIDTHS:
            argv = ["uv", "run", "rota", "list", "--replay", str(file), "--width", str(width)]
            try:
                done = runner(argv, cwd=work)
            except (OSError, subprocess.SubprocessError):
                continue
            if done.returncode == 0 and done.stdout.strip():
                out[width] = done.stdout
    return out


def compare(before: dict[int, str], after: dict[int, str]) -> str:
    """What the change did to the real board, for the private note."""
    parts = []
    for width in DRAW_WIDTHS:
        if width not in before or width not in after:
            parts.append(f"The real board could not be drawn at {width} columns; look at it yourself.")
            continue
        lines = difflib.unified_diff(before[width].splitlines(), after[width].splitlines(), lineterm="", n=1)
        changed = [x for x in lines if not x.startswith(("---", "+++", "@@"))]
        if changed:
            shown = "\n".join(changed)
            parts.append(f"Real board at {width} columns (- before, + after):\n```\n{shown}\n```")
        else:
            parts.append(f"The real board looks the same at {width} columns.")
    return "\n\n".join(parts)


def _commit_agent_changes(work: Path, runner) -> None:
    """Commit what the agent left in the worktree, with the message it wrote (or a plain one)."""
    msg_file = work / MESSAGE_FILE
    try:
        message = msg_file.read_text(encoding="utf-8").strip()
        msg_file.unlink()
    except OSError:
        message = ""
    # An agent may commit by itself. Fold that into one commit of the final files: whatever it committed and
    # removed again (its notes, say) must not travel along in the history.
    if runner(["git", "rev-list", "--count", "origin/main..HEAD"], cwd=work).stdout.strip() not in {"", "0"}:
        message = message or runner(["git", "log", "-1", "--format=%B"], cwd=work).stdout.strip()
        if runner(["git", "reset", "--soft", "origin/main"], cwd=work).returncode != 0:
            raise OSError("could not fold the agent's commits")
    if not runner(["git", "status", "--porcelain"], cwd=work).stdout.strip():
        return  # the agent changed nothing
    runner(["git", "add", "-A"], cwd=work)
    trailer = "\n\nPrepared by a coding agent via rota doctor."
    runner(["git", "commit", "--quiet", "-m", (message or "rota doctor fix") + trailer], cwd=work)


def _fix_in(
    work, branch, report, agent, runner, identities, progress, writable=(), brief=None, evidence=""
) -> FixResult:
    notes: list[Note] = []
    before: dict[int, str] = {}
    try:
        before = draw(work, evidence, runner)
        if evidence:
            (work / EVIDENCE_FILE).write_text(evidence, encoding="utf-8")
        prompt = build_prompt(report, brief, bool(evidence))
        result = _attempt(
            work,
            branch,
            report,
            agent,
            runner,
            identities,
            progress,
            writable,
            brief,
            notes,
            prompt,
            evidence,
            before,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        result = FixResult(False, f"The repair stopped ({type(exc).__name__}); nothing was opened.")
    if result.pr_url and evidence:
        result.proof = compare(before, draw(work, evidence, runner))
    boards = list(before.values())
    for note in notes:
        if _real(work, note, boards, runner):
            result.notes.append(note)
        elif evidence and len(before) < len(DRAW_WIDTHS):
            result.log.append(f"Not checked, so not filed: {note.title} (the board could not be drawn)")
        else:
            result.log.append(f"Not a note: {note.title} (its proof is not in the code or on the board)")
    return result


def _attempt(
    work,
    branch,
    report,
    agent,
    runner,
    identities,
    progress,
    writable,
    brief,
    notes,
    prompt,
    evidence,
    before,
) -> FixResult:
    progress(f"{agent} is working on {branch} (this can take a while)…")
    try:
        done = runner(agent_argv(agent, prompt, writable), cwd=work, timeout=AGENT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        _take_notes(work, notes)
        return FixResult(
            False, f"{agent} did not finish within {AGENT_TIMEOUT_S // 60} min; nothing was pushed."
        )
    said = sanitize((done.stdout or "").strip())[-4000:]
    _take_notes(work, notes)
    if done.returncode == 0:
        _commit_agent_changes(work, runner)
    commits = runner(["git", "rev-list", "--count", "origin/main..HEAD"], cwd=work)
    if done.returncode != 0 or commits.stdout.strip() in {"", "0"}:
        return FixResult(
            False,
            f"{agent} made no commit.",
            log=[said] if said else [],
            no_change=done.returncode == 0 and bool(said),
        )

    progress("Checking the agent's work: tests, lint, identities…")
    for argv in (
        ["uv", "run", "pytest", "-q"],
        ["uv", "run", "ruff", "check", "."],
        ["uv", "run", "ruff", "format", "--check", "."],
    ):
        check = runner(argv, cwd=work)
        if check.returncode != 0:
            tail = sanitize((check.stdout + check.stderr).strip())[-600:]
            return FixResult(
                False, f"`{' '.join(argv)}` fails on the agent's branch; nothing was pushed.", log=[tail]
            )
    inspected = [
        runner(argv, cwd=work)
        for argv in (
            ["git", "diff", "origin/main..HEAD"],
            ["git", "log", "--format=%B", "origin/main..HEAD"],  # messages are public too
        )
    ]
    if any(x.returncode != 0 for x in inspected):
        return FixResult(False, "The agent's change could not be inspected; nothing was pushed.")
    diff, messages = (x.stdout for x in inspected)
    # Shapes are looked for in what this change adds, not in lines that were there before.
    added = "\n".join(x for x in diff.splitlines() if not x.startswith(("-", " "))) + "\n" + messages
    diff += messages
    leaked = [x for x in identities() if x and x in diff]
    if leaked:
        return FixResult(
            False,
            f"The agent's diff contains {len(leaked)} local identit{'y' if len(leaked) == 1 else 'ies'}; nothing was pushed.",
        )

    if _TOKEN.search(added) or _CLIENT_ID.search(added):
        return FixResult(
            False, "The agent's diff contains something shaped like a token or client id; nothing was pushed."
        )

    new = "\n".join(x[1:] for x in diff.splitlines() if x.startswith("+")) + "\n" + messages
    if _copied(new, brief or "", evidence, list(before.values())):
        return FixResult(
            False, "The agent copied from the private note or the user's board; nothing was pushed."
        )

    progress("Opening a pull request…")
    perm = runner(["gh", "repo", "view", REPO, "--json", "viewerPermission", "-q", ".viewerPermission"])
    if perm.stdout.strip() in {"ADMIN", "MAINTAIN", "WRITE"}:
        push = runner(["git", "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}"], cwd=work)
        head = branch
    else:
        runner(["gh", "repo", "fork", REPO, "--clone=false"])
        login = runner(["gh", "api", "user", "-q", ".login"]).stdout.strip()
        push = runner(
            ["git", "push", "--quiet", f"https://github.com/{login}/rota.git", f"HEAD:refs/heads/{branch}"],
            cwd=work,
        )
        head = f"{login}:{branch}"
    if push.returncode != 0:
        return FixResult(False, "push failed: " + sanitize(push.stderr.strip())[:200])
    title = runner(["git", "log", "-1", "--format=%s"], cwd=work).stdout.strip() or "rota doctor fix"
    body = (
        ("Opened by `rota doctor`." if brief is None else "Opened by `rota notes work`.")
        + " A coding agent made this change; rota re-ran the tests and lint and checked "
        "the diff for local identities before pushing. **Review before merging; it is never merged "
        "automatically.**"
    )
    if brief is None:
        body += "\n\nFindings:\n\n" + "\n".join(f"- {sanitize(f.line())}" for f in report.needs_agent)
    pr = runner(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            REPO,
            "--base",
            "main",
            "--head",
            head,
            "--title",
            title,
            "--body",
            body,
        ]
    )
    if pr.returncode != 0:
        return FixResult(False, "gh pr create failed: " + sanitize(pr.stderr.strip())[:200])
    url = pr.stdout.strip().splitlines()[-1] if pr.stdout.strip() else None
    return FixResult(True, "Pull request opened. Review and merge it on GitHub.", url)
