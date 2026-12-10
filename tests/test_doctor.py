"""`rota doctor`: checks report causes in the board's words, and the fix flow never merges or leaks identities.

Every value here is an obvious placeholder (4242 convention, example.test)."""

import subprocess
import time
from pathlib import Path

from rota.domain.models import Account, Benefit, ProviderState
from rota.engine import doctor, doctor_fix
from rota.engine.doctor import Finding, Report
from rota.system.procs import Proc

FAKE_ID = "42424242-4242-4242-4242-424242424242"


def test_sanitize_masks_identities_tokens_and_home():
    home = str(Path.home())
    line = f"one@example.test {FAKE_ID} sk-ant-oat01-4242abcd ya29.a4242 {home}/x"
    out = doctor.sanitize(line)
    assert "@" not in out and FAKE_ID not in out and "sk-ant" not in out and "ya29" not in out
    assert "~/x" in out and home not in out


def test_client_id_new_layout_unknown_layout_and_fallback(tmp_path, monkeypatch):
    from rota.providers import client_ids

    exe = tmp_path / "2.1.4242"
    monkeypatch.delenv("ROTA_CLAUDE_CLIENT_ID", raising=False)
    monkeypatch.setattr(client_ids, "_claude_candidates", lambda: [exe])
    which = lambda name: "/bin/claude"  # noqa: E731

    exe.write_bytes(b"x/oauth/code/success%3Fapp%3Dclaude-code" + FAKE_ID.encode())
    assert doctor.check_claude_client_id(which) == []

    exe.write_bytes(b"a layout rota does not know")
    monkeypatch.setattr(client_ids, "claude_client_id", lambda: FAKE_ID)
    (f,) = doctor.check_claude_client_id(which)
    assert (f.level, f.code, f.fix) == ("caution", "claude-client-id-layout", "agent")
    assert "2.1.4242" in f.what and str(Path.home()) not in " ".join(f.evidence)

    monkeypatch.setattr(client_ids, "claude_client_id", lambda: None)
    (f,) = doctor.check_claude_client_id(which)
    assert (f.level, f.code) == ("warning", "claude-client-id")
    assert doctor.check_claude_client_id(lambda name: None) == []


def _claude(slot, **kw):
    return Account("claude", slot, f"u{slot}@example.test", f"u{slot}@example.test||False", **kw)


def test_accounts_fold_consequences_into_their_cause():
    now = time.time()
    states = [
        ProviderState(
            "claude",
            "Claude Code",
            [
                _claude("1", status="unavailable", error="http-401"),
                _claude("2", status="unavailable", error="http-429", retry_at=now + 600),
                _claude("3", status="relogin_required"),
            ],
        )
    ]
    found = doctor.check_accounts(states, now, set())
    assert [(f.who, f.what) for f in found] == [
        ("Claude Code #1", "login expired"),
        ("Claude Code #2", "backing off · retry 10m"),
        ("Claude Code #3", "sign in again"),
    ]
    assert [f.fix for f in found] == ["user", "rota", "user"]
    assert doctor.check_accounts(states, now, {"claude-client-id"}) == []


def test_agy_gemini_missing_is_a_code_fix():
    state = ProviderState(
        "agy",
        "Antigravity",
        [
            Account(
                "agy",
                "1",
                "a@example.test",
                "k",
                status="ok",
                benefits=(Benefit("Gemini", "no Gemini quota"),),
            )
        ],
    )
    (f,) = doctor.check_agy_gemini([state])
    assert f.fix == "agent" and "#1" in f.what


def test_agy_sessions_on_the_live_account_are_harmless():
    switched = 1000.0
    procs = [
        Proc(4242, 900.0, "client", "agy"),
        Proc(4243, 900.0, "client", "agy"),
        Proc(4244, 1100.0, "client", "agy"),
    ]
    logins = {4242: "live@example.test", 4243: "other@example.test"}
    (f,) = doctor.check_agy_writebacks(
        switched, lambda: procs, lambda: "LIVE@example.test", lambda pid: logins.get(pid)
    )
    assert "pid 4243)" in f.action and "4242" not in f.action and "4244" not in f.action
    assert doctor.check_agy_writebacks(None, lambda: procs) == []


def test_log_reports_reinstall_breakage_only_after_the_current_install(tmp_path):
    now = time.time()
    stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))  # noqa: E731
    log = tmp_path / "rota-cc.log"
    log.write_text(
        f"{stamp(now - 600)},000 - WARNING - Backup resync for account 1 failed\n"
        "Traceback (most recent call last):\n"
        "zlib.error: Error -3 while decompressing data: incorrect header check\n"
        f"{stamp(now - 300)},000 - WARNING - Usage fetch failed for account 1: http-429, retry-after 3600s\n"
    )
    codes = {f.code for f in doctor.check_log(log, now, since_install=now - 900)}
    assert codes == {"board-broken-by-reinstall", "usage-rate-limited"}
    codes = {f.code for f in doctor.check_log(log, now, since_install=now - 60)}
    assert codes == {"usage-rate-limited"}


def test_boards_on_an_older_build_are_reported(tmp_path):
    current = tmp_path / "rota-releases" / "new" / "rota"
    current.parent.mkdir(parents=True)
    current.write_text("")
    running = [(4242, str(current)), (4243, str(tmp_path / "rota-releases" / "old" / "rota") + " (deleted)")]
    (f,) = doctor.check_boards(current=current.resolve(), processes=lambda: running)
    assert "pid 4243 " in f.what


def test_report_shape_and_exit_status():
    assert Report().text() == "No problems found." and Report().ok
    r = Report(
        [
            Finding("advisory", "x", "rota", "a", "b", "user"),
            Finding("warning", "y", "rota", "c", "d", "agent"),
        ]
    )
    assert r.text().splitlines()[0].startswith("WARNING   rota · c → d")
    assert not r.ok and [f.code for f in r.needs_agent] == ["y"]


class FakeRunner:
    """Records every command; answers like git/gh/uv would for a successful agent run."""

    def __init__(self, diff="+fixed\n", permission="WRITE", test_rc=0):
        self.calls: list[list[str]] = []
        self.diff, self.permission, self.test_rc = diff, permission, test_rc

    def __call__(self, argv, cwd=None, timeout=600):
        self.calls.append(argv)
        out, rc = "", 0
        if argv[:3] == ["git", "rev-list", "--count"]:
            out = "1"
        elif argv[:2] == ["git", "diff"]:
            out = self.diff
        elif argv[:3] == ["uv", "run", "pytest"]:
            rc = self.test_rc
        elif argv[:3] == ["gh", "repo", "view"]:
            out = self.permission
        elif argv[:3] == ["gh", "api", "user"]:
            out = "someone4242"
        elif argv[:3] == ["gh", "pr", "create"]:
            out = "https://github.com/BootsofLagrangian/rota/pull/4242"
        elif argv[:2] == ["git", "log"]:
            out = "Fix the thing"
        elif argv[0] in {"claude", "codex"}:
            out = "Fixed the scanner."
        return subprocess.CompletedProcess(argv, rc, out, "")


def _report():
    return Report(
        [Finding("warning", "claude-client-id", "Claude Code", "no client id", "teach the scanner", "agent")]
    )


def test_fix_opens_a_pull_request_and_never_merges(tmp_path):
    run = FakeRunner()
    result = doctor_fix.fix(
        _report(), "claude", tmp_path, run, identities=lambda: {"real@example.org"}, progress=lambda m: None
    )
    assert result.ok and result.pr_url.endswith("/pull/4242")
    flat = [" ".join(c) for c in run.calls]
    assert any(c.startswith("git push --quiet origin HEAD:refs/heads/doctor/") for c in flat)
    assert not any("merge" in c.split()[:4] for c in flat)
    assert flat[-1].startswith("git worktree remove")  # the worktree is always cleaned up
    pr = next(c for c in run.calls if c[:3] == ["gh", "pr", "create"])
    assert "never merged" in pr[pr.index("--body") + 1]


def test_fix_from_a_contributor_pushes_to_their_fork(tmp_path):
    run = FakeRunner(permission="READ")
    doctor_fix.fix(_report(), "codex", tmp_path, run, identities=lambda: set(), progress=lambda m: None)
    flat = [" ".join(c) for c in run.calls]
    assert any(c.startswith("gh repo fork BootsofLagrangian/rota") for c in flat)
    assert any("https://github.com/someone4242/rota.git" in c for c in flat)
    pr = next(c for c in run.calls if c[:3] == ["gh", "pr", "create"])
    assert pr[pr.index("--head") + 1].startswith("someone4242:doctor/")


def test_fix_refuses_to_push_failing_tests_or_leaked_identities(tmp_path):
    for run, why in (
        (FakeRunner(test_rc=1), "fails on the agent's branch"),
        (FakeRunner(diff=f"+id = '{FAKE_ID}'\n"), "local identit"),
    ):
        result = doctor_fix.fix(
            _report(), "claude", tmp_path, run, identities=lambda: {FAKE_ID}, progress=lambda m: None
        )
        assert not result.ok and why in result.message
        assert not any(c[:2] == ["git", "push"] or c[:3] == ["gh", "pr", "create"] for c in run.calls)


def test_doctor_cli_reports_in_demo(capsys):
    from rota.cli import main

    assert main(["--demo", "doctor", "--no-fix"]) in {0, 1}
    out = capsys.readouterr().out
    assert out.strip()


def test_agent_commands_stay_non_interactive_and_scoped():
    claude = doctor_fix.agent_argv("claude", "fix it")
    assert claude[:3] == ["claude", "-p", "fix it"] and "acceptEdits" in claude
    assert "Bash(git *)" in claude and not any("bypass" in a or "dangerously" in a for a in claude)
    codex = doctor_fix.agent_argv("codex", "fix it", (Path("/cache/uv"),))
    assert codex[-1] == "fix it" and "workspace-write" in codex and not any("dangerously" in a for a in codex)
    assert "--approve-for-me" not in codex  # codex exec rejects it together with --sandbox
    assert codex[codex.index("--add-dir") + 1] == "/cache/uv"


def test_rota_commits_what_a_sandboxed_agent_left(tmp_path):
    """Codex's sandbox keeps .git read-only: the agent edits and writes its message, rota commits."""

    class Sandboxed(FakeRunner):
        def __call__(self, argv, cwd=None, timeout=600):
            if argv[0] == "codex":
                (cwd / doctor_fix.MESSAGE_FILE).write_text("Fix the scanner\n\nCause: new layout.\n")
            if argv[:2] == ["git", "status"]:
                return subprocess.CompletedProcess(argv, 0, " M src/rota/providers/client_ids.py\n", "")
            if argv[:3] == ["git", "worktree", "add"]:
                Path(argv[-2]).mkdir(parents=True, exist_ok=True)
            return super().__call__(argv, cwd, timeout)

    run = Sandboxed()
    result = doctor_fix.fix(
        _report(), "codex", tmp_path, run, identities=lambda: set(), progress=lambda m: None
    )
    assert result.ok
    commit = next(c for c in run.calls if c[:2] == ["git", "commit"])
    assert commit[-1].startswith("Fix the scanner\n\nCause: new layout.") and "rota doctor" in commit[-1]
    assert ["git", "add", "-A"] in run.calls


def test_fix_branch_names_are_valid_and_timeouts_and_messages_are_checked(tmp_path):
    report = Report([Finding("advisory", "check-failed:claude client id", "rota doctor", "x", "y", "agent")])
    run = FakeRunner()
    doctor_fix.fix(report, "claude", tmp_path, run, identities=lambda: set(), progress=lambda m: None)
    add = next(c for c in run.calls if c[:3] == ["git", "worktree", "add"])
    branch = add[add.index("-b") + 1]
    assert branch.startswith("doctor/") and ":" not in branch and " " not in branch

    class Slow(FakeRunner):
        def __call__(self, argv, cwd=None, timeout=600):
            if argv[0] == "claude":
                raise subprocess.TimeoutExpired(argv, timeout)
            return super().__call__(argv, cwd, timeout)

    slow = Slow()
    result = doctor_fix.fix(
        _report(), "claude", tmp_path, slow, identities=lambda: set(), progress=lambda m: None
    )
    assert not result.ok and "did not finish" in result.message
    assert slow.calls[-1][:3] == ["git", "worktree", "remove"]

    class Leaky(FakeRunner):
        def __call__(self, argv, cwd=None, timeout=600):
            if argv[:3] == ["git", "log", "--format=%B"]:
                return subprocess.CompletedProcess(argv, 0, "fixed for real@example.org\n", "")
            return super().__call__(argv, cwd, timeout)

    leaky = Leaky()
    result = doctor_fix.fix(
        _report(), "claude", tmp_path, leaky, identities=lambda: {"real@example.org"}, progress=lambda m: None
    )
    assert not result.ok and not any(c[:2] == ["git", "push"] for c in leaky.calls)


NOW = 1_790_000_000.0


def test_prices_check_names_an_old_or_missing_table():
    from rota.engine.doctor import check_prices

    week = 7 * 86400
    assert check_prices(NOW - 86400, NOW, week) == []
    old = check_prices(NOW - 52 * 86400, NOW, week)
    assert [f.line() for f in old] == [
        "ADVISORY  Pulse · the API price table is 52 days old → run rota prices update"
    ]
    assert old[0].fix == "user" and old[0].code == "prices-stale"
    assert "built-in table" in check_prices(None, NOW, week)[0].what


def test_log_reports_refused_claude_renewals_as_a_warning(tmp_path):
    now = time.time()
    stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))  # noqa: E731
    log = tmp_path / "rota-cc.log"
    log.write_text(
        f"{stamp(now - 900)},000 - WARNING - Claude login refresh refused: HTTP 400 invalid_request\n"
        f"{stamp(now - 600)},000 - WARNING - Usage fetch failed for account 1: http-401\n"
        f"{stamp(now - 300)},000 - WARNING - Usage fetch failed for account 1: http-429, retry-after 3600s\n"
    )
    (f,) = doctor.check_log(log, now, since_install=now - 3600)
    assert (f.code, f.level, f.fix) == ("claude-refresh-refused", "warning", "agent")
    assert "HTTP 400 invalid_request" in f.evidence[-1]
    # Refusals from before the current install were the old build's; the new one gets a clean slate.
    assert doctor.check_log(log, now, since_install=now - 60)[0].code == "usage-rate-limited"
