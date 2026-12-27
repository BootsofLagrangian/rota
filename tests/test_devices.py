"""Counts of other machines: the feed, the connection to it, and one panel for all of them."""

import json
import sys
import threading
import time
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from rota import cli
from rota.domain.running import Node, Part, Running, by_day, merge
from rota.engine import feed
from rota.engine.devices import STALE_S, Device, Devices, register, registered
from rota.engine.monitor import Monitor
from rota.records.history import History
from rota.ui import running_lines
from rota.ui.running_view import day_lines, footnote, only, summary_lines

NOW = 1_800_000_000.0
TODAY = date.fromtimestamp(NOW)


def day(back):
    return (TODAY - timedelta(back)).isoformat()


def counts(*, codex=10, days=None, **kw):
    days = {day(0): 4, day(1): codex - 4} if days is None else days
    fresh = (("k1", ("claude", "codex")),)
    return Running(
        roots=(Node("claude", "web app", True, 2.0, 1, 2, 0.5, (Node("codex", "web app", False, 1.0),)),),
        idle=(("codex", 3),),
        calls=(("claude", "codex", codex),),
        own=(("agy", "gemini-4-carbon", 5),),
        live=frozenset({("claude", "codex")}),
        open=(("claude", 1, 1), ("codex", 0, 4)),
        unknown=(("codex", 2),),
        tally=by_day(days, NOW, frozenset({("claude", "codex")}), fresh),
        **kw,
    )


def test_the_feed_carries_the_counts_over():
    here = counts()
    again = feed.unpack(json.loads(json.dumps(feed.pack(here))))
    assert again.calls == here.calls and again.own == here.own and again.unknown == here.unknown
    assert again.roots == here.roots and again.open == here.open and again.live == here.live
    assert again.tally.days == here.tally.days and again.tally.fresh == here.tally.fresh
    assert again.made == here.made == 17


@pytest.mark.parametrize("key", ["calls", "own", "open", "roots", "live", "days", "fresh"])
def test_a_feed_of_another_shape_is_refused(key):
    data = json.loads(json.dumps(feed.pack(counts())))
    for wrong in ([["rm -rf", 1, 2, 3, 4, 5, 6, 7, 8]], [[None]], "text", None):
        with pytest.raises((ValueError, TypeError, KeyError)):
            feed.unpack({**data, key: wrong})
    del data[key]
    with pytest.raises(KeyError):
        feed.unpack(data)


def test_a_program_the_board_does_not_know_is_refused():
    data = feed.pack(counts())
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
    data = feed.pack(replace(counts(), roots=(Node("claude", "a\x1b[2Jb\n" + "x" * 500, True, 1.0),)))
    (root,) = feed.unpack(data).roots
    assert "\x1b" not in root.place and "\n" not in root.place and len(root.place) == 80


def test_devices_add_up():
    dev = counts(codex=100, days={day(0): 60, day(3): 40})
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
    text = [line.plain.split() for line in summary_lines(both, 100)]
    assert text[0][:7] == ["here", "17", "calls", "●", "Claude", "1", "$2.5"]
    assert text[1] == "dev 107 calls 12m ago".split() and text[2] == "mac 0 calls cannot connect".split()


def test_the_panel_shows_a_row_for_each_device_and_their_shares():
    both = merge(counts(), [("dev", counts(codex=100), "")], NOW)
    lines = running_lines(both, 114, 16)
    assert any("+8 today" in line.plain for line in lines) and len(day_lines(both)) == 2
    assert all(line.cell_len <= 114 for line in lines) and len(lines) <= 16
    assert [line.plain.split()[:3] for line in lines[:2]] == [
        ["here", "17", "calls"],
        ["dev", "107", "calls"],
    ]
    claude = only(both, "claude")
    assert all("Codex" not in line.plain for line in summary_lines(claude, 100)[1:2])
    assert only(both, "all") is both and "caller unknown" in footnote(both, True)
    assert merge(counts(), [], NOW).parts == (
        Part("here", counts().open, (("claude", 2.5), ("codex", 1.0)), 17),
    )


SAY = "import sys, time\nfor line in {lines!r}:\n    print(line, flush=True)\n{then}"


def speaker(lines, then="sys.stdin.read()"):
    return [sys.executable, "-c", SAY.format(lines=lines, then=then)]


def told(codex=100):
    row = ["claude", "claude-opus-5-6", 500_000, 1, 2, 3, 4, 5, 6]
    return [
        json.dumps({"v": 1, "tokens": [row]}),
        json.dumps({"v": 1, "running": feed.pack(counts(codex=codex))}),
        json.dumps({"v": 1, "tokens": [row]}),
    ]


def until(test, seconds=10):
    end = time.time() + seconds
    while not test():
        assert time.time() < end
        time.sleep(0.01)


def test_a_board_reads_a_device_and_remembers_it(tmp_path):
    history = History(tmp_path)
    devices = Devices(history, ["dev"], lambda name: speaker(told()))
    devices.start()
    dev = devices.known["dev"]
    until(lambda: dev.running is not None and history.get_pref("device:dev"))
    assert dev.note(time.time()) == "" and devices.tokens()[0][:3] == ("claude", "claude-opus-5-6", 500_000)
    assert devices.merged(counts(), NOW).made == 17 + 107
    until(lambda: devices._open)
    process = devices._open["dev"]
    devices.stop()
    assert process.wait(5) is not None  # no connection stays behind
    later = Devices(history, ["dev"], lambda name: speaker([]))  # a new board, before anything is said
    assert later.known["dev"].running.made == 107 and later.tokens() == devices.tokens()
    assert later.known["dev"].note(dev.at + 3 * 3600) == "3h ago"


@pytest.mark.parametrize(
    "lines, then, why",
    [
        ([], "sys.exit(255)", "cannot connect"),
        ([], "sys.stderr.write('Permission denied (publickey)'); sys.exit(255)", "ssh refused the login"),
        ([], "sys.stderr.write('sh: rota: not found'); sys.exit(127)", "no rota there"),
        ([], "sys.stderr.write(\"invalid choice: 'feed'\"); sys.exit(2)", "needs a newer rota"),
        (['{"v": 2}'], "time.sleep(9)", "needs the same rota"),
        (["Welcome to dev"], "time.sleep(9)", "sent something else"),
    ],
)
def test_a_device_that_does_not_answer_says_why(tmp_path, lines, then, why):
    devices = Devices(History(tmp_path), ["dev"], lambda name: speaker(lines, then))
    device = devices.known["dev"]
    assert devices._listen(device) == why
    device.trouble = why
    assert device.note(NOW) == why


def test_a_device_that_stops_talking_gets_an_age():
    device = Device("dev", counts(), at=NOW, trouble="")
    assert device.note(NOW + STALE_S - 1) == "" and device.note(NOW + STALE_S) == "1m ago"
    device.trouble = "cannot connect"
    assert device.note(NOW + 5) == "0m ago"


def test_names_that_ssh_could_take_for_an_option_are_refused(tmp_path):
    history = History(tmp_path)
    register(history, ["dev", "-oProxyCommand=x", "me@host.example.test", "a b", ""])
    assert registered(history) == ["dev", "me@host.example.test"]
    history.set_pref("devices", "nonsense")
    assert registered(history) == []


def test_the_feed_speaks_at_once_then_only_of_changes_and_ends(tmp_path, monkeypatch):
    monitor, said, stop = Monitor({}, tmp_path, ledger=False, aftercare=False), [], threading.Event()
    now, looks = [NOW], []
    monkeypatch.setattr(feed.time, "time", lambda: now[0])

    def running(at, alone):
        looks.append(at)
        return counts(codex=10 + (len(looks) > 3))

    def wait(seconds):
        now[0] += seconds
        if len(looks) >= 9:
            stop.set()

    monkeypatch.setattr(monitor, "running", running)
    monkeypatch.setattr(stop, "wait", wait)
    feed.serve(monitor, lambda line: said.append((now[0] - NOW, json.loads(line))), stop)
    assert [(at, *(k for k in line if k != "v")) for at, line in said] == [
        (0.0, "tokens"),
        (0.0, "running"),
        (15.0, "running"),  # a change
    ]
    assert all(line["v"] == feed.VERSION for _, line in said)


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
    assert monitor.running(time.time()) is None
    assert monitor.running(time.time(), alone=True).calls == (("agy", "codex", 1),)
    monitor.devices = Devices(monitor.history, ["dev"])
    monkeypatch.setattr("rota.system.agents.available", lambda: False)
    assert monitor.sees_agents and monitor.running(time.time()).made == 1


def test_the_command_lists_adds_and_removes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("rota.engine.devices.SSH", ())
    monkeypatch.setattr(
        Devices.__init__,
        "__defaults__",
        (lambda name: speaker(told() if name == "dev" else [], "sys.exit(255)"),),
    )

    def rota(*args):
        code = cli.main(["--data-dir", str(tmp_path), "devices", *args])
        return code, capsys.readouterr().out

    assert rota() == (0, "No other devices. Add one with: rota devices add NAME\n")
    code, said = rota("add", "dev")
    assert code == 0 and "dev added: 107 calls in 7 days" in said
    code, said = rota("add", "off")
    assert code == 1 and "cannot connect. Not added." in said.replace("\n", " ")
    assert rota("list") == (0, "dev\n")
    assert rota("add", "--", "-oProxyCommand=x")[0] == 1
    assert rota("remove", "dev")[0] == 0 and rota("remove", "dev")[0] == 1
    assert registered(History(tmp_path)) == []
