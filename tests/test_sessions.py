"""Calls counted from what the CLIs keep on disk: sessions that a command or another session started."""

import json
import os
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rota.domain.running import Running, build
from rota.engine.monitor import CALLER_WAIT_S, Monitor
from rota.system import sessions
from rota.ui.running_view import footnote

NOW = 1_800_000_000.0
MINUTE, HOUR, DAY = 60.0, 3600.0, 86400.0


def dated(path, at):
    """A file as it was left by its last record."""
    os.utime(path, (at, at))
    return path


def iso(at):
    return datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "Z")


class Disk:
    """The files of the three CLIs, as far as rota looks at them."""

    def __init__(self, home: Path):
        self.roots = {
            "claude": home / "claude" / "projects",
            "codex": home / "codex" / "sessions",
            "agy": home / "agy" / "conversations",
        }
        for root in self.roots.values():
            root.mkdir(parents=True)
        (self.roots["claude"] / "web").mkdir()
        with sqlite3.connect(home / "codex" / "state_5.sqlite") as db:
            db.execute("CREATE TABLE threads (rollout_path TEXT, created_at INTEGER, cwd TEXT, source TEXT)")
        with sqlite3.connect(home / "agy" / "conversation_summaries.db") as db:
            db.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, last_modified_time TEXT, parent_conversation_id TEXT)"
            )

    def codex(self, name, at, source="exec", cwd="/work/web"):
        path = str(self.roots["codex"] / f"{name}.jsonl")
        with sqlite3.connect(self.roots["codex"].parent / "state_5.sqlite") as db:
            db.execute("INSERT INTO threads VALUES (?, ?, ?, ?)", (path, int(at), cwd, source))
        return path

    def claude(self, name, at, entrypoint="sdk-cli", commands=()):
        """A transcript with (time, command) records."""
        path = self.roots["claude"] / "web" / f"{name}.jsonl"
        rows = [{"type": "user", "timestamp": iso(at), "entrypoint": entrypoint, "cwd": "/work/web"}]
        for when, command in commands:
            tool = {"type": "tool_use", "name": "Bash", "input": {"command": command}}
            rows.append({"type": "assistant", "timestamp": iso(when), "message": {"content": [tool]}})
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return str(dated(path, max([at, *(when for when, _ in commands)])))

    def agy(self, name, at, parent="", commands=()):
        with sqlite3.connect(self.roots["agy"].parent / "conversation_summaries.db") as db:
            stamp = datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M:%S.123456789+00:00")
            db.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?)", (name, stamp, parent))
        log = self.roots["agy"].parent / "brain" / name / ".system_generated" / "logs" / "transcript.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(
            "".join(
                json.dumps(
                    {
                        "created_at": iso(when),
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": command}}],
                    }
                )
                + "\n"
                for when, command in commands
            )
        )
        dated(log, max([at, *(when for when, _ in commands)]))
        return str(self.roots["agy"] / f"{name}.db")


@pytest.fixture
def disk(tmp_path):
    return Disk(tmp_path)


def found(disk, since=NOW - 7 * DAY, known=None):
    return {
        (s.provider, Path(s.session).stem, s.own) for s in sessions.started(disk.roots, since, known or {})
    }


def test_only_sessions_that_no_person_opened_are_listed(disk):
    disk.codex("typed", NOW - HOUR, source="cli")
    disk.codex("called", NOW - HOUR)
    disk.codex("spawned", NOW - HOUR, source='{"subagent":{"thread_spawn":{"parent_thread_id":"t4242"}}}')
    disk.codex("guardian", NOW - HOUR, source='{"subagent":{"other":"guardian"}}')
    disk.codex("old", NOW - 8 * DAY)
    disk.claude("typed", NOW - HOUR, entrypoint="cli")
    disk.claude("called", NOW - HOUR)
    disk.agy("typed", NOW - HOUR)
    disk.agy("child", NOW - HOUR, parent="typed")
    expected = {
        ("codex", "called", False),
        ("codex", "spawned", True),
        ("claude", "called", False),
        ("agy", "child", True),
    }
    assert found(disk) == expected


def test_a_transcript_is_opened_once(disk, monkeypatch):
    disk.claude("called", NOW - HOUR)
    known = {}
    first = sessions.started(disk.roots, NOW - DAY, known)
    monkeypatch.setattr("builtins.open", lambda *a, **k: pytest.fail("opened again"))
    assert sessions.started(disk.roots, NOW - DAY, known) == first != []


def test_files_of_another_shape_count_nothing(tmp_path):
    disk = Disk(tmp_path)
    with sqlite3.connect(tmp_path / "codex" / "state_6.sqlite") as db:  # a newer version, another table
        db.execute("CREATE TABLE thread (id TEXT)")
    (tmp_path / "agy" / "conversation_summaries.db").write_bytes(
        b"not a database, but long enough to look at"
    )
    (disk.roots["claude"] / "web" / "empty.jsonl").write_text("")
    assert found(disk) == set()
    assert sessions.started({}, 0, {}) == []
    assert sessions.started({k: tmp_path / "gone" / k for k in disk.roots}, 0, {}) == []


def caller(disk, provider, at, *at_work):
    s = sessions.Started(provider, "s4242", at, "/work/web", False)
    return sessions.caller(s, list(at_work))


def test_the_caller_is_whoever_ran_the_command_at_that_time(disk):
    noise = [(NOW - 5 * DAY + i * MINUTE, "ls " + "x" * 400) for i in range(3000)]
    long = disk.claude(
        "long", NOW - 5 * DAY, "cli", [*noise, (NOW - 4, "cd web && codex exec -s read-only 'go'")]
    )
    quiet = disk.claude("quiet", NOW - DAY, "cli", [(NOW - 4, "grep codex notes.txt")])
    assert Path(long).stat().st_size > 10 * sessions.HEAD
    assert caller(disk, "codex", NOW, ("claude", quiet), ("claude", long)) == ("claude", long)
    assert caller(disk, "codex", NOW + HOUR, ("claude", long)) is None  # that command was for another session
    assert caller(disk, "claude", NOW, ("claude", long)) is None  # and it started Codex, not Claude
    # Antigravity dates a command when the model begins to answer, so it is looked for further back.
    agy = disk.agy("conv", NOW, commands=[(NOW - 90, "claude --model opus -p 'review'")])
    assert caller(disk, "claude", NOW, ("agy", agy)) == ("agy", agy)
    # Two CLIs that ran the same thing at the same time: no guess.
    both = disk.agy("both", NOW, commands=[(NOW - 10, "codex exec 'x'")])
    assert caller(disk, "codex", NOW, ("claude", long), ("agy", both)) is None
    assert caller(disk, "codex", NOW, ("claude", "/gone.jsonl"), ("agy", "/gone/conversations/x.db")) is None


def test_the_board_adds_them_to_the_calls_it_saw(tmp_path, monkeypatch):
    disk, now = Disk(tmp_path), time.time()
    monkeypatch.setenv("HOME", str(tmp_path))
    launcher = disk.claude("s1", now - DAY, "cli", [(now - 2 * HOUR, "codex exec 'a'")])
    named = disk.codex("named", now - 2 * HOUR + 2)
    seen = disk.codex("seen", now - 3 * HOUR)
    disk.codex("nobody", now - 4 * HOUR)
    late = disk.codex("late", now - MINUTE)
    disk.codex("doctor", now - 2 * HOUR, cwd=str(tmp_path / ".cache" / "rota" / "worktrees" / "fix"))
    monitor = Monitor({}, tmp_path / "state", ledger=False, aftercare=False)
    monitor.ledger.roots = disk.roots
    with monitor.history.connect() as db:
        hour = int((now - 2 * HOUR) // 3600)
        row = ("claude", "claude-opus-5-6", hour, launcher, 1, 0, 0, 0, 1)
        db.execute("INSERT INTO token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    monitor.history.note_calls([("boot:1:1", now - 3 * HOUR, "agy", "codex", "conv", seen)])

    def calls():
        return sorted(monitor.history.calls_since(now - 7 * DAY))

    monitor._note_started(now, now - 7 * DAY)
    assert calls() == [("agy", "codex", "conv", seen)]  # the token counts have not been read yet
    monitor.ledger.read = True
    for _ in range(2):
        monitor._note_started(now, now - 7 * DAY)
    nobody = str(disk.roots["codex"] / "nobody.jsonl")
    expected = [("", "codex", "", nobody), ("agy", "codex", "conv", seen), ("claude", "codex", "s1", named)]
    assert calls() == expected  # `late` may still find its caller
    monitor._note_started(now + CALLER_WAIT_S, now - 7 * DAY)
    assert calls() == sorted([*expected, ("", "codex", "", late)])
    running = build([], [], calls())
    assert set(running.calls) == {("agy", "codex", 1), ("claude", "codex", 1)}
    assert running.unknown == (("codex", 2),)
    monitor.history.record([], now + 40 * DAY)
    assert calls() == []


def test_the_panel_says_how_many_calls_have_no_line():
    running = Running(unknown=(("codex", 2), ("claude", 1)))
    assert footnote(running, True) == " 3 more calls, caller unknown "
    assert footnote(Running(unknown=(("codex", 1),)), True) == " 1 more call, caller unknown "
    assert footnote(running, False) == footnote(Running(), True) == footnote(None, True) == ""
