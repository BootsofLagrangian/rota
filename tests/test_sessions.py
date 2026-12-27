"""Calls counted from what the CLIs keep on disk: sessions that a command or another session started."""

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from rota.domain.running import Models, Running, build, new_calls
from rota.engine.monitor import Monitor
from rota.system import sessions
from rota.ui.running_view import footnote

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="calls are only counted where processes can be listed"
)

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

    def agy(self, name, at, parent="", commands=(), began=None):
        """A conversation that last changed at `at`."""
        with sqlite3.connect(self.roots["agy"].parent / "conversation_summaries.db") as db:
            stamp = datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M:%S.123456789+00:00")
            db.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?)", (name, stamp, parent))
        log = self.roots["agy"].parent / "brain" / name / ".system_generated" / "logs" / "transcript.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(
            json.dumps(
                {"created_at": iso(min([began or at, *(when for when, _ in commands)])), "type": "USER_INPUT"}
            )
            + "\n"
            + "".join(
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


def test_a_long_first_message_does_not_hide_a_session(disk):
    path = Path(disk.claude("called", NOW - HOUR))
    first = json.loads(path.read_text())
    start = json.dumps({"type": "user", "message": {"content": "x" * 200_000}})[:-1]
    known = {}
    path.write_text(start)  # still being written
    dated(path, NOW)
    assert sessions.started(disk.roots, NOW - DAY, known) == []
    path.write_text(start + ", " + json.dumps(first)[1:] + "\n")
    dated(path, NOW)
    assert [s.session for s in sessions.started(disk.roots, NOW - DAY, known)] == ["called"]


def test_a_changed_format_costs_only_its_own_part(disk):
    disk.codex("called", NOW - HOUR)
    disk.claude("called", NOW - HOUR)
    with sqlite3.connect(disk.roots["codex"].parent / "state_5.sqlite") as db:
        db.execute(
            "UPDATE threads SET created_at = '2027-01-15T07:00:00Z'"
        )  # text now sorts after any number
    assert found(disk) == {("claude", "called", False)}


def test_another_programs_database_is_left_as_it_is(disk):
    folder = disk.roots["codex"].parent
    disk.codex("rest", NOW - HOUR)
    with sqlite3.connect(folder / "state_5.sqlite") as db:
        db.execute("PRAGMA journal_mode=WAL")
    db.close()
    before = sorted(p.name for p in folder.iterdir())
    assert found(disk) == {("codex", "rest", False)}
    assert sorted(p.name for p in folder.iterdir()) == before == ["sessions", "state_5.sqlite"]
    writer = sqlite3.connect(folder / "state_5.sqlite")  # Codex is running: committed, but only in its log
    writer.execute("INSERT INTO threads VALUES ('/live.jsonl', ?, '', 'exec')", (int(NOW),))
    writer.commit()
    assert ("codex", "live", False) in found(disk)
    writer.close()


def test_changes_that_were_not_committed_are_not_seen(disk):
    disk.codex("called", NOW - HOUR)
    with sqlite3.connect(disk.roots["codex"].parent / "state_5.sqlite", isolation_level=None) as db:
        db.execute("BEGIN")
        db.executemany("INSERT INTO threads VALUES (?, ?, '', 'cli')", [("x" * 500, int(NOW))] * 200)
        db.execute("COMMIT")
        db.execute("PRAGMA cache_size=1")  # so that the change reaches the file before it is committed
        db.execute("BEGIN")
        db.execute("UPDATE threads SET source = 'exec'")
        assert len(found(disk)) <= 1  # locked, or as it was
        db.execute("ROLLBACK")


def test_one_file_that_cannot_be_read_hides_no_other(disk):
    disk.claude("called", NOW - HOUR)
    (disk.roots["claude"] / "web" / "a-gone.jsonl").symlink_to("/gone.jsonl")
    assert found(disk) == {("claude", "called", False)}


def session(provider="codex", at=NOW, name="s4242"):
    return sessions.Started(provider, name, at, "/work/web")


def find(s, *at_work, callers=None, family=lambda provider, source: provider):
    """(provider, transcript) of the caller."""
    got = (callers or sessions.Callers()).find(s, list(at_work), family)
    return got and got[:2]


def test_the_caller_is_whoever_ran_the_command_at_that_time(disk):
    noise = [(NOW - 5 * DAY + i * MINUTE, "ls " + "x" * 400) for i in range(3000)]
    long = disk.claude(
        "long", NOW - 5 * DAY, "cli", [*noise, (NOW - 4, "cd web && codex exec -s read-only 'go'")]
    )
    quiet = disk.claude("quiet", NOW - DAY, "cli", [(NOW - 4, "grep 'codex exec' notes.txt")])
    assert Path(long).stat().st_size > 10 * sessions.HEAD

    assert find(session(), ("claude", quiet), ("claude", long)) == ("claude", long)
    assert find(session(at=NOW + HOUR), ("claude", long)) is None  # that command was for another session
    assert find(session("claude"), ("claude", long)) is None  # and it started Codex, not Claude
    # Antigravity dates a command when the model begins to answer, so it is looked for further back.
    agy = disk.agy("conv", NOW, commands=[(NOW - 90, "claude --model opus -p 'review'")])
    assert find(session("claude"), ("agy", agy)) == ("agy", agy)
    # Two CLIs that ran the same thing at the same time: no guess. Two sessions of one CLI: the nearest.
    both = disk.agy("both", NOW, commands=[(NOW - 10, "codex exec 'x'")])
    assert find(session(), ("claude", long), ("agy", both)) is None
    near = disk.claude("near", NOW - DAY, "cli", [(NOW - 1, "codex exec 'y'")])
    assert find(session(), ("claude", long), ("claude", near)) == ("claude", near)
    assert find(session(), ("claude", long), ("claude", near), family=lambda provider, source: source) is None
    assert find(session(), ("claude", "/gone.jsonl"), ("agy", "/gone/conversations/x.db")) is None


def test_a_command_accounts_for_the_sessions_it_starts_and_no_more(disk):
    one = disk.claude("one", NOW - DAY, "cli", [(NOW - 2, "codex exec a & claude -p b")])
    loop = disk.claude(
        "loop", NOW - DAY, "cli", [(NOW + HOUR - 2, "for x in a b c; do codex exec $x & done")]
    )
    callers, at_work = sessions.Callers(), [("claude", one), ("claude", loop)]
    assert find(session(), *at_work, callers=callers) == ("claude", one)
    assert find(session("claude"), *at_work, callers=callers) == ("claude", one)
    assert find(session(at=NOW + 12), *at_work, callers=callers) is None  # by hand, for all rota knows
    for i in range(3):
        assert find(session(at=NOW + HOUR + i), *at_work, callers=callers) == ("claude", loop)


def test_two_unclear_sessions_do_not_settle_each_other(disk):
    """Sessions on two model families gave one command each: neither session says which was whose."""
    at_work = [("agy", disk.agy(f"conv{i}", NOW, commands=[(NOW - 5, "codex exec a")])) for i in (1, 2)]
    callers = sessions.Callers()
    for at in (NOW, NOW + 1):
        assert find(session(at=at), *at_work, callers=callers, family=lambda provider, source: source) is None


def test_only_tools_that_run_a_command_count(disk):
    launch = "codex exec 'go'"
    path = Path(disk.claude("edits", NOW - DAY, "cli", [(NOW - 2, launch)]))
    ran = path.read_text()
    assert find(session(), ("claude", str(path)))
    for tool, key in (("Edit", "new_string"), ("Write", "content"), ("Grep", "command")):
        path.write_text(ran.replace('"Bash"', f'"{tool}"').replace('"command"', f'"{key}"'))
        dated(path, NOW)
        assert find(session(), ("claude", str(path))) is None

    def codex(payload):
        path.write_text(
            json.dumps({"timestamp": iso(NOW - 2), "type": "response_item", "payload": payload}) + "\n"
        )
        dated(path, NOW)
        return find(session(name="other"), ("codex", str(path))) is not None

    script = 'const r = await tools.exec_command({cmd: "cd web\\ncodex exec \\"go\\"", yield_time_ms: 1});'
    assert codex({"type": "custom_tool_call", "name": "exec", "input": script})
    assert not codex({"type": "custom_tool_call", "name": "apply_patch", "input": script})
    quoted = "text('tools.exec_command({cmd: \"codex exec demo\"})')"
    for unused in ("// " + script, "/* " + script + " */", 'text({cmd: "codex exec demo"})', quoted):
        assert not codex({"type": "custom_tool_call", "name": "exec", "input": unused})
    placed = 'tools.exec_command({workdir: "https://example.test//a", "cmd": `codex exec x`})'
    assert codex({"type": "custom_tool_call", "name": "exec", "input": placed})
    assert codex(
        {
            "type": "function_call",
            "name": "shell",
            "arguments": json.dumps({"command": ["bash", "-lc", launch]}),
        }
    )
    assert not codex(
        {"type": "function_call", "name": "update_plan", "arguments": json.dumps({"cmd": launch})}
    )
    for text in (json.dumps(launch), json.dumps(launch)[:-3], launch):  # quoted again, then cut off
        log = disk.agy(f"conv{len(text)}", NOW, commands=[(NOW - 60, text)])
        assert find(session(), ("agy", log))


def test_records_out_of_order_are_found(disk):
    noise = [(NOW - DAY + i, "ls " + "x" * 400) for i in range(2000)]
    path = disk.claude(
        "s1", NOW - DAY, "cli", [*noise, (NOW + 9, "ls"), (NOW - 1, "codex exec a"), (NOW + 20, "ls")]
    )
    assert find(session(), ("claude", path)) == ("claude", path)


def test_a_transcript_cut_short_while_it_is_read_is_no_crash(disk, monkeypatch):
    path = disk.claude("s1", NOW - DAY, "cli", [(NOW - 2, "codex exec " + "x" * 200_000)])
    around = sessions._around

    def cut(f, *args):
        records = around(f, *args)
        os.truncate(path, 10)
        yield from records

    monkeypatch.setattr(sessions, "_around", cut)
    assert find(session(), ("claude", path)) is None


class Board:
    """A monitor over these files, with token counts that say who was at work."""

    def __init__(self, disk, folder):
        self.monitor = Monitor({}, folder, ledger=False, aftercare=False)
        self.monitor.ledger.roots = disk.roots
        self.history = self.monitor.history

    def used(self, provider, source, at, model):
        with self.history.connect() as db:
            row = (provider, model, int(at // 3600), source, 1, 0, 0, 0, 1)
            db.execute("INSERT INTO token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)

    def look(self, read_at, since=NOW - 7 * DAY):
        self.monitor.ledger.read_at = read_at
        self.monitor._read_models(since)
        return sorted(self.history.calls_since(since))

    def graph(self, since=NOW - 7 * DAY):
        r = build([], [], self.history.calls_since(since), Models(*self.monitor.ledger.models_since(since)))
        return set(r.calls), {(family, n) for family, _, n in r.own}, dict(r.unknown)


@pytest.fixture
def board(disk, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return Board(disk, tmp_path / "state")


def test_the_board_adds_them_to_the_calls_it_saw(disk, board, tmp_path):
    launcher = disk.claude("s1", NOW - DAY, "cli", [(NOW - 2 * HOUR, "codex exec 'a'")])
    board.used("claude", launcher, NOW - 2 * HOUR, "claude-opus-5-6")
    named = disk.codex("named", NOW - 2 * HOUR + 2)
    seen = disk.codex("seen", NOW - 3 * HOUR)
    nobody = disk.codex("nobody", NOW - 4 * HOUR)
    late = disk.codex("late", NOW - MINUTE / 2)
    disk.codex("doctor", NOW - 2 * HOUR, cwd=str(tmp_path / ".cache" / "rota" / "worktrees" / "fix"))
    board.history.note_calls([("boot:1:1", NOW - 3 * HOUR, "agy", "codex", "conv", seen)])
    assert board.look(0.0) == [("agy", "codex", "conv", seen)]  # the token counts have not been read yet
    expected = [("", "codex", "", nobody), ("agy", "codex", "conv", seen), ("claude", "codex", "s1", named)]
    assert (
        board.look(NOW) == board.look(NOW) == expected
    )  # `late` waits for the next reading, however far off
    assert board.look(NOW + 10 * MINUTE) == sorted([*expected, ("", "codex", "", late)])
    assert board.graph() == ({("agy", "codex", 1), ("claude", "codex", 1)}, set(), {"codex": 2})
    board.history.record([], NOW + 40 * DAY)
    assert board.history.calls_since(0) == [] and board.history.started_sessions() == set()


def test_two_boards_at_the_same_time_find_the_same_callers(disk, board, tmp_path, monkeypatch):
    launcher = disk.claude("s1", NOW - DAY, "cli", [(NOW - 2 * HOUR, "codex exec 'a'; codex exec 'b'")])
    first, second = disk.codex("a", NOW - 2 * HOUR + 2), disk.codex("b", NOW - 2 * HOUR + 3)
    alone, other = Board(disk, tmp_path / "alone"), Board(disk, tmp_path / "state")
    for each in (board, alone):
        each.used("claude", launcher, NOW - 2 * HOUR, "claude-opus-5-6")
    expected = [("claude", "codex", "s1", first), ("claude", "codex", "s1", second)]
    assert alone.look(NOW) == expected
    with alone.history.connect() as db:
        row = db.execute("SELECT * FROM started WHERE callee_session = ?", (first,)).fetchone()
    used, done = board.history.used_commands, []

    def late():  # the other one stores the first session after this one has looked which are known
        if not done:
            done.append(other.history.note_started([row]))
        return used()

    monkeypatch.setattr(board.history, "used_commands", late)
    assert board.look(NOW) == expected and done == [True]


def test_a_second_look_for_a_caller_knows_the_models_of_that_moment(disk, board, tmp_path, monkeypatch):
    """Two sessions gave the same command; that they ran on two families makes the caller unknown."""
    at, command = NOW - 2 * HOUR, "codex exec 'a'"
    one, two = (disk.claude(name, NOW - DAY, "cli", [(at, command)]) for name in ("s1", "s2"))
    called, other = disk.codex("a", at + 2), Board(disk, tmp_path / "state")
    board.used("claude", one, at, "claude-opus-5-6")
    used, done = board.history.used_commands, []

    def late():
        if not done:
            done.append(other.used("claude", two, at, "gemini-4-carbon"))
        return used()

    monkeypatch.setattr(board.history, "used_commands", late)
    assert board.look(NOW) == [("", "codex", "", called)] and len(done) == 1


def test_another_thread_of_the_same_board_counts_as_another_writer(disk, board, monkeypatch):
    at, command = NOW - 2 * HOUR, "codex exec 'a'"
    one, two = (disk.claude(name, NOW - DAY, "cli", [(at, command)]) for name in ("s1", "s2"))
    called = disk.codex("a", at + 2)
    board.used("claude", one, at, "claude-opus-5-6")
    used, done = board.history.used_commands, []

    def late():  # Pulse reads the transcripts, on the same connection
        if not done:
            done.append(board.used("claude", two, at, "gemini-4-carbon"))
        return used()

    monkeypatch.setattr(board.history, "used_commands", late)
    assert board.look(NOW) == [("", "codex", "", called)] and len(done) == 1


def test_a_caller_counts_by_the_family_it_ran_on(disk, board):
    """Antigravity runs Claude and Gemini models. Where sessions of both gave a command, no line is drawn."""
    for name, model in (
        ("conv1", "gemini-4-carbon"),
        ("conv2", "claude-opus-5-6"),
        ("conv3", "gemini-4-neon"),
    ):
        for hours in (4, 2) if name != "conv2" else (4,):
            path = disk.agy(f"{name}-{hours}", NOW, commands=[(NOW - hours * HOUR - 5, "codex exec a")])
            board.used("agy", path, NOW - hours * HOUR - 5, model)
    disk.codex("mixed", NOW - 4 * HOUR)
    disk.codex("alike", NOW - 2 * HOUR)
    board.look(NOW)
    assert board.graph() == ({("agy", "codex", 1)}, set(), {"codex": 1})


def test_a_subagent_of_antigravity_has_its_parents_family_and_its_own_date(disk, board):
    parent = disk.agy("parent", NOW - HOUR)
    board.used("agy", parent, NOW - HOUR, "claude-opus-5-6")
    week = NOW - 7 * DAY + 20 * MINUTE
    began = {
        "child": NOW - HOUR,
        "busy": NOW - 5,  # still at work: the token counts have not been read since
        "first": week + MINUTE,
        "before": week - MINUTE,  # both changed today
    }
    for name, at in began.items():
        board.used("agy", disk.agy(name, NOW, parent="parent", began=at), at, "gemini-4-carbon")
    board.look(NOW - MINUTE, week)
    assert board.graph(week) == ({("claude", "agy", 3)}, set(), {})


def test_a_process_and_its_session_are_one_call(disk, board):
    main, sub = (
        disk.codex("a-main", NOW - HOUR),
        disk.codex("b-sub", NOW - HOUR + 60, source='{"thread_spawn":1}'),
    )
    agent = SimpleNamespace(
        parent=None, provider="claude", sessions=("s1",), pid=1, key="boot:1:1", started=NOW - DAY
    )
    called = SimpleNamespace(
        parent=1, provider="codex", sessions=(main, sub), pid=2, key="boot:2:1", started=NOW - HOUR - 2
    )
    board.history.note_calls(
        new_calls([agent, called], NOW)
    )  # first seen when its subagent was already there
    disk.codex("gone", NOW - 2 * HOUR)  # this one ended before a look could tell its session
    board.history.note_calls([("boot:3:1", NOW - 2 * HOUR - 3, "claude", "codex", "s1", "")])
    board.history.note_calls(
        [("boot:4:1", NOW - 5 * HOUR, "claude", "codex", "s1", "")]
    )  # keeps no transcript
    board.look(NOW)
    assert board.graph() == ({("claude", "codex", 3)}, {("codex", 1)}, {})


def test_a_session_does_not_hide_the_process_of_another_caller(disk, board):
    launcher = disk.claude("s1", NOW - DAY, "cli", [(NOW - HOUR, "codex exec a")])
    board.used("claude", launcher, NOW - HOUR, "claude-opus-5-6")
    board.history.note_calls([("boot:1:1", NOW - HOUR, "agy", "codex", "conv", "")])  # keeps no transcript
    board.history.note_calls([("boot:2:1", NOW - HOUR, "claude", "codex", "s2", "")])  # nor this one
    disk.codex("named", NOW - HOUR + 1)
    board.look(NOW)
    assert board.graph() == ({("agy", "codex", 1), ("claude", "codex", 2)}, set(), {})


def test_a_caller_with_several_threads_is_not_counted_twice(disk, board):
    main = disk.codex("a-main", NOW - DAY, source="cli")
    call = {"type": "function_call", "name": "shell", "arguments": json.dumps({"command": "claude -p a"})}
    record = {"timestamp": iso(NOW - HOUR), "type": "response_item", "payload": call}
    Path(main).write_text(json.dumps(record) + "\n")
    dated(main, NOW)
    board.used("codex", main, NOW - HOUR, "gpt-6.3-astra")
    threads = (main, disk.codex("b-sub", NOW - 2 * HOUR, source="cli"))
    caller = SimpleNamespace(
        parent=None, provider="codex", sessions=threads, pid=1, key="boot:1:1", started=NOW - DAY
    )
    child = SimpleNamespace(
        parent=1, provider="claude", sessions=(), pid=2, key="boot:2:1", started=NOW - HOUR
    )
    board.history.note_calls(new_calls([caller, child], NOW))  # gone before its session was known
    disk.claude("child", NOW - HOUR + 2)
    board.look(NOW)
    assert board.graph() == ({("codex", "claude", 1)}, set(), {})
    assert board.history.calls_since(0) == [("codex", "claude", main, "child")]


def test_every_board_knows_which_commands_are_accounted_for(disk, board, tmp_path):
    launcher = disk.claude("s1", NOW - DAY, "cli", [(NOW - HOUR, "codex exec a")])
    board.used("claude", launcher, NOW - HOUR, "claude-opus-5-6")
    disk.codex("before", NOW - 3 * HOUR)
    open_too = Board(disk, tmp_path / "state")
    open_too.look(NOW)  # it has looked for callers already when the other board finds one
    disk.codex("first", NOW - HOUR + 1)
    board.look(NOW)
    for i, other in enumerate((open_too, board, Board(disk, tmp_path / "state"))):
        disk.codex(f"later{i}", NOW - HOUR + 6 + i)
        other.look(NOW)
    assert board.graph() == ({("claude", "codex", 1)}, set(), {"codex": 4})


def test_models_are_never_older_than_the_reading_that_admits_a_session(disk, board, monkeypatch):
    """The token counts can be read again, in another thread, at any moment."""
    ledger, given = board.monitor.ledger, []
    ledger.read_at = 1.0
    monkeypatch.setattr("rota.system.agents.scan", lambda now: [])
    monkeypatch.setattr(ledger, "models_since", lambda since: setattr(ledger, "read_at", 2.0) or ([], {}))
    monkeypatch.setattr(
        board.monitor,
        "_note_started",
        lambda started, read_at, models, version: given.append(read_at) or True,
    )
    board.monitor.running(NOW)
    assert given == [1.0]


def test_the_calls_seen_stay_when_the_lists_cannot_be_read(disk, board, monkeypatch):
    monkeypatch.setattr("rota.system.agents.scan", lambda now: [])
    monkeypatch.setattr("rota.system.sessions.started", lambda *a: 1 / 0)
    board.history.note_calls([("boot:1:1", NOW - HOUR, "claude", "codex", "s1", "")])
    for later in (0, 120):
        assert board.monitor.running(NOW + later).calls == (("claude", "codex", 1),)


def test_the_panel_says_how_many_calls_have_no_line():
    running = Running(unknown=(("codex", 2), ("claude", 1)))
    assert footnote(running, True) == " 3 more calls, caller unknown "
    assert footnote(Running(unknown=(("codex", 1),)), True) == " 1 more call, caller unknown "
    assert footnote(running, False) == footnote(Running(), True) == footnote(None, True) == ""
