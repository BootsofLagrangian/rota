"""Counts of other machines: the feed, the connection to it, and one panel for all of them."""

import json
import math
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from rota import cli
from rota.domain.running import QUARTER_S, Models, Node, Part, Running, build, by_day, merge, tally
from rota.engine import devices as connections
from rota.engine import feed
from rota.engine.devices import STALE_S, Device, Devices, Said, saved
from rota.engine.monitor import Monitor
from rota.providers.demo import providers
from rota.records.history import History
from rota.records.ledger import Ledger
from rota.system.machine import machine, new_id
from rota.ui import MonitorApp, running_lines
from rota.ui.running_view import footnote, only, summary_lines

NOW = 1_800_000_000.0
LINE = ("claude", "codex")
M1, M2 = "1" * 16, "2" * 16  # two machines
TODAY = date.fromtimestamp(NOW)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """The id of the machine is kept beside the state directory, not in the data directory of a test."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def noon(back):
    """The quarter of an hour at noon, so many days ago."""
    return (
        int(datetime.combine(TODAY - timedelta(back), datetime.min.time()).timestamp() + 12 * 3600)
        // QUARTER_S
    )


def counts(*, codex=10, quarters=None, key="k1", **kw):
    quarters = {int(NOW // QUARTER_S): 4, noon(1): codex - 4} if quarters is None else quarters
    return Running(
        roots=(Node("claude", "web app", True, 2.0, 1, 2, 0.5, (Node("codex", "web app", False, 1.0),)),),
        idle=(("codex", 3),),
        calls=(("claude", "codex", codex),),
        own=(("agy", "gemini-4-carbon", 5),),
        live=frozenset({("claude", "codex")}),
        open=(("claude", 1, 1), ("codex", 0, 4)),
        unknown=(("codex", 2),),
        tally=by_day(quarters, NOW, {LINE: NOW - 60}, ((key, LINE),)),
        spent=(("claude", 2.5), ("codex", 1.0)),
        **kw,
    )


def over_the_wire(running):
    return json.loads(json.dumps(feed.pack(running)))


# ── the feed ──
def test_the_feed_carries_the_counts_over():
    here = counts()
    again = feed.unpack(over_the_wire(here))
    assert again.calls == here.calls and again.own == here.own and again.unknown == here.unknown
    assert again.roots == here.roots and again.open == here.open and again.live == here.live
    assert again.tally.quarters == here.tally.quarters and again.idle == here.idle
    assert again.spent == here.spent
    assert again.made == here.made == 17


def test_an_id_says_nothing_about_the_transcript_it_comes_from():
    home = "/home/somebody/.codex/sessions/2027/01/15/rollout-" + "x" * 80
    here = counts()
    fresh = tuple((home + end, ("claude", "codex")) for end in ("1.jsonl", "2.jsonl"))
    sent = json.dumps(feed.pack(replace(here, tally=replace(here.tally, fresh=fresh))))
    assert "somebody" not in sent and "rollout" not in sent and "/" not in sent.replace("web app", "")
    keys = [key for key, _ in feed.unpack(json.loads(sent)).tally.fresh]
    assert len(set(keys)) == 2 and all(len(key) == 16 for key in keys)
    again = json.dumps(feed.pack(replace(here, tally=replace(here.tally, fresh=fresh))))
    assert again == sent  # the same id every time


KEYS = ["calls", "own", "open", "roots", "live", "quarters", "fresh", "spent", "idle", "unknown", "last"]


@pytest.mark.parametrize("key", KEYS)
def test_a_feed_of_another_shape_is_refused(key):
    data = over_the_wire(counts())
    for wrong in ([["rm -rf", 1, 2, 3, 4, 5, 6, 7, 8]], [[None]], "text", None):
        with pytest.raises((ValueError, TypeError, KeyError)):
            feed.unpack({**data, key: wrong})
    del data[key]
    with pytest.raises(KeyError):
        feed.unpack(data)


def test_numbers_that_cannot_be_are_refused():
    data = over_the_wire(counts())
    node = ["claude", "web", True, 1.0, 1, 0, 0.0, []]
    wrong = [{"calls": [["claude", "codex", n]]} for n in (-1, 1.5, True, "3", 10**12, None)]
    wrong += [{"spent": [["claude", usd]]} for usd in (-1, math.nan, math.inf, 1e9, "1")]
    wrong += [{"quarters": [[q, 1]]} for q in (-1, 2**60, "2027-01-15")]
    wrong += [{"roots": [[*node[:3], math.nan, *node[4:]]]}, {"calls": [["claude", "codex", 1]] * 5000}]
    deep = node
    for _ in range(50):
        deep = [*node[:7], [deep]]
    wrong += [{"roots": [deep]}, {"roots": [[*node[:7], [node] * 1500]] * 2}]
    wrong += [{"open": [["claude", 3, 1]]}, {"roots": [[*node[:2], 1, *node[3:]]]}]
    wrong += [{"own": [["claude", name, 1]]} for name in (None, 5, ["x"])]
    wrong += [{"fresh": [["bad", [caller, "codex"]]]} for caller in ([], {}, 0, None, False)]
    for part in wrong:
        with pytest.raises((ValueError, TypeError)):
            feed.unpack({**data, **part})
    row = ["claude", "claude-opus-5-6", 490_000, 1, 2, 3, 4, 5, 6]
    assert feed.tokens([row]) == [("claude", "claude-opus-5-6", 490_000, 1, 2, 3, 4, 5, 6)]
    assert feed.tokens([[*row[:3], None, *row[4:]]])[0][3] == 0  # the sum of nothing
    for empty in (False, {}, [], ""):
        with pytest.raises(ValueError):
            feed.tokens([[*row[:3], empty, *row[4:]]])
    for bad in ([*row[:3], math.inf, *row[4:]], [*row[:3], -1, *row[4:]], row[:-1], [*row[:2], -5, *row[3:]]):
        with pytest.raises(ValueError):
            feed.tokens([bad])
    with pytest.raises(ValueError):
        feed.tokens([row] * (feed.ROWS_MAX + 1))
    assert feed.tokens([[*row[:2], int(time.time() // 3600) + 48, *row[3:]]]) == []  # its clock is wrong


def test_a_program_the_board_does_not_know_is_refused():
    data = over_the_wire(counts())
    assert feed.unpack(data)
    for wrong in (
        {"calls": [["grok", "codex", 1]]},
        {"own": [["grok", "m", 1]]},
        {"live": [["claude", "grok"]]},
    ):
        with pytest.raises(ValueError):
            feed.unpack({**data, **wrong})
    with pytest.raises(ValueError):
        feed.tokens([["grok", "m", 1, 0, 0, 0, 0, 0, 0]])


def test_text_from_another_machine_cannot_move_the_cursor():
    data = over_the_wire(replace(counts(), roots=(Node("claude", "a\x1b[2Jb\n" + "x" * 500, True, 1.0),)))
    (root,) = feed.unpack(data).roots
    assert "\x1b" not in root.place and "\n" not in root.place and len(root.place) == 80


# ── all devices in one panel ──
def test_devices_add_up():
    dev = counts(codex=100, quarters={int(NOW // QUARTER_S): 60, noon(3): 40})
    both = merge(counts(), [("dev", dev, "")], NOW)
    assert both.calls == (("claude", "codex", 110),) and both.unknown == (("codex", 4),)
    assert both.made == 124 == sum(part.made for part in both.parts)
    assert (both.working, both.total) == (2, 10) and dict(both.idle) == {"codex": 6}
    assert (both.tally.today, both.tally.best) == (64, 40)
    assert datetime.fromtimestamp(both.tally.best_day).date() == TODAY - timedelta(3)
    assert {key for key, _ in both.tally.fresh} == {
        "k1",
        "dev:k1",
    }  # the same id on two machines is two calls
    assert sorted(n.place for n in both.roots) == ["dev:web app", "web app"]
    assert [part.name for part in both.parts] == ["here", "dev"]


def test_a_device_that_is_silent_keeps_its_calls_but_runs_nothing():
    both = merge(counts(), [("dev", counts(codex=100), "12m ago"), ("mac", None, "cannot connect")], NOW)
    assert both.calls == (("claude", "codex", 110),)
    assert (both.working, both.total) == (1, 5) and len(both.roots) == 1
    assert dict(both.spent) == {"claude": 2.5, "codex": 1.0} and dict(both.idle) == {"codex": 3}
    text = [line.plain.split() for line in summary_lines(both, 100)]
    assert text[0][:7] == ["here", "17", "calls", "●", "Claude", "1", "$2.5"]
    assert text[1] == "dev 107 calls 12m ago".split() and text[2] == "mac 0 calls cannot connect".split()


def test_the_panel_shows_a_row_for_each_device_and_their_shares():
    both = merge(counts(), [("dev", counts(codex=100), "")], NOW)
    lines = running_lines(both, 114, 16)
    assert any("+8 today" in line.plain for line in lines)
    assert all(line.cell_len <= 114 for line in lines) and len(lines) <= 16
    assert [line.plain.split()[:3] for line in lines[:2]] == [
        ["here", "17", "calls"],
        ["dev", "107", "calls"],
    ]
    assert only(both, "all") is both and "caller unknown" in footnote(both, True)
    made_by = (("claude", 10), ("codex", 12), ("agy", 5))
    assert merge(counts(), [], NOW).parts == (Part("here", counts().open, counts().spent, 17, made_by),)


def test_a_long_name_leaves_room_for_the_counts():
    names = ["me@a-very-long-host.example.test", "dev"]
    both = merge(counts(), [(name, counts(codex=100), "") for name in names], NOW)
    rows = [row.plain for row in summary_lines(both, 60)]
    assert all("calls  ● Claude 1 $2.5" in row for row in rows) and rows[1].startswith("me@a-very-lon…  107")
    assert len({row.index(" calls") for row in rows}) == 1


def test_a_filter_leaves_the_same_calls_in_the_rows_as_in_the_graph():
    dev = replace(counts(codex=100), own=(("claude", "claude-opus-5-6", 7), ("agy", "gemini-4-carbon", 5)))
    both = merge(counts(), [("dev", dev, "")], NOW)
    for family, made in (("claude", 117), ("codex", 114), ("agy", 10)):
        one = only(both, family)
        assert one.made == made == sum(part.made for part in one.parts)
        names = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
        others = [name for f, name in names.items() if f != family]
        assert not any(name in line.plain for line in summary_lines(one, 114) for name in others)
    alone = only(counts(), "claude")  # its tree also holds a Codex, whose money is not Claude's
    assert alone.spent == (("claude", 2.5),) and "Codex" not in summary_lines(alone, 100)[0].plain


def test_a_low_or_narrow_panel_still_says_who_works_and_what_was_called():
    both = merge(counts(), [("dev", counts(codex=100), "12m ago")], NOW)
    one_family = replace(both, calls=(), own=(("agy", "gemini-4-carbon", 10),))
    no_caller = replace(both, calls=(), own=())
    for running, width, height in (
        (both, 40, 12),
        (both, 114, 6),
        (one_family, 114, 20),
        (no_caller, 114, 20),
    ):
        text = [line.plain for line in running_lines(running, width, height)]
        assert len(text) <= height and text[0].startswith("here   17 calls  ● Claude 1"), text
        assert text[1].split() == "dev 107 calls 12m ago".split()
    for width, height in ((114, 6), (114, 7), (114, 10), (80, 9), (54, 15), (54, 20)):
        text = [line.plain for line in running_lines(both, width, height)]
        total = any("124 calls · 7 days" in line or "calls in 7 days" in line for line in text)
        assert total and any("+8 today" in line for line in text), (width, height, text)
        assert "today" not in text[0] + text[1]  # not in the row of one device
        alone = [line.plain for line in running_lines(counts(), width, height)]
        assert any("+4 today" in line for line in alone), (width, height, alone)


def test_no_panel_loses_a_count():
    dev = replace(
        counts(codex=1000, quarters={int(NOW // QUARTER_S): 230}), own=(("claude", "claude-opus-5-6", 120),)
    )
    dev = replace(dev, calls=(*dev.calls, ("agy", "codex", 44), ("claude", "agy", 77)))
    here = replace(counts(), own=(("claude", "claude-opus-5-6", 5), ("codex", "gpt-6.3-astra", 1234)))
    both = merge(here, [("dev", dev, "")], NOW)
    for width in (*range(40, 60), 66, 80, 98, 114, 150):
        for height in range(3, 24):
            rows = running_lines(both, width, height)
            text = "\n".join(row.plain for row in rows)
            assert len(rows) <= height and all(row.cell_len <= width for row in rows)
            assert rows == running_lines(both, width, len(rows)), (
                width,
                height,
            )  # the board measures, then draws
            if "▼" not in text:  # no graph, but a single row for all calls, which can end early
                continue
            assert "+234 today" in text and "calls" in text.split("\n", 2)[2], (width, height, text)
            assert re.search(r"↻ .*125\b", text), (width, height, text)


def test_every_family_keeps_its_own_calls_in_the_graph():
    calls = (("codex", "claude", 7), ("codex", "agy", 9))
    own = (
        ("claude", "claude-opus-5-6", 112),
        ("agy", "gemini-4-carbon", 100),
        ("agy", "gemini-4-helium", 35),
    )
    three = Running(calls=calls, own=own, tally=by_day({int(NOW // QUARTER_S): 40}, NOW))
    one = Running(own=(("agy", "gemini-4-carbon", 1234),), tally=by_day({int(NOW // QUARTER_S): 234}, NOW))
    graphs = 0
    for width in (*range(46, 70), 90, 114):
        for height in range(3, 20):
            text = "\n".join(row.plain for row in running_lines(three, width, height))
            graphs += "▼" in text
            # A single row for all calls can end early, and says so.
            assert "…" in text or (re.search(r"\b112\b", text) and re.search(r"\b(135|100)\b", text)), text
            text = "\n".join(row.plain for row in running_lines(one, width, height))
            assert re.search(r"↻ .*1234", text), (width, height, text)
    assert graphs > 300


def test_large_counts_between_the_lower_nodes_stay_whole():
    calls = (
        ("codex", "claude", 5001),
        ("codex", "agy", 5002),
        ("claude", "agy", 1001),
        ("agy", "claude", 1002),
    )
    own = (("claude", "claude-opus-5-6", 1234), ("agy", "gemini-4-carbon", 1235))
    running, graphs = Running(calls=calls, own=own), 0
    for width in range(46, 90):
        for height in range(5, 18):
            text = "\n".join(row.plain for row in running_lines(running, width, height))
            if "…" not in text:
                graphs += 1
                assert all(re.search(rf"(?<!\d){n}(?!\d)", text) for *_, n in (*calls, *own)), (
                    width,
                    height,
                    text,
                )
    assert graphs > 400


def test_the_name_of_a_model_takes_the_cells_it_was_given():
    own = (
        ("claude", "claude-모델模型-" + "가" * 20, 5),
        ("codex", "gpt-6.3-astra", 7),
        ("agy", "제미나이", 9),
    )
    running = replace(counts(), own=own)
    for width in (46, 48, 60, 114):
        for height in (3, 7, 9, 16):
            rows = running_lines(running, width, height)
            assert all(row.cell_len <= width for row in rows), (width, height)


def test_active_agents_and_devices_are_not_cut_for_a_count():
    active = tuple((family, 2, 2) for family in ("claude", "codex", "agy"))
    here = replace(counts(), open=active, spent=(("claude", 4.0), ("codex", 3.0), ("agy", 2.0)))
    for width in (46, 50, 54, 60, 66, 80):
        for height in (6, 7, 9, 12, 16):
            text = [row.plain for row in running_lines(here, width, height)]
            assert "● Claude 2" in text[0] and "● Codex 2" in text[0] and "● Antigravity 2" in text[0], text
            assert ("$2.0" in text[0]) == (width >= 54), text  # the money goes before an agent does
            assert ("$9.0 spent" in text[0]) == (width == 50), text  # and then that of all together
            assert any("+4 today" in row for row in text), (width, height, text)
    paid = (("claude", 900.0), ("agy", 80.5), ("codex", 7.0))  # two of them by sessions that have ended
    one = merge(counts(), [("dev", replace(counts(), open=(("codex", 1, 1),), spent=paid), "")], NOW)
    none = merge(counts(), [("mac", replace(counts(), open=(), idle=(), spent=paid), "")], NOW)
    for width in range(40, 100):
        assert "● Codex 1" in summary_lines(one, width)[1].plain, width
        assert "$" in summary_lines(none, width)[1].plain, width
    many = merge(counts(), [(f"d{n}", counts(codex=100), "") for n in range(3)], NOW)
    for height, rest in (
        (1, "4 devices  338 calls  4 working"),
        (2, "+3 devices  321"),
        (3, "+2 devices  214"),
    ):
        rows = [row.plain for row in running_lines(many, 114, height)]
        assert len(rows) == height and rows[-1].startswith(rest)
    assert running_lines(many, 114, 4)[3].plain.startswith("d2")


def test_a_panel_is_drawn_as_it_was_measured():
    quiet = Running(own=(("agy", "gemini-4-carbon", 5),), open=(("agy", 0, 1),), idle=(("agy", 1),))
    quiet = replace(
        quiet, spent=(("claude", 2.0), ("codex", 1.0)), tally=by_day({int(NOW // QUARTER_S): 3}, NOW)
    )
    busy = counts()
    one = replace(quiet, roots=(Node("agy", "x", False, 15.0),), spent=(("agy", 15.0), ("codex", 2.1)))
    for running in (
        quiet,
        one,
        busy,
        replace(busy, calls=()),
        replace(busy, own=()),
        replace(quiet, open=(), idle=()),
    ):
        for width in (30, 46, 54, 80, 114):
            for height in range(3, 20):
                rows = [row.plain for row in running_lines(running, width, height)]
                again = [row.plain for row in running_lines(running, width, len(rows))]
                assert rows == again and len(rows) <= height, (width, height)
                assert any("7 days" in row for row in rows), (width, height, rows)
    text = "\n".join(row.plain for row in running_lines(quiet, 54, 15))
    assert "Claude $2.0" in text and "Codex $1.0" in text and "+3 today" in text
    # One session is open and another of the same CLI has ended; the tree is a single row.
    one = replace(quiet, roots=(Node("claude", "web", False, 1.0),), spent=(("claude", 10.0),))
    for calls in ((), one.own):
        text = [row.plain for row in running_lines(replace(one, own=calls), 54, 15)]
        assert (
            "Claude" in text[0] and "$10" in text[0] and any("web" in row and "$1.0" in row for row in text)
        )


# ── time zones ──
@pytest.fixture
def zone():
    def into(name):
        os.environ["TZ"] = name
        time.tzset()

    before = os.environ.get("TZ")
    yield into
    os.environ.pop("TZ") if before is None else os.environ.update(TZ=before)
    time.tzset()


def test_a_call_counts_on_the_day_of_the_reader(zone):
    now = datetime.fromisoformat("2026-12-31T19:00:00+00:00").timestamp()
    calls = [(now - 60, "claude", "codex", "", "", "a"), (now - 5 * 3600, "claude", "codex", "", "", "b")]
    zone("Asia/Seoul")  # there it is already January 1st, 04:00
    there = replace(counts(), tally=tally(calls, Models(), now))
    assert (there.tally.today, there.tally.best) == (1, 1)
    zone("UTC")
    dev = feed.unpack(over_the_wire(there))
    both = merge(Running(), [("dev", dev, "")], now)
    assert (both.tally.today, both.tally.best) == (2, 0)
    much_later = merge(Running(), [("dev", dev, "9d ago")], now + 9 * 86400)
    assert much_later.tally.today == much_later.tally.best == 0  # those days are not of this week any more


def test_a_quarter_of_an_hour_never_spans_two_days(zone):
    for name in ("Asia/Kathmandu", "Asia/Kolkata", "America/St_Johns", "Pacific/Chatham"):
        zone(name)
        midnight = datetime(2027, 1, 14).timestamp()
        assert midnight % QUARTER_S == 0, name


def test_the_feed_sends_a_month_of_tokens_for_every_time_zone(tmp_path):
    monitor, said, stop = Monitor({}, tmp_path, ledger=False, aftercare=False), [], threading.Event()
    now = time.time()
    with monitor.history.connect() as db:
        for days in (0, 31, 60):
            row = (
                "agy" if days else "claude",
                "claude-opus-5-6",
                int((now - days * 86400) // 3600),
                f"/x/{days}.jsonl",
                1,
                0,
                0,
                0,
                1,
            )
            db.execute("INSERT INTO token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    feed.serve(monitor, lambda line: (said.append(json.loads(line)), stop.set()), stop)
    assert len(said[0]["tokens"]) == 2 and "running" in said[0]
    hours = [row[2] for row in said[0]["tokens"]]
    assert hours == sorted(hours)  # the oldest give way when there are too many


# ── connections ──
SAY = """import sys, time
for line in {lines!r}:
    print(line, flush=True)
{then}"""


def speaker(lines, then="sys.stdin.read()"):
    return [sys.executable, "-c", SAY.format(lines=lines, then=then)]


ROW = ["claude", "claude-opus-5-6", 490_000, 1, 2, 3, 4, 5, 6]


def says(running, number=1, who=M1, generation=1, **more):
    line = {"v": 1, "who": who, "at": [generation, number], "running": feed.pack(running)}
    return json.dumps({**line, **more})


def told(codex=100, tokens=(ROW,), number=1, who=M1, generation=1):
    return [json.dumps({"v": 1}), says(counts(codex=codex), number, who, generation, tokens=[*tokens])]


def register(history, name, codex=5, who=M1, number=0, before=""):
    said = Said(counts(codex=codex), (tuple(ROW),), at=NOW, place=number)
    return history.register_device(name, who, saved(said), before)


def remembered(history, name="dev"):
    return Devices(history).remembered(name, *history.devices()[name]).said


def until(test, seconds=10):
    end = time.time() + seconds
    while not test():
        assert time.time() < end
        time.sleep(0.01)


@pytest.fixture
def board(tmp_path):
    """Makes boards that share one history, and ends them."""
    made = []

    def make(command, *names):
        history = History(tmp_path)
        for name in names:
            register(history, name)
        made.append(Devices(history, command))
        made[-1].start()
        return made[-1]

    yield make
    for devices in made:
        devices.stop()


def test_a_board_reads_a_device_and_remembers_it(board):
    devices = board(lambda name: speaker([*told(), says(counts(codex=101), 2)]), "dev")
    dev = devices.known["dev"]
    assert dev.said.running.made == 12 and dev.said.connection == 0  # what was remembered
    until(lambda: dev.heard == 2)
    assert dev.now(time.time())[1] == "" and devices.tokens()[0][:3] == ("claude", "claude-opus-5-6", 490_000)
    assert devices.merged(counts(), time.time()).made == 17 + 108
    (process,) = devices._open
    devices.stop()
    assert process.returncode is not None and not devices._open  # no connection stays behind
    later = board(lambda name: speaker([]))  # a new board, before anything is said
    assert later.known["dev"].said.running.made == 108  # also what came after the last tokens
    assert later.tokens() == devices.tokens()
    assert later.known["dev"].now(dev.said.at + 3 * 3600)[1] == "3h ago"
    assert not later.known["dev"].said.running.tally.fresh  # what the board before it announced


@pytest.mark.parametrize(
    "lines, then, why",
    [
        ([], "sys.exit(255)", "cannot connect"),
        ([], "sys.stderr.write('Permission denied (publickey)'); sys.exit(255)", "ssh refused the login"),
        ([], "sys.stderr.write('sh: rota: not found'); sys.exit(127)", "no rota there"),
        ([], "sys.stderr.write(\"invalid choice: 'feed'\"); sys.exit(2)", "needs a newer rota"),
        ([], "print('{\"v\": 1', end='', flush=True); sys.exit(1)", "feed ended"),
        (['{"v": 2}'], "time.sleep(9)", "needs the same rota"),
        (["Welcome to dev"], "time.sleep(9)", "sent something else"),
        (['{"v": 1, "running": {}}'], "time.sleep(9)", "sent something else"),
        ([says(counts())], "time.sleep(9)", "sent something else"),  # the first counts without tokens
        ([told(who=M2)[1]], "time.sleep(9)", "another machine"),
        ([told(who="")[1]], "time.sleep(9)", "sent something else"),
        (["[" * 40_000], "time.sleep(9)", "sent something else"),
        (['{"v": 1, "x": "' + "x" * 60_000 + '"}'], "time.sleep(3)", "sent something else"),
    ],
)
def test_a_device_that_does_not_answer_says_why(tmp_path, monkeypatch, lines, then, why):
    monkeypatch.setattr(connections, "LINE_MAX", 50_000)
    devices = Devices(History(tmp_path), lambda name: speaker(lines, then))
    device = Device("dev", who=M1)
    assert devices._listen(device, threading.Event()) == why
    device.trouble = why
    assert device.now(NOW) == (None, why) and device.said is None


@pytest.mark.parametrize(
    "then",
    [
        "time.sleep(60)",
        "print('{', end='', flush=True); time.sleep(60)",
        "[(print('{\"v\": 1}', flush=True), time.sleep(0.05)) for _ in range(999)]",  # no counts any more
    ],
)
def test_a_connection_on_which_nothing_comes_any_more_is_made_again(board, monkeypatch, then):
    monkeypatch.setattr(connections, "STALE_S", 0.5)
    monkeypatch.setattr(connections, "RETRY_S", (0.05,))
    asked = []
    board(lambda name: asked.append(name) or speaker(told(), then), "dev")
    until(lambda: len(asked) >= 2)


def test_a_flood_of_errors_does_not_stop_the_counts(board):
    flood = "sys.stderr.write('e' * 1_000_000); sys.stderr.flush(); print({!r}, flush=True); sys.stdin.read()"
    devices = board(lambda name: speaker([], flood.format(told()[1])), "dev")
    until(lambda: devices.known["dev"].heard)


def test_the_end_of_a_board_is_the_end_of_a_process_that_ignores_it(board):
    stubborn = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); print({!r}, flush=True); time.sleep(60)"
    devices = board(lambda name: speaker([], stubborn.format(told()[1])), "dev")
    until(lambda: devices.known["dev"].heard)
    (process,), began = devices._open, time.time()
    devices.stop()
    assert process.returncode == -signal.SIGKILL and time.time() - began < 4


def test_a_helper_that_keeps_the_pipes_holds_nothing_up(board, tmp_path, monkeypatch):
    """ssh can leave a process behind that shares its output, for a connection that others use too."""
    monkeypatch.setattr(connections, "STALE_S", 0.6)
    monkeypatch.setattr(connections, "RETRY_S", (0.05,))
    asked = []
    helper = (
        "import subprocess; p = subprocess.Popen(['sleep', '20']); open({!r}, 'a').write(str(p.pid) + ' '); "
    )
    helper = helper.format(str(tmp_path / "helpers")) + "print({!r}, flush=True); time.sleep(20)"
    try:
        devices = board(lambda name: asked.append(name) or speaker([], helper.format(told()[1])), "dev")
        until(lambda: len(asked) >= 2 and devices.known["dev"].heard)  # silent for too long: made again
        ((_, worker),), began = devices._left.values(), time.time()
        devices.stop()
        assert not worker.is_alive() and time.time() - began < 3
    finally:
        for pid in (tmp_path / "helpers").read_text().split():
            os.kill(int(pid), signal.SIGKILL)


def test_a_board_follows_the_registry(board, monkeypatch):
    monkeypatch.setattr(connections, "REGISTRY_S", 0.1)
    devices = board(lambda name: speaker(told()), "dev")
    until(lambda: devices.known["dev"].heard)
    (process,), old = devices._open, devices.known["dev"]
    devices.history.remove_device("dev")
    until(lambda: process.poll() is not None and not devices.known and not devices._open, 15)
    assert not devices and devices.tokens() == [] and devices.history.devices() == {}
    devices._remember(old, True)  # said in the last moment
    assert devices.history.devices() == {}
    register(devices.history, "mac")
    until(lambda: devices.known and devices.known["mac"].heard, 15)


def test_an_open_board_knows_within_ten_seconds():
    from rota.ui import app

    assert connections.REGISTRY_S + app.AGENT_SCAN_S <= 9  # and it still has to be drawn


@pytest.mark.parametrize("who", [M1, M2])  # the same machine again, or another one under its name
def test_a_device_registered_again_at_once_is_a_new_one(board, monkeypatch, who):
    monkeypatch.setattr(connections, "REGISTRY_S", 0.1)
    monkeypatch.setattr(connections, "RETRY_S", (0.1,))
    answers = [told()]
    devices = board(lambda name: speaker(answers[-1]), "dev")
    until(lambda: devices.known["dev"].heard)
    old, (process,) = devices.known["dev"], devices._open
    answers.append(told(200, who=who))
    if who == M1:
        devices.history.remove_device("dev")  # and added again between two looks at the registry
        register(devices.history, "dev")
    else:
        assert register(devices.history, "dev", who=M2, before=old.added) == ""
    until(lambda: devices.known["dev"].heard and devices.known["dev"].said.running.made == 207)
    until(lambda: remembered(devices.history).running.made == 207)
    devices._remember(
        replace(old, said=replace(old.said, place=99 << 41)), True
    )  # what the old one still had
    until(lambda: process.poll() is not None)
    assert remembered(devices.history).running.made == 207


def test_a_first_reading_that_never_ends_is_given_up(board, tmp_path, monkeypatch):
    monkeypatch.setattr(connections, "STALE_S", 0.3)
    monkeypatch.setattr(feed, "INDEX_S", 0.6)
    alive = "[(print('{\"v\": 1}', flush=True), time.sleep(0.05)) for _ in range(999)]"
    began = time.time()
    device = Devices(History(tmp_path), lambda name: speaker([], alive)).ask("dev")
    assert not device.heard and device.trouble == "feed ended" and 0.8 < time.time() - began < 8
    assert not [t for t in threading.enumerate() if t.name == "devices"]


def test_a_removed_device_is_not_asked_again(board, monkeypatch):
    monkeypatch.setattr(connections, "RETRY_S", (0.3,))
    monkeypatch.setattr(connections, "REGISTRY_S", 1.5)  # looks later than the next connection would be made
    asked = []
    devices = board(lambda name: asked.append(time.time()) or speaker(told(), "pass"), "dev")
    until(lambda: devices.known["dev"].heard and not devices._open)
    devices.history.remove_device("dev")
    before = len(asked)
    time.sleep(0.8)
    assert len(asked) == before and devices.known
    register(devices.history, "dev")  # again, before the board noticed that it was gone
    until(lambda: len(asked) > before)


def test_a_snapshot_is_of_one_moment():
    device = Device("dev")
    first, whole = told()
    assert (
        device.take(first.encode(), NOW) is None and not device.heard
    )  # it only shows that somebody is there
    with pytest.raises(KeyError):  # half of an answer
        device.take(says(counts()).encode(), NOW)
    assert device.said is None and device.take(whole.encode(), NOW) and device.heard == 1
    assert device.take(says(counts(codex=5), 2).encode(), NOW + 5) is False
    assert device.said.running.made == 12 and device.said.tokens == (tuple(ROW),)
    for wrong in ({"tokens": [["claude"]]}, {"at": [1]}, {"at": [1, -1]}, {"at": [1, 2**40]}, {"who": M2}):
        with pytest.raises(ValueError):  # a wrong part of a message changes nothing
            device.take(says(counts(), **wrong).encode(), NOW + 9)
    assert device.said.running.made == 12 and device.said.at == NOW + 5


def test_the_order_of_snapshots_is_theirs_and_not_that_of_a_clock(tmp_path):
    histories = [History(tmp_path), History(tmp_path)]
    register(histories[0], "dev")
    registration = histories[0].devices()["dev"]

    def hears(history, made, number, generation=1, whole=True):
        device = Device("dev", *registration)
        device.take(
            told(made - 7, [[*ROW[:3], made, *ROW[4:]]], number, generation=generation)[1].encode(), NOW
        )
        Devices(history)._remember(device, whole)
        kept = remembered(histories[0])
        return kept.running.made, kept.tokens[0][3]

    assert hears(histories[0], 18, 5) == (18, 18)
    assert hears(histories[1], 17, 4) == (18, 18)  # taken before, on its way for long
    assert hears(histories[1], 19, 6, whole=False) == (19, 18)  # counts alone
    assert hears(histories[0], 16, 5) == (19, 18)
    assert hears(histories[0], 20, 1, generation=2) == (
        20,
        20,
    )  # that machine lost its history and began anew
    for whole in (True, False):  # what a connection to the old one still had
        assert hears(histories[1], 21, 7, whole=whole) == (20, 20)


def test_a_machine_keeps_its_name_and_counts_its_histories(tmp_path, monkeypatch):
    first, second = new_id(), new_id()
    name, one = machine(first)
    assert machine(first) == machine() == (name, one) and len(name) == 16
    assert machine(second) == (name, one + 1) and machine(first) == (
        name,
        one + 2,
    )  # put back: later than both
    file = tmp_path / "state" / "rota-machine"
    for broken in ("", "nonsense", f"{name} /home/somebody"):
        file.write_text(broken)
        mended = machine(first)
        assert mended == machine(first) == machine() and len(mended[0]) == 16 and mended[0] != name
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "elsewhere"))
    found, start = [], threading.Barrier(6)
    both = [threading.Thread(target=lambda: (start.wait(), found.append(machine(first)))) for _ in range(6)]
    for each in both:
        each.start()
    for each in both:
        each.join()
    assert len(set(found)) == 1  # all at the same moment, one name


def test_counts_that_a_busy_history_did_not_take_are_saved_later(board, monkeypatch):
    monkeypatch.setattr(connections, "REGISTRY_S", 0.2)
    devices = board(lambda name: speaker([*told(), says(counts(codex=101), 2)], "time.sleep(0.5)"), "dev")
    remember, busy = History.remember_device, [True]

    def locked(self, *args):
        if busy:
            raise sqlite3.OperationalError("database is locked")
        return remember(self, *args)

    monkeypatch.setattr(History, "remember_device", locked)
    until(lambda: devices.known["dev"].heard == 2 and not devices._open)  # the connection is gone
    assert devices._unsaved and remembered(devices.history).running.made == 12
    busy.clear()
    until(lambda: not devices._unsaved)
    kept = remembered(devices.history)
    assert kept.running.made == 108 and kept.tokens == (tuple(ROW),)


def test_what_is_saved_later_keeps_its_place(tmp_path, monkeypatch):
    histories = [History(tmp_path), History(tmp_path)]
    register(histories[0], "dev")
    slow, fast = (Devices(history) for history in histories)
    device, other = (Device("dev", *histories[0].devices()["dev"]) for _ in range(2))

    def tokens(n):
        return [[*ROW[:3], n, *ROW[4:]]]

    remember = History.remember_device
    monkeypatch.setattr(
        History, "remember_device", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("locked"))
    )
    device.take(told(24, tokens(31), 3)[1].encode(), NOW)
    slow._remember(device, True)
    monkeypatch.setattr(History, "remember_device", remember)
    other.take(told(34, tokens(41), 4)[1].encode(), NOW)
    fast._remember(other, True)
    device.take(says(counts(codex=35), 5).encode(), NOW)  # calls alone, with the tokens of before
    slow._remember(device, False)
    kept = remembered(histories[0])
    assert (kept.running.made, kept.tokens[0][3]) == (42, 41) and not slow._unsaved


def test_the_end_of_a_board_saves_what_is_left(tmp_path, monkeypatch):
    history = History(tmp_path)
    register(history, "dev")
    devices = Devices(history)
    device = Device("dev", *history.devices()["dev"])
    device.take(told(25)[1].encode(), NOW)
    remember, waits = History.remember_device, threading.Event()
    monkeypatch.setattr(
        History, "remember_device", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("locked"))
    )
    devices._remember(device, True)
    monkeypatch.setattr(History, "remember_device", remember)
    devices.stop()
    assert remembered(history).running.made == 32 and not devices._unsaved
    monkeypatch.setattr(
        History, "remember_device", lambda *a: waits.wait(20)
    )  # still busy: no reason to wait
    devices._unsaved["dev", "x"], began = {}, time.time()
    devices.stop()
    assert time.time() - began < 3
    waits.set()


def test_a_history_that_was_put_back_goes_on(rota):
    first, second = new_id(), new_id()
    rota.says["dev"] = told(10, number=50, generation=machine(first)[1]), ""
    assert rota("add", "dev")[0] == 0
    for history, number, made in ((second, 1, 2), (first, 51, 13), (first, 52, 14)):
        rota.says["dev"] = told(made + 3, number=number, generation=machine(history)[1]), ""
        assert rota("add", "dev")[0] == 0
        assert remembered(rota.history).running.made == made + 10


def test_reading_leaves_no_thread_behind(board):
    before = set(threading.enumerate())
    devices = board(lambda name: speaker(told()), "dev")
    until(lambda: devices.known["dev"].heard)
    devices.stop()
    until(lambda: not {t for t in set(threading.enumerate()) - before if t.is_alive()}, 5)


def test_one_machine_is_registered_once(tmp_path):
    histories = [History(tmp_path) for _ in range(6)]
    start, answers = threading.Barrier(6), {}

    def add(i):
        start.wait()
        answers[i] = register(histories[i], f"name{i}")

    adders = [threading.Thread(target=add, args=(i,)) for i in range(6)]
    for adder in adders:
        adder.start()
    for adder in adders:
        adder.join()
    (name,) = histories[0].devices()
    assert sorted(answers.values()) == ["", *[f"is the same machine as {name}"] * 5]
    for i in range(3):
        assert (
            register(histories[0], f"other{i}", who=f"{i + 5:016x}") == ""
        )  # others at the same time are all kept
    assert len(histories[0].devices()) == 4


def test_only_calls_made_while_connected_are_news():
    device = Device("dev")

    def news(*keys, at=NOW):
        here = counts()
        fresh = tuple((key, ("claude", "codex")) for key in keys)
        line = says(replace(here, tally=replace(here.tally, fresh=fresh)), tokens=[])
        device.take(line.encode(), at)
        return len(device.said.running.tally.fresh)

    assert news("a", "b") == 0  # made before this board knew the device
    assert (
        news("c") == 1 and news() == 1 and news("d", at=NOW + 60) == 2
    )  # each is told once, and stays a while
    assert news(at=NOW + 15 * 60) == 1
    device.heard = 0  # a new connection
    assert news("e", at=NOW + 15 * 60) == 1 and news("f", at=NOW + 15 * 60) == 2


def test_a_device_cannot_fill_the_memory_with_new_calls():
    device = Device("dev")
    device.take(told()[1].encode(), NOW)
    for n in range(5):
        fresh = [[f"{n}-{i}", LINE] for i in range(feed.LIST_MAX)]
        line = json.loads(says(counts()))
        line["running"]["fresh"] = fresh
        device.take(json.dumps(line).encode(), NOW + n)
    kept = device.said.running.tally.fresh
    assert len(kept) == feed.LIST_MAX and kept[-1][0] == f"4-{feed.LIST_MAX - 1}"


def test_a_device_that_stops_talking_gets_an_age_and_its_week_ends():
    here = replace(counts(), tally=by_day({}, NOW, {LINE: NOW - 23 * 3600, ("agy", "codex"): NOW}))
    device = Device("dev", said=Said(here, at=NOW, connection=1), trouble="")
    assert device.now(NOW + STALE_S - 1) == (here, "") and device.now(NOW + STALE_S)[1] == "1m ago"
    assert device.now(NOW - 5) == (here, "")  # this clock was set back
    device.trouble = "cannot connect"
    assert device.now(NOW + 5) == (here, "0m ago")
    device.trouble = "another machine"  # this one does not end by itself
    assert device.now(NOW + 5) == (here, "0m ago · another machine")

    def lanes(now):
        return merge(Running(), [("dev", *device.now(now))], now).tally.recent

    assert lanes(NOW) == {LINE, ("agy", "codex")} and lanes(NOW + 2 * 3600) == {("agy", "codex")}
    assert not lanes(NOW + 25 * 3600)  # each fades a day after its own last call
    week = NOW + 7 * 86400
    assert device.now(week - 1)[0].made == 17 and device.now(week)[0] is None
    both = merge(counts(), [("dev", *device.now(week))], week)
    assert both.made == 17 and "0 calls  7d ago" in summary_lines(both, 80)[1].plain


def test_what_a_device_said_is_seen_whole_or_not_at_all():
    seen = []

    class Watched(Device):
        def __setattr__(self, name, value):
            super().__setattr__(name, value)
            seen.append((name, self.__dict__.get("said")))

    device = Watched("dev")
    for n in (5, 6):
        device.take(told(n, [[*ROW[:3], n, *ROW[4:]]])[1].encode(), NOW)
    states = {(x.connection, x.running.made, x.tokens[0][3]) for _, x in seen if x is not None}
    assert states == {(1, 12, 5), (1, 13, 6)}  # never the calls of one with the tokens of another


def test_a_board_opens_while_the_history_is_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(connections, "REGISTRY_S", 0.1)
    history, devices, asked = History(tmp_path), History.devices, []
    register(history, "dev")

    def busy(self):
        asked.append(1)
        if len(asked) == 1:
            raise sqlite3.OperationalError("database is locked")
        return devices(self)

    monkeypatch.setattr(History, "devices", busy)
    opened = Devices(history, lambda name: speaker(told()))
    try:
        opened.start()
        assert not opened
        until(lambda: opened.known and opened.known["dev"].heard, 15)
    finally:
        opened.stop()


# ── the other end ──
class Clock:
    """Stands in for the module `time` of the feed: both clocks, and what a wait does to them."""

    def __init__(self, monkeypatch):
        self.wall, self.steady = NOW, 50.0
        monkeypatch.setattr(feed, "time", self)

    def time(self):
        return self.wall

    def monotonic(self):
        return self.steady

    def passes(self, seconds):
        self.wall, self.steady = self.wall + seconds, self.steady + seconds


def test_the_feed_speaks_at_once_then_only_of_changes_and_ends(tmp_path, monkeypatch):
    monitor, said, stop = Monitor({}, tmp_path, ledger=False, aftercare=False), [], threading.Event()
    clock, looks, tidied = Clock(monkeypatch), [], []
    monkeypatch.setattr(
        feed.threading, "Thread", lambda **kw: threading.Event()
    )  # no signs of life meanwhile
    monkeypatch.setattr(threading.Event, "start", lambda self: None, raising=False)
    monkeypatch.setattr(monitor.history, "forget_old_calls", tidied.append)

    def running(at, alone):
        looks.append(at)
        return counts(codex=10 + (len(looks) > 3))

    def wait(seconds):
        clock.passes(seconds)
        if len(looks) == 10:
            clock.wall -= 300  # somebody sets the clock right
        if len(looks) >= 15:
            stop.set()

    monkeypatch.setattr(monitor, "running", running)
    monkeypatch.setattr(stop, "wait", wait)
    feed.serve(monitor, lambda line: said.append((clock.steady - 50, json.loads(line))), stop)
    assert [(at, *sorted(line.keys() - {"v", "who", "at"})) for at, line in said] == [
        (0.0, "running", "tokens"),
        (15.0, "running"),  # a change
        (45.0, "running"),  # nothing new for 30 seconds
        (60.0, "running", "tokens"),
    ]
    generation = machine()[1]
    assert [line["at"] for _, line in said] == [[generation, n] for n in (1, 2, 3, 4)]
    assert all(line["v"] == feed.VERSION and line["who"] == machine()[0] for _, line in said)
    assert not any(line["running"]["fresh"] for _, line in said)  # it was there before the first counts
    assert tidied == [NOW]  # once an hour


def the_feed(tmp_path, pause="QUIET_S"):
    """The real command, in a home of its own and without its long pauses."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ROTA_")} | {"HOME": str(tmp_path)}
    quick = "import sys; from rota import cli; from rota.engine import feed; "
    quick += f"feed.LOOK_S = feed.{pause} = 0.3; "
    command = [
        sys.executable,
        "-c",
        quick + "sys.exit(cli.main())",
        "--data-dir",
        str(tmp_path / "data"),
        "feed",
    ]
    pipe = subprocess.PIPE
    return subprocess.Popen(command, stdin=pipe, stdout=pipe, stderr=pipe, env=env)


def test_the_feed_command_says_only_json_and_ends_with_its_input(tmp_path):
    process = the_feed(tmp_path)
    data = json.loads(process.stdout.readline())
    assert data["v"] == feed.VERSION and feed.unpack(data["running"]) and data["tokens"] == []
    out, err = process.communicate(timeout=15)  # closes the input
    assert process.returncode == 0 and not err
    assert all(json.loads(line)["v"] == feed.VERSION for line in out.splitlines())


@pytest.mark.parametrize("pause", ["QUIET_S", "READ_S"])  # a sign of life meets the closed end, or a count
def test_the_feed_command_ends_quietly_when_nobody_reads_it(tmp_path, pause):
    process = the_feed(tmp_path, pause)
    process.stdout.readline()
    process.stdout.close()
    assert process.wait(15) == 0 and not process.stderr.read()  # the input is still open
    process.stdin.close()
    process.stderr.close()


def test_a_feed_that_fails_tells_no_path(tmp_path):
    (tmp_path / "data").write_text("not a directory")
    process = the_feed(tmp_path)
    out, err = process.communicate(timeout=15)
    assert (process.returncode, out, err) == (1, b"", b"feed failed: FileExistsError\n")


def test_a_feed_that_nobody_empties_ends_with_its_input(tmp_path):
    hour = int(time.time() // 3600)
    with Ledger(History(tmp_path / "data"), roots={}).history.connect() as db:
        rows = [("claude", f"claude-opus-5-{n}", hour, "/x", 1, 0, 0, 0, 1) for n in range(3000)]
        db.executemany("INSERT INTO token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    process = the_feed(tmp_path)
    process.stdout.read(10)  # it is writing, and the pipe is full
    process.stdin.close()
    assert process.wait(15) == 0
    process.stdout.close()
    process.stderr.close()


def test_a_new_call_is_told_once_and_nothing_else_again(tmp_path, monkeypatch):
    monitor, said, stop = Monitor({}, tmp_path, ledger=False, aftercare=False), [], threading.Event()
    here, looks = counts(), []
    fresh = [("k", "a"), ("k", "a"), ("a", "b", "c"), ("b", "c"), ("c", "d"), ("c", "d")]

    def running(now, alone):
        looks.append(now)
        keys = fresh[min(len(looks), len(fresh)) - 1]
        if len(looks) == len(fresh):
            stop.set()
        return replace(here, tally=replace(here.tally, fresh=tuple((k, ("claude", "codex")) for k in keys)))

    monkeypatch.setattr(monitor, "running", running)
    monkeypatch.setattr(feed, "LOOK_S", 0)
    feed.serve(monitor, lambda line: said.append(json.loads(line)), stop)
    told_ids = [[key for key, _ in line["running"]["fresh"]] for line in said]
    assert told_ids == [[], [feed._opaque("b"), feed._opaque("c")], [feed._opaque("d")]]
    many = tuple((str(n), ("claude", "codex")) for n in range(5000))
    assert len(feed.pack(replace(here, tally=replace(here.tally, fresh=many)))["fresh"]) == feed.LIST_MAX


def test_processes_are_looked_at_with_the_time_after_the_reading(tmp_path, monkeypatch):
    monitor, looks, stop = Monitor({}, tmp_path, ledger=False, aftercare=False), [], threading.Event()
    clock = Clock(monkeypatch)
    monkeypatch.setattr(monitor.ledger, "scan", lambda at: clock.passes(40))
    monkeypatch.setattr(monitor, "running", lambda at, alone: looks.append(at) or counts())
    feed.serve(monitor, lambda line: stop.set(), stop)
    assert looks == [NOW + 40]  # else each would seem to have begun 40 seconds earlier


def test_a_feed_forgets_old_calls_like_a_board_does(tmp_path):
    monitor, stop, now = Monitor({}, tmp_path, ledger=False, aftercare=False), threading.Event(), time.time()
    old = now - 31 * 86400
    monitor.history.note_calls([(f"k{at}", at, *LINE, "", "") for at in (old, now - 86400)])
    monitor.history.note_started([(f"s{at}", at, *LINE, "", False, "") for at in (old, now - 86400)])
    feed.serve(monitor, lambda line: stop.set(), stop)
    with monitor.history.connect() as db:
        assert [db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("calls", "started")] == [1, 1]


@pytest.mark.parametrize(
    "name, told_as",
    [
        ("claude-opus-5-6", "claude-opus-5-6"),
        ("claude-sonnet-4-5-20250929", "claude-sonnet-4-5-20250929"),
        ("claude-sonnet-4-5@20250929", "claude-sonnet-4-5@20250929"),
        ("us.anthropic.claude-sonnet-5-5-v1:0", "us.anthropic.claude-sonnet-5-5-v1:0"),
        ("anthropic/claude-opus-5.6", "claude-opus-5.6"),
        ("gpt-6.3-astra", "gpt-6.3-astra"),
        ("gpt", "gpt"),
        ("gemini-4-carbon", "gemini-4-carbon"),
        ("", ""),
        ("/home/somebody/models/claude-private.gguf", "other"),
        ("models/claude-private", "other"),
        (f"arn:aws:bedrock:us-east-1:{'42' * 6}:inference-profile/us.anthropic.claude-opus-5-6-v1:0",)
        + ("us.anthropic.claude-opus-5-6-v1:0",),
        (f"arn:aws:bedrock:us-east-1:{'42' * 6}:application-inference-profile/abc42", "other"),
        ("ft:gpt-6.1-terra:somebody::abc", "gpt-6.1-terra"),
        (f"ft:gpt-{'42' * 6}:somebody::abc", "other"),
        ("http://10.0.0.2:8000/v1", "other"),
        ("192.0.2.42:8080", "other"),
        ("llm.example.test:4242", "other"),
        ("gpt@192.0.2.42", "other"),
        ("gpt-192.0.2.42", "other"),
        ("claude@localhost", "other"),
        ("claude-opus-4@default", "claude-opus-4@default"),
        ("gpt.example.test:4242", "other"),
        ("gpt:4242", "other"),
        (f"model-{'42' * 6}", "other"),
        ("모델", "other"),
    ],
)
def test_only_public_names_of_models_leave_the_machine(name, told_as):
    assert feed.model(name) == told_as == feed.model(told_as)
    sent = feed.pack(replace(counts(), own=(("claude", name, 3),)))["own"]
    assert sent == [("claude", told_as, 3)]
    assert feed.pack_tokens([("claude", name, 5, 1, 2, 3, 4, 5, 6)]) == [
        ("claude", told_as, 5, 1, 2, 3, 4, 5, 6)
    ]


def test_a_feed_reads_again_when_another_one_wrote_meanwhile(tmp_path, monkeypatch):
    one, other = (Monitor({}, tmp_path, ledger=False, aftercare=False) for _ in range(2))
    looks, said, stop = [], [], threading.Event()
    hour = int(time.time() // 3600)

    def request(monitor, source):
        with monitor.history.connect() as db:
            row = ("claude", "claude-opus-5-6", hour, source, 100, 0, 0, 0, 0)
            db.execute("INSERT INTO token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)

    def running(now, alone):
        looks.append(time.time())
        if len(looks) == 1:
            request(other, "/b")  # after the tokens were read
        return counts()

    request(one, "/a")
    monkeypatch.setattr(one, "running", running)
    feed.serve(one, lambda line: (said.append(json.loads(line)), stop.set()), stop)
    (row,) = said[0]["tokens"]
    assert row[3] == 200 and len(looks) == 2
    # A board that writes all the time does not keep it from answering.
    monkeypatch.setattr(one, "running", lambda now, alone: request(other, f"/{len(said)}{now}") or counts())
    stop.clear()
    feed.serve(one, lambda line: (said.append(json.loads(line)), stop.set()), stop)
    assert len(said) == 2


def test_the_subagents_of_a_snapshot_are_as_new_as_its_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr("rota.system.agents.scan", lambda now: [])
    one, other = (Monitor({}, tmp_path, ledger=False, aftercare=False) for _ in range(2))
    reads, said, stop, now = [], [], threading.Event(), time.time()
    subs = [f"/p/s1/subagents/agent-{n}.jsonl" for n in range(4)]

    def models_since(since):
        reads.append(since)
        found = subs[: len(reads)]  # one more each time
        if len(reads) == 2:
            other.history.note_started([("s9", now, "agy", "codex", "c1", False, "")])
        return [("claude", source, "claude-haiku-5-5", 9.0) for source in found], dict.fromkeys(
            found, now - 60
        )

    monkeypatch.setattr(one.ledger, "models_since", models_since)
    assert one.running(now, alone=True).own == (("claude", "claude-haiku-5-5", 1),)  # kept for a minute
    feed.serve(one, lambda line: (said.append(json.loads(line)), stop.set()), stop)
    assert len(reads) == 3 and said[0]["running"]["own"] == [["claude", "claude-haiku-5-5", 3]]


def test_a_feed_that_gets_stuck_falls_silent(tmp_path, monkeypatch):
    monitor, said, stop = Monitor({}, tmp_path, ledger=False, aftercare=False), [], threading.Event()
    monkeypatch.setattr(feed, "QUIET_S", 0.05)
    monkeypatch.setattr(feed, "LOOK_S", 0.01)
    monkeypatch.setattr(feed, "READ_S", 0.1)
    monkeypatch.setattr(monitor, "running", lambda now, alone: counts())
    scans = []

    def scan(now):
        scans.append(now)
        stop.wait(0.4 if len(scans) == 1 else 1.0)  # a long first reading, and later one that hangs

    monkeypatch.setattr(monitor.ledger, "scan", scan)
    worker = threading.Thread(
        target=feed.serve, args=(monitor, lambda line: said.append(json.loads(line)), stop)
    )
    worker.start()
    until(lambda: len(scans) == 2)
    before = len(said)
    time.sleep(0.4)
    stop.set()
    worker.join()
    assert len(said) - before <= 1  # what ends the wait above
    with_counts = ["running" in line for line in said]
    assert not any(with_counts[:3]) and all(with_counts[with_counts.index(True) :])


# ── tokens ──
def test_two_readers_of_one_transcript_count_each_request_once(tmp_path, monkeypatch):
    root, now = tmp_path / "projects", time.time()
    path = root / "-x" / "s1.jsonl"
    path.parent.mkdir(parents=True)

    def request(n):
        usage = {"input_tokens": 100, "output_tokens": 0}
        message = {"id": f"m{n}", "model": "claude-opus-5-6", "usage": usage}
        stamp = datetime.fromtimestamp(now).astimezone().isoformat()
        line = {"type": "assistant", "timestamp": stamp, "requestId": f"r{n}", "message": message}
        with open(path, "a") as out:
            out.write(json.dumps(line) + "\n")

    ledgers = [Ledger(History(tmp_path / "data"), roots={"claude": root}) for _ in range(2)]
    request(1)
    ledgers[0].scan(now)
    request(2)
    both_know = threading.Barrier(2, timeout=10)
    scan_file, waited = Ledger._scan_file, set()

    def together(self, *args, **kw):  # both have read how far the other got before either goes on
        if self not in waited:
            waited.add(self)
            both_know.wait()
        return scan_file(self, *args, **kw)

    monkeypatch.setattr(Ledger, "_scan_file", together)
    readers = [threading.Thread(target=ledger.scan, args=(now,)) for ledger in ledgers]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(20)
    with ledgers[0].history.connect() as db:
        assert db.execute("SELECT SUM(input) FROM token_usage").fetchone()[0] == 200
        assert db.execute("SELECT COUNT(*) FROM recent_requests").fetchone()[0] == 2


def overtaken(monkeypatch, ledger, faster):
    """Let another reader finish, once, between the reading and the writing of this one."""
    alone, done = Ledger._alone, []

    def late(db, path, row):
        if not done and threading.current_thread() is threading.main_thread() and db is ledger.history._db:
            done.append(1)
            faster()
        return alone(db, path, row)

    monkeypatch.setattr(Ledger, "_alone", staticmethod(late))


def test_a_reader_that_was_overtaken_goes_on_from_there(tmp_path, monkeypatch):
    root, now = tmp_path / "projects", time.time()
    path = root / "-x" / "s1.jsonl"
    path.parent.mkdir(parents=True)

    def request(n):
        message = {
            "id": f"m{n}",
            "model": "claude-opus-5-6",
            "usage": {"input_tokens": 100, "output_tokens": 0},
        }
        stamp = datetime.fromtimestamp(now).astimezone().isoformat()
        return (
            json.dumps({"type": "assistant", "timestamp": stamp, "requestId": f"r{n}", "message": message})
            + "\n"
        )

    late, fast = (Ledger(History(tmp_path / "data"), roots={"claude": root}) for _ in range(2))
    path.write_text(request(1))
    before = path.stat()

    def faster():  # it saw the file when it was shorter
        fast._scan_file("claude", path, before.st_size, now)

    path.write_text(request(1) + request(2))
    overtaken(monkeypatch, late, faster)
    late.scan(now)
    assert late.rows_since(0)[0][3] == 200 and late.read_at == now  # both, once, and nothing is left over


def test_a_reader_that_was_overtaken_knows_the_size_of_what_it_read(tmp_path, monkeypatch):
    root, now = tmp_path / "projects", time.time()
    path = root / "-x" / "s1.jsonl"
    path.parent.mkdir(parents=True)

    def requests(*numbers):
        out = ""
        for n in numbers:
            message = {
                "id": f"m{n}",
                "model": "claude-opus-5-6",
                "usage": {"input_tokens": 100, "output_tokens": 0},
            }
            stamp = datetime.fromtimestamp(now).astimezone().isoformat()
            line = {"type": "assistant", "timestamp": stamp, "requestId": f"r{n}", "message": message}
            out += json.dumps(line) + "\n"
        return out

    late, fast = (Ledger(History(tmp_path / "data"), roots={"claude": root}) for _ in range(2))
    path.write_text(requests(1))

    def faster():  # the transcript has grown, and the other one has read all of it
        path.write_text(requests(1, 2, 3))
        fast.scan(now)

    overtaken(monkeypatch, late, faster)
    late.scan(now)
    with late.history.connect() as db:
        offset, size = db.execute("SELECT offset, size FROM ledger_files").fetchone()
    assert offset == size == path.stat().st_size and late.rows_since(0)[0][3] == 300
    path.write_text(requests(1, 2))  # cut off, as after going back in a session
    late.scan(now)
    assert late.rows_since(0)[0][3] == 200

    def cut_off():  # the other one has read all three, and then one of them is taken back
        fast.scan(now)
        path.write_text(requests(7, 8))

    path.unlink()
    path = path.with_name("s2.jsonl")
    path.write_text(requests(7, 8, 9))
    overtaken(monkeypatch, late, cut_off)
    late.scan(now)
    assert late.rows_since(0)[0][3] == 200 + 200


def test_a_scan_that_never_gets_its_turn_is_not_complete(tmp_path, monkeypatch):
    from rota.records import ledger as records

    (tmp_path / "p").mkdir()
    (tmp_path / "p" / "s.jsonl").write_text("{}\n")
    ledger = Ledger(History(tmp_path / "data"), roots={"claude": tmp_path / "p"})

    def never(db, path, row):
        raise records._Overtaken

    monkeypatch.setattr(Ledger, "_alone", staticmethod(never))
    ledger.scan(NOW)
    assert ledger.read_at == 0.0  # who called whom waits until everything before it was read


def test_an_older_reading_of_a_conversation_never_replaces_a_later_one(tmp_path, monkeypatch):
    root, now, readings = tmp_path / "conversations", time.time(), []
    root.mkdir()
    path = root / "c1.db"
    path.write_text("x")
    one, other = (Ledger(History(tmp_path / "data"), roots={"agy": root}) for _ in range(2))

    def usage(_):
        readings.append(1)
        found = 100 * len(readings)
        if (
            len(readings) == 1
        ):  # while the first one reads, the conversation goes on and another one is faster
            path.write_text("xx")
            other.scan(now)
        yield {"ts": now, "input_tokens": found, "model": "gemini-4-carbon"}

    monkeypatch.setattr("rota.records.agy_tokens.iter_usage", usage)
    one.scan(now)
    assert len(readings) == 2 and one.rows_since(0)[0][3] == 200


START = """
import sys, time
from pathlib import Path
from rota.engine.monitor import Monitor
while time.time() < float(sys.argv[2]):
    pass
Monitor({}, Path(sys.argv[1]), aftercare=False)
"""


def test_programs_that_start_together_on_an_empty_history_all_start(tmp_path):
    for turn in range(3):
        at = str(time.time() + 1.2)
        command = [sys.executable, "-c", START, str(tmp_path / f"data{turn}"), at]
        env = {**os.environ, "HOME": str(tmp_path)}
        started = [subprocess.Popen(command, stderr=subprocess.PIPE, env=env) for _ in range(5)]
        assert [(p.communicate(timeout=30)[1], p.returncode) for p in started] == [(b"", 0)] * 5


# ── Pulse ──
def test_the_days_of_a_chart_are_those_of_the_calendar(tmp_path, zone):
    zone("America/New_York")
    ledger = Monitor({}, tmp_path, ledger=False, aftercare=False).ledger
    now = datetime(2026, 11, 1, 23, 30).timestamp()  # a day of 25 hours
    row = ("claude", "claude-opus-5-6", int(now // 3600), 1e6, 0, 0, 0, 1e6, 3)
    daily = ledger.summary(now, more=[row]).daily
    assert [label for label, _ in daily] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Today"]
    assert [usd > 0 for _, usd in daily] == [False] * 6 + [True]


def test_tokens_of_an_hour_to_come_do_not_count_yet(tmp_path):
    ledger = Monitor({}, tmp_path, ledger=False, aftercare=False).ledger
    hour = int(NOW // 3600)
    rows = [("claude", "claude-opus-5-6", h, 1e6, 0, 0, 0, 1e6, 1) for h in (hour, hour + 1)]
    assert ledger.summary(NOW, more=rows).events == 1 and ledger.summary(NOW + 3600, more=rows).events == 2


def test_another_machines_tokens_count_in_pulse(tmp_path):
    ledger = Monitor({}, tmp_path, ledger=False, aftercare=False).ledger
    now = time.time()
    row = ("claude", "claude-opus-5-6", int(now // 3600), 1e6, 0, 0, 0, 1e6, 3)
    alone, both = (
        ledger.summary(now),
        ledger.summary(now, more=[row, (*row[:2], int(now // 3600) - 24 * 40, *row[3:])]),
    )
    assert not alone.cost and both.tokens["claude"].total == 2e6 and both.cost["claude"] > 0
    assert both.daily[-1][1] == both.cost["claude"] and both.events == 3


def test_a_system_without_a_process_list_still_counts(tmp_path, monkeypatch):
    monkeypatch.setattr("rota.system.agents.scan", lambda now: None)
    monitor = Monitor({}, tmp_path, ledger=False, aftercare=False)
    monitor.history.note_started([("s1", time.time(), "agy", "codex", "c1", False, "")])
    monkeypatch.setattr(monitor.ledger, "spend_since", lambda since: [("codex", "/c/s1.jsonl", 1.5)])
    assert monitor.running(time.time()) is None
    alone = monitor.running(time.time(), alone=True)
    assert alone.calls == (("agy", "codex", 1),) and alone.spent == (("codex", 1.5),)
    monitor.devices = Devices(monitor.history)
    monkeypatch.setattr("rota.system.agents.available", lambda: False)
    assert not monitor.sees_agents and monitor.running(time.time()) is None  # no other device either
    said = Said(counts(), at=time.time(), connection=1)
    monitor.devices.known = {"dev": Device("dev", said=said, trouble="")}
    assert monitor.sees_agents and monitor.running(time.time()).made == 1 + 17
    row = summary_lines(merge(counts(), [("mac", feed.unpack(over_the_wire(alone)), "")], NOW), 100)[1]
    assert row.plain.split() == ["mac", "1", "calls", "○", "Codex", "$1.5"]


async def test_an_open_board_shows_what_was_added_and_drops_what_was_removed(tmp_path, monkeypatch):
    monkeypatch.setattr("rota.system.agents.scan", lambda now: None)  # as on macOS
    monkeypatch.setattr("rota.system.agents.available", lambda: False)
    monkeypatch.setattr("rota.ui.app.AGENT_SCAN_S", 0.1)
    monkeypatch.setattr(connections, "REGISTRY_S", 0.1)
    monkeypatch.setattr(connections, "RETRY_S", (0.1,))
    row = ["claude", "claude-opus-5-6", int(time.time() // 3600), 1e6, 0, 0, 0, 1e6, 3]
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    monitor.devices = Devices(monitor.history, lambda name: speaker(told(tokens=[row])))
    monitor.devices.start()
    app = MonitorApp(monitor)

    async def comes(test):
        end = time.time() + 15
        while not test():
            assert time.time() < end
            await pilot.pause(0.05)

    def cost():
        return app.pulse is not None and sum(app.pulse.api_cost.values())

    try:
        async with app.run_test(size=(200, 60)) as pilot:
            await comes(lambda: app.pulse is not None)
            assert not app.shows_running and not cost()
            register(monitor.history, "dev")
            await comes(lambda: app.shows_running and app.query_one("#running").display and cost())
            await comes(lambda: "107 calls" in app.query_one("#running").render().plain)
            before, row[3] = cost(), 4e6
            monitor.history.remove_device("dev")
            register(monitor.history, "dev")  # another machine, before the board has looked
            await comes(lambda: cost() > before)
            # What was remembered of a device is shown first; its first answer can be much more.
            before, row[3] = cost(), 16e6
            await comes(lambda: len(monitor.devices._open) == 1)  # that of the first one has ended
            (process,) = monitor.devices._open
            process.terminate()
            await comes(lambda: cost() > before)
            monitor.history.remove_device("dev")
            await comes(lambda: not app.shows_running and not cost())
            assert not app.query_one("#running").display
    finally:
        monitor.devices.stop()


def test_money_without_a_process_is_still_spent():
    assert build([], [("claude", "/p/s.jsonl", 1.0), ("claude", "/p/t.jsonl", 0.5)]).spent == (
        ("claude", 1.5),
    )


@pytest.fixture
def rota(tmp_path, monkeypatch, capsys):
    """`rota devices …` with machines that answer what `says` has for them."""

    def run(*args):
        code = cli.main(["--data-dir", str(tmp_path / "data"), "devices", *args])
        return code, " ".join(capsys.readouterr().out.split())

    run.says, run.history = {}, History(tmp_path / "data")
    command = (lambda name: speaker(*run.says.get(name, ([], "sys.exit(255)"))),)
    monkeypatch.setattr(Devices.__init__, "__defaults__", command)
    return run


def test_the_command_lists_adds_and_removes(rota):
    says_, history = rota.says, rota.history
    says_["dev"] = told(), "sys.exit(255)"
    says_["empty"] = told(tokens=(), who=M2), "sys.stdin.read()"
    says_["slow"] = [json.dumps({"v": 1})], "sys.exit(255)"  # connected, but no counts
    assert rota() == (0, "No other devices. Add one with: rota devices add NAME")
    code, answer = rota("add", "dev")
    assert code == 0 and "dev added: 107 calls in 7 days" in answer
    assert remembered(history).tokens == (tuple(ROW),)  # a board starts with it
    assert rota("add", "empty")[0] == 0  # nothing was used there this month
    for name in ("off", "slow"):
        code, answer = rota("add", name)
        assert code == 1 and "cannot connect. Not added." in answer
    for half, why in (([], "cannot connect"), ([says(counts())], "sent something else")):
        says_["dev"] = half, "sys.exit(255)"
        code, answer = rota("add", "dev")
        assert code == 1 and why in answer  # what it said before is no answer, nor is half of one
    assert remembered(history).tokens == (tuple(ROW),)
    says_["alias"], says_["me"] = says_["empty"], (told(who=machine()[0]), "")
    assert rota("add", "alias") == (
        1,
        "alias is the same machine as empty. Not added.",
    )  # it would count twice
    assert rota("add", "me") == (1, "me is this machine. Not added.")  # also with a data directory of its own
    assert rota("add", "empty")[0] == 0  # again under its own name
    assert rota("list") == (0, "dev empty")
    for name in ("-oProxyCommand=x", "a b", ""):
        assert rota("add", "--", name)[0] == 1
    assert rota("remove", "dev")[0] == 0 and rota("remove", "dev")[0] == 1
    assert list(history.devices()) == ["empty"]


def test_a_name_can_be_given_to_another_machine(rota):
    rota.says["dev"] = told(), ""
    assert rota("add", "dev")[0] == 0
    first = rota.history.devices()["dev"]
    rota.says["dev"] = told(6, who=M2), ""
    assert rota("add", "dev")[0] == 0
    assert rota.history.devices()["dev"][0] != first[0] and rota.history.devices()["dev"][1] == M2
    assert remembered(rota.history).running.made == 13  # though that machine is at its first snapshot too


def test_a_registration_that_cannot_be_written_is_none(rota, monkeypatch):
    def busy(*args):
        raise sqlite3.OperationalError("database is locked")

    rota.says["dev"] = told(), ""
    assert rota("add", "dev")[0] == 0
    monkeypatch.setattr(History, "_remember_device", staticmethod(busy))
    rota.says["dev"] = told(6, number=9), ""
    assert rota("add", "dev")[0] != 0 and remembered(rota.history).running.made == 107
    monkeypatch.setattr(History, "register_device", busy)
    rota.says["mac"] = told(who=M2), ""
    assert rota("add", "mac")[0] != 0 and list(rota.history.devices()) == ["dev"]


def test_an_answer_belongs_to_the_registration_it_was_asked_for(rota, monkeypatch):
    history, ask = rota.history, Devices.ask

    def add(meanwhile):
        def slow(self, name):
            device = ask(self, name)
            meanwhile()
            return device

        monkeypatch.setattr(Devices, "ask", slow)
        return rota("add", "dev")

    rota.says["dev"] = told(10, number=99), ""

    def replaced():
        history.remove_device("dev")
        register(history, "dev", codex=200)

    assert add(replaced)[0] == 0 and remembered(history).running.made == 207  # another command was faster
    assert add(replaced)[0] == 0 and remembered(history).running.made == 207
    assert add(lambda: history.remove_device("dev")) == (1, "dev was removed meanwhile. Not added.")
    code, answer = add(lambda: register(history, "dev", who=M2))
    assert code == 1 and "registered meanwhile for another machine" in answer
    history.remove_device("dev")
    assert add(lambda: None)[0] == 0 and remembered(history).running.made == 17
