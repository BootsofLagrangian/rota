import json
import subprocess
from argparse import Namespace
from datetime import UTC, datetime

import pytest
from rich.console import Console

from rota.domain.models import Account, ProviderState, Window
from rota.engine import commands, doctor_fix, doctor_look, replay
from rota.engine.doctor import Finding, Report
from rota.engine.inbox import CLAIM_TTL_S, Inbox, InboxError, Note, key_of, parse_notes

REPO = "someone4242/private-notes"
T0 = 1_800_000_000.0


class FakeGitHub:
    """Just enough of `gh` to keep issues and comments in memory."""

    def __init__(self, visibility="PRIVATE"):
        self.visibility, self.issues, self.now, self.pr_state = visibility, [], T0, "OPEN"
        self.before_comment = None

    def add_comment(self, number, body):
        stamp = datetime.fromtimestamp(self.now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.issues[number - 1]["comments"].append({"body": body, "createdAt": stamp})

    def __call__(self, argv):
        opt = lambda name: argv[argv.index(name) + 1]  # noqa: E731
        out, what = "", argv[1:3]
        if what == ["repo", "view"]:
            out = json.dumps({"visibility": self.visibility, "hasIssuesEnabled": True})
        elif what == ["api", "graphql"]:
            start = next((int(a[7:]) for a in argv if a.startswith("cursor=")), 0)
            rows = [{**i, "comments": {"nodes": i["comments"]}} for i in self.issues]
            page = {"hasNextPage": start + 2 < len(rows), "endCursor": str(start + 2)}
            issues = {"pageInfo": page, "nodes": rows[start : start + 2]}
            out = json.dumps({"data": {"repository": {"issues": issues}}})
        elif what == ["issue", "create"]:
            n = len(self.issues) + 1
            self.issues.append(
                {"number": n, "title": opt("--title"), "body": opt("--body"), "url": f"https://x.test/{n}",
                 "state": "OPEN", "stateReason": "", "comments": []}
            )  # fmt: skip
            out = f"https://x.test/{n}\n"
        elif what == ["issue", "comment"]:
            if self.before_comment:
                hook, self.before_comment = self.before_comment, None
                hook()
            self.add_comment(int(argv[3]), opt("--body"))
        elif what == ["issue", "close"]:
            reason = opt("--reason").replace(" ", "_").upper()
            self.issues[int(argv[3]) - 1].update(state="CLOSED", stateReason=reason)
        elif what == ["pr", "view"]:
            out = self.pr_state + "\n"
        return subprocess.CompletedProcess(argv, 0, out, "")


@pytest.fixture
def hub():
    return FakeGitHub()


@pytest.fixture
def box(hub):
    return Inbox(REPO, hub, lambda: {"real@example.org"}, lambda: hub.now)


def state(box, number=1):
    return box.get(number).state


def test_setup_refuses_a_public_repository():
    with pytest.raises(InboxError, match="not private"):
        Inbox(REPO, FakeGitHub("PUBLIC")).setup()
    Inbox(REPO, FakeGitHub()).setup()


def test_a_symptom_is_filed_once_and_not_again_after_not_a_problem(box, hub):
    note = Note("Badge too long", "seen", key="long-badge")
    assert len(box.file([note, note])) == 1
    assert box.file([note]) == []
    box.close(1, "this account is special")
    assert state(box) == "not a problem" and box.file([note]) == []
    # A repaired symptom that shows up again is news.
    hub.issues[0]["stateReason"] = "COMPLETED"
    assert state(box) == "fixed" and len(box.file([note])) == 1


def test_long_reports_with_the_same_start_stay_apart(box):
    start = "the antigravity panel on the board looks odd when "
    assert (
        len(box.file([Note(start + "narrow"), Note(start + "wide"), Note("\u4242\u4243"), Note("\u4244")]))
        == 4
    )
    assert box.file([Note(start.upper() + " wide"), Note("\u4244")]) == []


def test_a_readable_key_from_before_digests_still_matches(box, hub):
    old = "codex-coupon-expires-before-weekly-reset"
    box.file([Note("coupon", key="x")])
    hub.issues[0]["body"] = f"seen\n\n<!-- rota-key:{old} -->"
    assert box.file([Note("coupon", key=old)]) == box.file([Note("coupon", key=old.title())]) == []
    assert len(box.file([Note("other", key="codex-coupon-expires-before-the-monthly-reset")])) == 1


def test_reports_about_different_glyphs_stay_apart(box):
    assert len(box.file([Note("glyph ¤ is missing"), Note("glyph ◈ is missing")])) == 2
    assert box.file([Note("Glyph ◈  is missing")]) == []


def test_every_page_of_notes_is_read(box):
    box.file([Note(f"odd {i}") for i in range(5)])
    assert [i.number for i in box.items()] == [1, 2, 3, 4, 5]


def test_notes_and_comments_are_masked(box, hub):
    box.file([Note("real@example.org is odd", "token ya29.abcdef for other@example.org")])
    box.file([Note("real@example.org again")])  # the key is made from the title
    box.question(1, box.claim(1), "is real@example.org yours?")
    text = json.dumps(hub.issues)
    assert "example.org" not in text and "ya29" not in text and "real" not in text
    hub.add_comment(1, "typed on GitHub: real@example.org")
    assert "example.org" not in str(box.items())


def test_only_one_host_gets_a_note_and_a_dead_claim_expires(box, hub):
    box.file([Note("odd")])
    # The other host's comment lands between our look and our claim: it was first, so it wins.
    hub.before_comment = lambda: hub.add_comment(1, "Taken.\n\n<!-- rota:claim other4242 -->")
    assert not box.claim(1) and state(box) == "taken"
    hub.now += CLAIM_TTL_S + 1
    assert state(box) == "open" and box.claim(1)
    assert not box.claim(1)


def test_question_waits_for_a_person_and_repeated_failure_becomes_one(box):
    box.file([Note("odd")])
    box.question(1, box.claim(1), "Is this account free?")
    assert state(box) == "question" and not box.claim(1)
    box.answer(1, "no, Google granted it quota")
    assert state(box) == "open"
    for expected in ("open", "question"):
        box.failed(1, box.claim(1), "tests fail")
        assert state(box) == expected


@pytest.mark.parametrize(
    ("pr_state", "expected"), [("OPEN", "pr"), ("MERGED", "fixed"), ("CLOSED", "question")]
)
def test_pull_requests_are_followed_up(box, hub, pr_state, expected):
    box.file([Note("odd")])
    box.pull_request(1, box.claim(1), "https://github.com/BootsofLagrangian/rota/pull/4242")
    hub.pr_state = pr_state
    box.settle()
    assert state(box) == expected
    if expected == "question":
        box.answer(1, "smaller please")
        assert state(box) == "open" and box.get(1).pr == ""


def test_nothing_is_written_once_the_repository_is_public(hub):
    box = Inbox(REPO, hub, clock=lambda: hub.now)
    assert box.file([Note("first")])
    hub.issues.clear()
    hub.visibility = "PUBLIC"  # also when it changes between two writes
    for write in (lambda: box.file([Note("odd")]), lambda: box._comment(1, "x")):
        with pytest.raises(InboxError, match="not private"):
            write()
    assert hub.issues == []


def test_a_late_claim_cannot_undo_a_result_or_a_close(box, hub):
    box.file([Note("odd")])
    mine = box.claim(1)

    def other_finished_first():
        box.question(1, mine, "Is it meant to be so?")

    assert state(box) == "taken"
    other_finished_first()
    hub.add_comment(1, "Taken.\n\n<!-- rota:claim late4242 -->")
    hub.add_comment(1, "PR\n\n<!-- rota:pr late4242 https://x.test/9 -->")
    assert state(box) == "question"
    box.answer(1, "no")
    hub.before_comment = lambda: hub.issues[0].update(state="CLOSED", stateReason="NOT_PLANNED")
    assert not box.claim(1)


def test_parse_notes_takes_json_out_of_prose_and_survives_garbage():
    (n,) = parse_notes('Here:\n```json\n[{"title": "t", "key": "k", "seen": "s", "kind": "feature"}, 3]\n```')
    assert (n.title, n.key, n.kind) == ("t", "k", "feature") and "s" in n.body
    assert parse_notes("[]") == parse_notes("nothing odd") == parse_notes("[broken") == []
    assert len(parse_notes(json.dumps([{"title": str(i)} for i in range(9)]))) == 3


def _report():
    a = Account("agy", "1", "real@example.org", "secret-sub-4242", True, "ok", 1.0, plan="A very long plan name",
                windows=(Window("gemini-5h", "Gemini 5h", 10.0, None, "gemini"),), account_id="acct-4242")  # fmt: skip
    return Report(states=[ProviderState("agy", "Antigravity", [a], notice="real@example.org is now active")])


def test_look_evidence_shows_the_board_without_identities(tmp_path):
    def draw(states, width):
        return "\n".join(f"{a.label} {a.plan} at {width}" for s in states for a in s.accounts)

    log = tmp_path / "log"
    log.write_text("2026-12-24 failed for real@example.org\n")
    facts, sources = doctor_look.evidence(_report(), draw, {"real@example.org"}, log, "3p")
    assert "rotation: 3p" in facts and not any("rotation: 3p" in x for x in sources)
    assert "A very long plan name" in facts and "@example.test" in facts and "failed for" in facts
    assert not any(x in facts for x in ("example.org", "secret-sub", "acct-4242"))
    assert len(replay.alias("somebody@example.org", 1)) == len("somebody@example.org")


def test_look_agent_gets_no_tools_and_hears_what_was_explained(box):
    assert doctor_look.look_argv("claude", "q")[-2:] == ["--tools", ""]
    codex = doctor_look.look_argv("codex", "q")
    assert codex[codex.index("--sandbox") + 1] == "read-only"
    box.file([Note("Starter plan", key="starter")])
    box.close(1, "it is a scientist account")
    seen = {}

    def runner(argv, cwd, timeout):
        seen["prompt"] = argv[2]
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    assert doctor_look.look("claude", "FACTS", ["FACTS"], box.items(), runner) == []
    assert "it is a scientist account" in seen["prompt"] and "FACTS" in seen["prompt"]
    failing = lambda argv, cwd, timeout: subprocess.CompletedProcess(argv, 1, "[]", "")  # noqa: E731
    assert doctor_look.look("claude", "", [], [], failing) is None


BOARD = "| Weekly  ---- 8% |\n| Included ---- 0% |"


def _looks(*replies):
    """An agent that gives these replies in turn, and the prompts it was asked."""
    asked = []

    def runner(argv, cwd, timeout):
        asked.append(argv[2])
        return subprocess.CompletedProcess(argv, 0, json.dumps(replies[len(asked) - 1]), "")

    return runner, asked


def test_a_suspicion_without_proof_on_the_real_board_is_dropped():
    claims = [
        {"title": "label touches the bar", "quote": "| Included---- 0% |"},  # misread: the space is there
        {"title": "no proof at all"},
        {"title": "proof too thin", "quote": "0%"},
        {"title": "rows swapped", "quote": "| Included ---- 0% |\n| Weekly  ---- 8% |"},
        {"title": "line break made up", "quote": "| Weekly\n---- 8% |"},
        {"title": "real", "quote": "| Weekly  ---- 8% |  \n| Included ---- 0% |\n"},
    ]
    dropped = []
    for claim in claims[:-1]:
        runner, asked = _looks([claim])
        assert (
            doctor_look.look("claude", BOARD, [BOARD], [], runner, lambda n, why: dropped.append(n.title))
            == []
        )
        assert len(asked) == 1  # nothing left to ask the second agent about
    assert dropped == [c["title"] for c in claims[:-1]]
    runner, asked = _looks(
        [claims[-1]], [{"claim": 1, "keep": True, "why": "true", "proof": "Included ----"}]
    )
    (note,) = doctor_look.look("claude", BOARD, [BOARD], [], runner)
    assert note.title == "real" and "Included ---- 0%" in note.body and "Try to refute" in asked[1]


def test_only_what_the_second_agent_confirms_becomes_a_note():
    titles = ("a user setting", "a fault", "misread twice")
    claims = [{"title": t, "quote": "Weekly  ----"} for t in titles]
    verdicts = [
        {"claim": 1, "keep": False, "why": "a setting"},
        {"claim": 2, "keep": True, "proof": "Weekly  -"},
        {"claim": 3, "keep": True, "proof": "Weekly----"},  # agrees with the first agent, but it is not there
    ]
    runner, _ = _looks(claims, verdicts)
    dropped = {}
    kept = doctor_look.look(
        "claude", BOARD, [BOARD], [], runner, lambda n, why: dropped.update({n.title: why})
    )
    assert [n.title for n in kept] == ["a fault"]
    assert dropped["a user setting"] == "a setting" and "not on the board" in dropped["misread twice"]
    runner, _ = _looks(claims[:1], [])
    doctor_look.look("claude", BOARD, [BOARD], [], runner, lambda n, why: dropped.update({n.title: why}))
    assert "did not confirm" in dropped["a user setting"]

    def dies_second(argv, cwd, timeout):
        first = "Try to refute" not in argv[2]
        return subprocess.CompletedProcess(argv, 0 if first else 1, json.dumps(claims) if first else "", "")

    assert doctor_look.look("claude", BOARD, [BOARD], [], dies_second) is None


def test_replay_keeps_the_drawing_and_drops_the_people(tmp_path, capsys):
    from dataclasses import replace

    from rota.cli import main
    from rota.domain.models import Benefit

    now = datetime.now().timestamp()
    (state,) = _report().states
    window = Window("gemini-5h", "Gemini 5h", 10.0, now + 3600, "gemini")
    note = Benefit("Credits", "of real@example.org")
    account = replace(state.accounts[0], observed_at=now - 7200 - 60, windows=(window,), benefits=(note,))
    text = replay.pack([replace(state, accounts=[account])], now - 7200, "gemini", {"real@example.org"})
    assert not any(x in text for x in ("example.org", "secret-sub", "acct-4242"))
    ((copy,), pool) = replay.unpack(text, now)
    (a,) = copy.accounts
    assert pool == "gemini" and len(a.label) == len("real@example.org")
    assert now - a.observed_at == pytest.approx(60) and a.windows[0].resets_at == pytest.approx(now + 10800)
    file = tmp_path / "board.json"
    file.write_text(text)
    assert main(["list", "--replay", str(file), "--width", "90"]) == 0
    out = capsys.readouterr().out
    assert "A very long plan name" in out and max(map(len, out.splitlines())) == 90
    with pytest.raises(ValueError):
        replay.unpack("{}", now)


class AgentRun:
    """git/gh/uv answers for one repair; the agent leaves notes and, if asked to, no commit."""

    def __init__(self, commits="1"):
        self.calls, self.commits = [], commits

    def __call__(self, argv, cwd=None, timeout=600):
        self.calls.append(argv)
        out = ""
        if argv[:3] == ["git", "worktree", "add"]:
            from pathlib import Path

            Path(argv[-2]).mkdir(parents=True, exist_ok=True)
        elif argv[0] == "claude":
            (cwd / doctor_fix.NOTES_FILE).write_text(
                '[{"title": "switching looks racy", "key": "race", "quote": "def switch"}]'
            )
            out = "Is this account meant to be free?"
        elif argv[:2] == ["git", "status"]:
            assert not (cwd / doctor_fix.NOTES_FILE).exists()  # never committed
            assert not (cwd / doctor_fix.EVIDENCE_FILE).exists()
        elif argv[:3] == ["git", "rev-list", "--count"]:
            out = self.commits
        elif argv[:3] == ["gh", "repo", "view"]:
            out = "WRITE"
        elif argv[:3] == ["gh", "pr", "create"]:
            out = "https://github.com/BootsofLagrangian/rota/pull/4242"
        return subprocess.CompletedProcess(argv, 0, out, "")


def test_a_private_note_never_reaches_the_public_pull_request(tmp_path):
    run = AgentRun()
    result = doctor_fix.fix(
        Report(), "claude", tmp_path, run, lambda: set(), lambda m: None, brief="PRIVATE DETAIL"
    )
    assert result.ok and [n.key for n in result.notes] == ["race"]
    prompt = next(c for c in run.calls if c[0] == "claude")[2]
    assert "PRIVATE DETAIL" in prompt and "reproduce it" in prompt
    pr = next(c for c in run.calls if c[:3] == ["gh", "pr", "create"])
    assert "PRIVATE DETAIL" not in " ".join(pr) and "meant to be free" not in " ".join(pr)


def test_a_stopped_repair_still_returns_its_notes(tmp_path):
    class Slow(AgentRun):
        def __call__(self, argv, cwd=None, timeout=600):
            done = super().__call__(argv, cwd, timeout)
            if argv[0] == "claude":
                raise subprocess.TimeoutExpired(argv, timeout)
            return done

    slow = doctor_fix.fix(Report(), "claude", tmp_path, Slow(), lambda: set(), lambda m: None, brief="x")
    assert not slow.ok and [n.key for n in slow.notes] == ["race"]

    def no_network(argv, cwd=None, timeout=600):
        return subprocess.CompletedProcess(argv, 1, "", "offline")

    assert not doctor_fix.fix(Report(), "claude", tmp_path, no_network, lambda: set(), lambda m: None, "x").ok


@pytest.mark.parametrize(
    ("line", "pushed"),
    [
        ("+ID = '12ab34cd-0000-4000-8000-1234567890ab'", False),
        ("+ID = '123456789012-abc.apps.googleusercontent.com'", False),
        ("+T = 'ya29.abcdefghijk'", False),
        ("+ID = '42424242-4242-4242-4242-424242424242'", True),
        ("-ID = '12ab34cd-0000-4000-8000-1234567890ab'", True),
    ],
)
def test_token_and_client_id_shapes_stop_the_push(tmp_path, line, pushed):
    class Diff(AgentRun):
        def __call__(self, argv, cwd=None, timeout=600):
            done = super().__call__(argv, cwd, timeout)
            return subprocess.CompletedProcess(argv, 0, line, "") if argv[:2] == ["git", "diff"] else done

    run = Diff()
    assert doctor_fix.fix(Report(), "claude", tmp_path, run, lambda: set(), lambda m: None, "x").ok is pushed
    assert any(c[:2] == ["git", "push"] for c in run.calls) is pushed


def test_commit_messages_are_checked_whole(tmp_path):
    class Message(AgentRun):
        def __call__(self, argv, cwd=None, timeout=600):
            done = super().__call__(argv, cwd, timeout)
            text = "Fix it\n\n- the id 12ab34cd-0000-4000-8000-1234567890ab moved\n"
            return subprocess.CompletedProcess(argv, 0, text, "") if argv[:2] == ["git", "log"] else done

    run = Message()
    assert not doctor_fix.fix(Report(), "claude", tmp_path, run, lambda: set(), lambda m: None, "x").ok
    assert not any(c[:2] == ["git", "push"] for c in run.calls)


def test_failed_cleanups_keep_the_notes(tmp_path, monkeypatch):
    class Stuck(AgentRun):
        def __call__(self, argv, cwd=None, timeout=600):
            if argv[:3] == ["git", "worktree", "remove"]:
                raise subprocess.TimeoutExpired(argv, timeout)
            return super().__call__(argv, cwd, timeout)

    result = doctor_fix.fix(Report(), "claude", tmp_path, Stuck(), lambda: set(), lambda m: None, "x")
    assert result.ok and len(result.notes) == 1

    def denied(self):
        raise PermissionError(self)

    monkeypatch.setattr("pathlib.Path.unlink", denied)
    run = AgentRun()
    result = doctor_fix.fix(Report(), "claude", tmp_path, run, lambda: set(), lambda m: None, "x")
    assert not result.ok and len(result.notes) == 1
    assert not any(c[:2] == ["git", "push"] for c in run.calls)


def test_the_agents_own_commits_are_folded_so_notes_cannot_hide_in_history(tmp_path):
    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True).stdout

    git("init", "-q", "-b", "work")
    git("config", "user.email", "t@example.test")
    git("config", "user.name", "t")
    git("commit", "-q", "--allow-empty", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    (tmp_path / doctor_fix.NOTES_FILE).write_text('[{"title": "PRIVATE"}]')
    (tmp_path / "fix.py").write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-q", "-m", "Fix the scanner")
    notes = []
    doctor_fix._take_notes(tmp_path, notes)
    assert len(notes) == 1
    doctor_fix._commit_agent_changes(tmp_path, doctor_fix._run)
    assert "PRIVATE" not in git("log", "-p", "origin/main..HEAD")
    assert git("log", "--format=%s", "origin/main..HEAD").split("\n")[0] == "Fix the scanner"
    assert git("show", "HEAD:fix.py") == "x = 1\n"


def test_a_repair_is_drawn_on_the_real_board_before_and_after(tmp_path):
    class Drawing(AgentRun):
        fixed = False

        def __call__(self, argv, cwd=None, timeout=600):
            done = super().__call__(argv, cwd, timeout)
            if argv[0] == "claude":
                assert (cwd / doctor_fix.EVIDENCE_FILE).read_text() == "BOARD COPY"
                self.fixed = True
            if argv[:4] == ["uv", "run", "rota", "list"]:
                text = "same line\n" + ("fixed legend\n" if self.fixed else "broken legend\n")
                return subprocess.CompletedProcess(argv, 0, text, "")
            return done

    run = Drawing()
    result = doctor_fix.fix(
        Report(), "claude", tmp_path, run, lambda: set(), lambda m: None, brief="x", evidence="BOARD COPY"
    )
    assert result.ok and "-broken legend\n+fixed legend" in result.proof
    assert "--replay" in next(c for c in run.calls if c[0] == "claude")[2]
    pr = next(c for c in run.calls if c[:3] == ["gh", "pr", "create"])
    assert "legend" not in " ".join(pr)
    text = doctor_fix.compare({80: "a", 120: "a"}, {80: "a"})
    assert "looks the same at 80" in text and "could not be drawn at 120" in text


def test_a_failed_drawing_costs_neither_the_repair_nor_its_notes(tmp_path):
    class NoDrawing(AgentRun):
        def __call__(self, argv, cwd=None, timeout=600):
            if argv[:4] == ["uv", "run", "rota", "list"]:
                raise subprocess.TimeoutExpired(argv, timeout)
            done = super().__call__(argv, cwd, timeout)
            return subprocess.CompletedProcess(argv, 1, "", "") if argv[:2] == ["git", "grep"] else done

    result = doctor_fix.fix(
        Report(), "claude", tmp_path, NoDrawing(), lambda: set(), lambda m: None, brief="x", evidence="{}"
    )
    assert result.ok and result.pr_url and "could not be drawn" in result.proof
    assert result.notes == [] and "Not checked" in result.log[-1]


@pytest.mark.parametrize(
    ("line", "pushed"),
    [
        ("row = '│ Weekly ━━━━━━━━━━┄┄┄┄┄┄┄┄  36% @ 2d14h │'", False),
        ("label = 'aaaaaaa7@example.test'", False),
        ("# the user joined a programme for scientists in October", False),
        ("# It is free. It has quota. Google gave it.", False),
        ("# paid by the lab until the end of summer", False),
        ("row = '│ Weekly ━━━━━━━━━━┄┄┄┄┄┄┄┄  42% @ 4d42h │'", True),
        ("legend = 'the quoted legend line may be repeated in code'", True),
    ],
)
def test_nothing_private_is_copied_into_the_repository(tmp_path, line, pushed):
    brief = """**Seen:** The plan looks odd. the user joined a programme for scientists in October.
- It is free. It has quota. Google gave it.
**paid by the lab until the end of summer**

```
the quoted legend line may be repeated in code
```"""

    class Copying(AgentRun):
        def __call__(self, argv, cwd=None, timeout=600):
            done = super().__call__(argv, cwd, timeout)
            if argv[:4] == ["uv", "run", "rota", "list"]:
                board = "│ Weekly ━━━━━━━━━━┄┄┄┄┄┄┄┄  36% @ 2d14h │\n"
                return subprocess.CompletedProcess(argv, 0, board, "")
            return (
                subprocess.CompletedProcess(argv, 0, "+" + line, "") if argv[:2] == ["git", "diff"] else done
            )

    run, copy = Copying(), '{"label": "aaaaaaa7@example.test"}'
    result = doctor_fix.fix(Report(), "claude", tmp_path, run, lambda: set(), lambda m: None, brief, copy)
    assert result.ok is pushed and any(c[:2] == ["git", "push"] for c in run.calls) is pushed


def test_saved_credentials_of_any_shape_count_as_identities(tmp_path, monkeypatch):
    monkeypatch.setattr("rota.system.datadir.cc_root", lambda: tmp_path)
    monkeypatch.setattr("rota.system.datadir.agy_root", lambda: tmp_path / "none")
    saved = {
        "tokens": {"refresh_token": "opaque.4242/4242+4242424242", "expires": "2026-12-24T00:00:00.000Z"}
    }
    (tmp_path / "account-1.json").write_text(json.dumps(saved))
    assert doctor_fix._identities() == {"opaque.4242/4242+4242424242"}


def test_replay_does_not_move_the_old_state_directory(tmp_path, monkeypatch, capsys):
    from rota.cli import main

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    (tmp_path / "auth-monitor").mkdir()
    file = tmp_path / "board.json"
    file.write_text(replay.pack(_report().states, T0))
    assert main(["list", "--replay", str(file), "--width", "80"]) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["auth-monitor", "board.json"]


def test_side_notes_need_proof_from_the_code_or_the_board(tmp_path):
    class NoSuchLine(AgentRun):
        def __call__(self, argv, cwd=None, timeout=600):
            done = super().__call__(argv, cwd, timeout)
            return subprocess.CompletedProcess(argv, 1, "", "") if argv[:2] == ["git", "grep"] else done

    result = doctor_fix.fix(Report(), "claude", tmp_path, NoSuchLine(), lambda: set(), lambda m: None, "x")
    assert result.ok and result.notes == [] and "Not a note" in result.log[-1]


def _work(box, monkeypatch, tmp_path, run):
    monkeypatch.setattr(doctor_fix, "pick_agent", lambda preferred=None: "claude")
    real = doctor_fix.fix
    monkeypatch.setattr(
        doctor_fix,
        "fix",
        lambda r, a, progress, brief, evidence: real(r, a, tmp_path, run, lambda: set(), progress, brief),
    )
    return commands._work(box, Namespace(agent=None, number=None), Console(quiet=True))


def test_work_ends_in_a_pull_request_or_a_question_and_files_side_findings(box, monkeypatch, tmp_path):
    box.file([Note("odd")])
    assert _work(box, monkeypatch, tmp_path, AgentRun()) == 0
    assert state(box) == "pr" and box.get(1).pr.endswith("/4242")
    assert box.get(2).key == key_of("race")


def test_work_asks_when_no_code_change_is_right(box, monkeypatch, tmp_path):
    box.file([Note("odd")])
    assert _work(box, monkeypatch, tmp_path, AgentRun(commits="0")) == 1
    assert state(box) == "question" and "meant to be free" in box.get(1).comments[-1]


def test_doctor_leaves_a_note_instead_of_fixing_when_nobody_says_go(box, monkeypatch, capsys):
    finding = Finding("warning", "claude-client-id", "Claude Code", "no client id", "teach it", "agent")
    monkeypatch.setattr("rota.engine.doctor.run", lambda monitor, demo: Report([finding]))
    monkeypatch.setattr(commands, "_inbox", lambda history: box)
    monkeypatch.setattr("sys.stdin", type("Pipe", (), {"isatty": lambda self: False})())
    monkeypatch.setattr(doctor_fix, "pick_agent", lambda preferred=None: "claude")
    monkeypatch.setattr(doctor_fix, "fix", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.setattr(commands, "_look", lambda *a: pytest.fail("must not start"))
    monitor = Namespace(history=None)
    args = Namespace(demo=False, json=False, no_fix=False, yes=False, agent=None)
    assert commands.doctor(monitor, args, Console(quiet=True)) == 1
    assert box.get(1).key == key_of("claude-client-id")
    args.no_fix = True
    commands.doctor(monitor, args, Console(quiet=True))
    assert len(box.items()) == 1
