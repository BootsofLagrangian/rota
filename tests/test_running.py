"""The Running now panel, and the layout that puts it, and Pulse, under cards laid side by side."""

import asyncio
import os
import re
import shutil
import subprocess
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console
from rich.text import Text

from rota.domain.forecast import Estimate
from rota.domain.insights import Insights, Misbilled, Session
from rota.domain.models import Account, Benefit, Window
from rota.domain.pulse import Pulse
from rota.domain.running import Models, Node, Running, Tally, arrived, build, new_calls, tally
from rota.engine.monitor import Monitor
from rota.engine.replay import pack, unpack
from rota.providers.builtin import benefits_from_usage
from rota.providers.demo import providers, seed_history
from rota.system import agents, procs
from rota.system.procs import Stale
from rota.ui import AccountCard, CardData, MonitorApp, PulsePanel, running_lines
from rota.ui.benefits import spending
from rota.ui.call_graph import MIN_HEIGHT, MIN_WIDTH, Motion, graph_lines, graph_room
from rota.ui.cards import card_lines, legend_lines, panel_footer
from rota.ui.running_view import RunningPanel, _strip, attention, day_lines, only, score_lines
from rota.ui.text import provider_color
from rota.ui.theme import CAP, FG, OK, WARN

CONSOLE = Console()
NOW = 1_800_000_000.0
HOUR, DAY = 3600.0, 86400.0


def card(slot, *windows, benefits=(), forecasts=None, **kw):
    a = Account(
        "codex",
        slot,
        f"{slot}@example.test",
        f"id-{slot}",
        status="ok",
        observed_at=NOW,
        windows=windows,
        benefits=benefits,
        **kw,
    )
    return CardData(a, forecasts or tuple(Estimate(None, "?") for _ in windows), tuple(() for _ in windows))


def test_a_panel_measured_for_pulse_draws_all_of_it():
    days = [(d, 5.0) for d in ("Fri", "Sat", "Sun", "Mon", "Tue", "Wed", "Today")]
    data = Pulse(api_cost={"claude": 240.0}, today_cost=5.0, daily_cost=days)
    for width in (50, 70, 110):
        for room in range(5, 30):
            rows = PulsePanel.rows_needed(data, width, room)
            shown = [x.plain for x in PulsePanel.body_lines(data, width, rows)]
            assert rows <= room and shown == [x.plain for x in PulsePanel.body_lines(data, width, room)]


def test_coupon_expiry_survives_the_reading_the_snapshot_and_the_replay_copy():
    (coupon,) = benefits_from_usage({"resetCredits": {"available": 1, "earliestExpiresAt": NOW + DAY}})
    assert coupon.expires_at == NOW + DAY
    (none,) = benefits_from_usage({"resetCredits": {"available": 1}})
    assert none.expires_at is None
    state = providers()["codex"].collect()
    state.accounts = [replace(state.accounts[0], benefits=(coupon,))]
    text = pack([state], NOW).replace(
        f"{datetime.fromtimestamp(NOW + DAY):%m/%d %H:%M}", "01/02 03:04"
    )  # other zone
    moved, _pool = unpack(text, NOW + HOUR)
    later = moved[0].accounts[0].benefits[0]
    assert later.expires_at == NOW + DAY + HOUR
    assert f"{datetime.fromtimestamp(NOW + DAY + HOUR):%m/%d %H:%M}" in later.value  # text and time agree


def test_requests_billed_to_the_old_login_come_first_and_name_the_action():
    mb = Misbilled("codex", "2", (("#1 one@example.test", 42, NOW),), NOW, True)
    old = Stale("codex", NOW, (SimpleNamespace(role="codex"), SimpleNamespace(role="codex")))
    (row,) = attention({"codex": mb}, {"codex": old}, 90)
    assert row.plain.strip() == "Codex 42 requests from old sessions billed to #1 → restart them"
    assert "@" not in row.plain
    # The records stay after those sessions are gone: nothing is left to restart.
    assert attention({"codex": mb}, {}, 90) == []
    (row,) = attention({}, {"codex": old}, 90)
    assert row.plain.strip() == "Codex 2 sessions opened before the switch → restart them"
    assert attention({}, {"agy": Stale("agy", NOW, old.procs)}, 90) == []


async def settle(app, pilot):
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


async def test_wide_board_puts_every_provider_side_by_side_with_agents_and_pulse_below(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(238, 50)) as pilot:
        await settle(app, pilot)
        assert app.plan.columns == (("claude",), ("codex",), ("agy",))
        assert app.plan.density == "full" and app.plan.pulse_below and not app.plan.pulse
        below, board = app.query_one("#below"), app.query_one("#board")
        assert below.region.y == board.region.bottom  # directly under the cards, no gap between
        assert app.query_one("#running").size.width and app.query_one("#pulse-below").display

        # A short terminal gives its rows to the cards.
        await pilot.resize_terminal(80, 20)
        await settle(app, pilot)
        assert not app.query_one("#below").display and len(app.query(AccountCard)) == 10


async def test_providers_go_side_by_side_before_pulse_gets_a_column(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(122, 17)) as pilot:
        await settle(app, pilot)
        two = [replace(s, accounts=s.accounts[:1]) for s in app.states if s.provider != "agy"]
        plan = app.make_plan(120, 17, two)
        assert plan.columns == (("claude",), ("codex",)) and plan.below and not plan.pulse


async def test_old_sessions_come_first_and_a_filter_keeps_only_its_trees(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(120, 60)) as pilot:
        await settle(app, pilot)
        billed = Misbilled("codex", "1", (("#2 two@example.test", 7, time.time()),), time.time(), True)
        app.pulse = Pulse(insights=Insights(misbilled={"codex": billed}))
        app.stale = {"codex": Stale("codex", time.time(), (SimpleNamespace(role="codex"),))}
        app.arrange()
        await settle(app, pilot)
        text = app.query_one("#running").render().plain
        assert (
            text.startswith("Codex 7 requests from old sessions billed to #2") and "example.test" not in text
        )
        assert "● Claude 2" in text and "● Antigravity 1" in text
        await pilot.click("#filter-agy")
        await settle(app, pilot)
        text = app.query_one("#running").render().plain
        assert "● Antigravity 1 $0.3" in text and "● Claude 2" not in text and "Codex" not in text


async def test_g_switches_graph_tree_and_panel_and_is_remembered(tmp_path, monkeypatch):
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    seed_history(monitor)
    seen = monitor.demo_running
    monkeypatch.setattr(Monitor, "sees_agents", True)
    monkeypatch.setattr(monitor, "running", lambda now: seen)
    monkeypatch.setattr(monitor, "stale_holders", lambda names: ({}, {}))
    app = MonitorApp(monitor)
    async with app.run_test(size=(150, 60)) as pilot:
        await settle(app, pilot)
        panel, pulse = app.query_one("#running"), app.query_one("#pulse-below")
        assert "7 days" in panel.render().plain and pulse.display
        half = pulse.size.width
        await pilot.press("g")
        await settle(app, pilot)
        text = panel.render().plain
        assert "Calls" not in text and "Claude  web" in text and app.message == "Running now: tree"
        await pilot.press("g")
        await settle(app, pilot)
        assert not panel.display and pulse.display and pulse.size.width > half + 40  # Pulse takes the row
        assert monitor.history.get_pref("running_panel") == "off"
    again = MonitorApp(monitor)
    async with again.run_test(size=(150, 60)) as pilot:
        await settle(again, pilot)
        assert not again.query_one("#running").display
        await pilot.press("g")
        await settle(again, pilot)
        assert "7 days" in again.query_one("#running").render().plain
        await pilot.resize_terminal(80, 20)
        await pilot.press("g")
        await settle(again, pilot)
        assert "no room" in again.message


async def test_the_demo_never_looks_at_real_processes(tmp_path, monkeypatch):
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    seed_history(monitor)
    looked = []
    for name in ("running", "stale_holders"):
        monkeypatch.setattr(monitor, name, lambda *_, name=name: looked.append(name))
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(140, 50)) as pilot:
        await settle(app, pilot)
        await app.scan_processes(time.time())
    assert looked == [] and app.stale == {}


def test_spending_prices_each_hours_cache_writes_by_their_own_kind(tmp_path):
    ledger = Monitor(providers(), tmp_path, ledger=False, aftercare=False).ledger
    model, hour, million = "claude-opus-5-5", int(NOW // 3600), 1_000_000

    def write(at_hour, w5, w1):
        with ledger.history.connect() as db:
            db.execute(
                "INSERT INTO recent_requests VALUES ('claude', ?, '/p/s.jsonl', ?, 0, 0, ?, 0, NULL)",
                (model, at_hour * 3600 + 60, w5 + w1),
            )
            db.execute(
                "INSERT INTO token_usage (provider, model, hour, source, input, cache_read, cache_write_5m, "
                "cache_write_1h, output) VALUES ('claude', ?, ?, '/p/s.jsonl', 0, 0, ?, ?, 0)",
                (model, at_hour, w5, w1),
            )

    write(hour - 1, 0, million)
    write(hour, million, 0)
    short = ledger.prices.cost(model, 0, 0, 0, million, 0)
    long = ledger.prices.cost(model, 0, 0, 0, 0, million)
    assert long > short
    assert ledger.spend_since(hour * 3600) == [("claude", "/p/s.jsonl", pytest.approx(short))]
    assert ledger.spend_since((hour - 1) * 3600) == [("claude", "/p/s.jsonl", pytest.approx(short + long))]


async def test_pulse_has_the_row_alone_where_processes_cannot_be_listed(tmp_path, monkeypatch):
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    seed_history(monitor)
    monitor.demo_running = None
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(100, 68)) as pilot:
        await settle(app, pilot)
        assert app.plan.below and app.query_one("#pulse-below").display
        assert not app.query_one("#running").display
    monkeypatch.setattr(agents, "available", lambda: False)
    assert agents.scan() is None and monitor.running(NOW) is None and not monitor.sees_agents


def agent(pid, provider, parent=None, sessions=(), busy=False, age=HOUR):
    return agents.Agent(pid, f"boot:{pid}:1", provider, NOW - age, parent, f"dir{pid}", sessions, busy)


def test_the_tree_joins_callers_callees_subagents_and_spending():
    home = "/home/user/.claude/projects/-x"
    found = [
        agent(1, "claude", sessions=("s1",), busy=True),
        agent(2, "codex", 1, ("/c/sessions/a.jsonl", "/c/sessions/b.jsonl", "/c/sessions/c.jsonl")),
        agent(3, "claude", 2, busy=None),  # headless: the CLI gives no status
        agent(4, "agy", sessions=("conv",)),
        agent(5, "codex", busy=None),
        agent(6, "claude", 99),  # its caller is gone
    ]
    spend = [
        ("claude", f"{home}/s1.jsonl", 2.0),
        ("claude", f"{home}/s1/subagents/agent-1.jsonl", 0.5),
        ("claude", f"{home}/s1/subagents/workflows/w/agent-2.jsonl", 0.25),
        ("codex", "/c/sessions/a.jsonl", 1.0),
        ("codex", "/c/sessions/b.jsonl", 0.125),  # c is open but did nothing
        ("claude", f"{home}/other.jsonl", 9.0),  # no running process holds it
    ]
    rows = [
        ("claude", f"{home}/s1.jsonl", "claude-opus-5-6", 50.0),
        ("claude", f"{home}/s1.jsonl", "claude-haiku-5-5", 5.0),  # a title or two: not what it ran on
        ("claude", f"{home}/s1/subagents/agent-1.jsonl", "claude-haiku-5-5", 9.0),
        ("claude", f"{home}/s1/subagents/workflows/w/agent-2.jsonl", "claude-opus-5-6", 9.0),
        ("claude", f"{home}/old/subagents/agent-3.jsonl", "claude-haiku-5-5", 9.0),  # its session is older
        ("codex", "/c/sessions/c.jsonl", "gpt-6.3-astra", 9.0),
    ]
    calls = [("claude", "codex", "s1", "/c/sessions/c.jsonl")] * 3 + [("codex", "claude", "", "")]
    run = build(found, spend, calls, Models(rows))
    leaf = Node("claude", "dir3", True)
    codex = Node("codex", "dir2", False, 1.125, 2, calls=(leaf,))
    assert run.roots == (Node("claude", "dir1", True, 2.0, 1, 2, 0.75, (codex,)),)
    assert dict(run.idle) == {"agy": 1, "codex": 1, "claude": 1}
    assert (run.working, run.total) == (2, 6)
    assert dict(run.spent) == {"claude": 11.75, "codex": 1.125}  # also of the session that ended

    summary = [line.plain.split() for line in running_lines(run, 60, 20)[:2]]
    assert summary[0] == ["●", "Claude", "2", "$12", "○", "Codex", "2", "$1.1"]
    assert summary[1] == "○ idle Antigravity 1 · Claude 1 · Codex 2".split() or set(summary[1]) >= {
        "idle",
        "Codex",
    }
    tree = replace(run, calls=(), own=())
    text = [line.plain.rstrip() for line in running_lines(tree, 60, 20)]
    assert text[0].startswith("● Claude 2 $12") and text[1].startswith("○ idle  ") and len(text) == 6
    text = text[2:]
    assert text[0].startswith("● Claude  dir1") and text[0].endswith("$2.0")
    assert text[1].startswith("├─▶ ○ Codex  dir2  2 threads") and text[2] == "│   └─▶ ● Claude  dir3"
    assert text[3].startswith("└─▶ ● 2 subagents")
    assert set(run.calls) == {("claude", "codex", 3), ("codex", "claude", 1)}
    assert dict((model, n) for _, model, n in run.own) == {"claude-haiku-5-5": 2, "claude-opus-5-6": 1}
    assert run.live == {("claude", "codex"), ("codex", "claude"), ("claude", "claude")}


def test_a_call_belongs_to_the_family_of_the_model_not_of_the_cli():
    rows = [("agy", "/x/c1.db", "claude-sonnet-5-5", 9.0), ("agy", "/x/c2.db", "gemini-4-carbon", 9.0)]
    calls = [("agy", "codex", "c1", ""), ("agy", "agy", "c2", "c2"), ("claude", "claude", "", "gone")]
    run = build([], [], calls, Models(rows))
    assert run.calls == (("claude", "codex", 1),)  # Antigravity running a Claude model
    assert set(run.own) == {("agy", "gemini-4-carbon", 1), ("claude", "", 1)}


CALLS = (("claude", "codex", 14), ("codex", "claude", 2), ("agy", "claude", 6), ("claude", "agy", 3))
CALLS += (("agy", "codex", 4), ("codex", "agy", 1))
OWN = (("claude", "claude-haiku-5-5", 31), ("claude", "claude-opus-5-6", 12), ("codex", "gpt-6.1-terra", 5))


def test_running_lines_fit_any_panel():
    roots = tuple(Node("claude", "a-very-long-directory-name", True, 12.5, 1, 4, 3.0) for _ in range(6))
    run = Running(roots, (("codex", 3),), CALLS, OWN, open=(("claude", 6, 6), ("codex", 0, 3)))
    run = replace(run, spent=(("claude", 93.0),))
    for width in (20, 34, 46, 66, 99, 100, 114, 230):
        for height in range(1, 32):
            lines = running_lines(run, width, height)
            assert len(lines) <= height and all(line.cell_len <= width for line in lines), (width, height)
    text = [line.plain for line in running_lines(run, 66, 10)]
    assert text[0].split() == ["●", "Claude", "6", "$93", "○", "idle", "Codex", "3"] and text[1].strip() == ""
    assert text[2].startswith("78 calls · 7 days") and len(text) == 10
    tree = [line.plain for line in running_lines(replace(run, calls=(), own=()), 66, 6)]
    assert tree[0] == text[0] and tree[1].startswith("● Claude  a-very") and "more" in tree[5]
    assert running_lines(Running(), 40, 5)[0].plain.strip() == "No agent is running"


def picture(calls, own=(), live=(), width=62, height=8):
    return [line.plain.rstrip() for line in graph_lines(calls, own, live, width, height)]


def test_the_graph_puts_each_number_on_its_own_arrow():
    for height in (5, 6, 7, 8, 11, 16):
        rows = picture(CALLS, OWN, height=height)
        assert len(rows) == height
        assert re.fullmatch(r"Calls · 7 days +● Claude ↻ haiku-5-5 31 · (\+|opus-5-6 )12", rows[0])
        lanes, under = (
            height >= 8,
            height >= 7,
        )  # room for a lane each way, and for the own calls under the names
        base = -1 - lanes - under
        between = r"[⠁-⣿]+ 1 [⠁-⣿]+ ▶" if lanes else r"◀ 4 [⠁-⣿]+ 1 ▶"
        assert re.fullmatch(rf" {'' if under else 'gpt-6.1-terra 5 ↻ '}● GPT {between} ● Gemini", rows[base])
        if under:
            assert rows[-1] == " ↻ gpt-6.1-terra 5"
        if lanes:
            assert re.fullmatch(r" +▲ [⠁-⣿]+ 4 [⠁-⣿]+", rows[base + 1])
        middle = "\n".join(rows[1:base])
        assert sorted(re.findall(r"\d+", middle), key=int) == ["2", "3", "6", "14"], middle
        assert middle.count("▼") == middle.count("▲") == 2
        assert not re.search("[⠁-⣿]", rows[0])  # no line runs into a name
        # Each number stands left or right of the top node's middle, on the side of the node that it concerns.
        centre = rows[0].index("● Claude") + 4
        side = {m[0]: m.start() < centre for row in rows[1:base] for m in re.finditer(r"\d+", row)}
        assert side == {"14": True, "2": True, "3": False, "6": False}


def test_an_own_call_without_a_known_model_only_counts():
    call, nameless = [("agy", "codex", 7)], ("codex", "", 1)
    assert picture(call, [nameless])[-1] == " ↻ 1" and picture(call, [nameless], height=6)[-1] == " 1 ↻ ● GPT"
    both = [nameless, ("codex", "gpt-6.1-terra", 5)]
    assert picture(call, both)[-1] == " ↻ gpt-6.1-terra 5 · +1"
    assert picture(call, both, height=6)[-1] == " gpt-6.1-terra 5 · +1 ↻ ● GPT"
    assert picture(call, [nameless], height=1) == ["Calls · 7 days  Gemini → GPT 7 · GPT ↻ 1"]


def test_a_direction_without_calls_stays_as_a_faint_lane():
    def styles(*calls):
        rows = graph_lines(calls, (), {(a, b) for a, b, _ in calls}, 62, 9)[1:-1]
        drawn = [(str(x.style), row.plain[x.start]) for row in rows for x in row.spans]
        text = "".join(row.plain for row in rows)
        return {style for style, char in drawn if "⠁" <= char <= "⣿"}, text.count("▼"), text.count("▲")

    one, both = styles(("agy", "codex", 7)), styles(("agy", "codex", 7), ("codex", "agy", 3))
    assert one == ({provider_color("agy"), CAP}, 1, 0)
    there = picture([("agy", "codex", 219)], height=9)
    assert there[-2].index("▼") in range(there[-1].index("● GPT"), 62)  # right above the node it calls
    assert both == ({provider_color("agy"), provider_color("codex")}, 1, 1)


def test_lines_stay_thin():
    def dots(n):
        rows = graph_lines([("agy", "codex", n)], (), {("agy", "codex")}, 62, 9)[1:-1]
        bright = [
            char
            for row in rows
            for x in row.spans
            if str(x.style) == provider_color("agy")
            for char in row.plain[x.start : x.end]
        ]
        return sum((ord(char) - 0x2800).bit_count() for char in bright)

    assert dots(1) == dots(9)
    assert dots(100) == dots(999)
    assert 1.5 < dots(99) / dots(10) < 2.5  # double at most, however many calls


def test_the_graph_draws_only_who_takes_part():
    assert picture([], [("claude", "claude-haiku-5-5", 4)])[0].endswith("● Claude ↻ haiku-5-5 4")
    assert len(picture([], OWN[:1])) == 1
    rows = picture([("claude", "codex", 9)])
    assert "Gemini" not in "".join(rows) and "9" in "".join(rows[1:-1])
    own = [("claude", f"claude-model-{i}", 10 - i) for i in range(5)]
    assert picture([], own)[0].endswith("↻ model-0 10 · model-1 9 · +21")  # the rest in one number
    low = [("agy", "gemini-4-helium", 8), ("agy", "gemini-4-neon", 2)]
    assert picture(CALLS[:1], low)[-1].endswith(" ↻ gem-4-helium 8 · +2")
    assert picture(CALLS[:1], low, height=6)[-1].endswith("Gemini ↻ gem-4-helium 8 · +2")  # no row under it
    for size in ((MIN_WIDTH - 1, 9), (62, MIN_HEIGHT - 1)):
        (short,) = picture(CALLS[:1], OWN[:1], (), *size)
        assert short.startswith("Calls · 7 days  Claude ↻ haiku-5-5 31 · Clau")


def test_own_calls_never_squeeze_the_lines():
    own = [("claude", "claude-opus-5-6", 3), ("claude", "claude-haiku-5-5", 3), ("codex", "gpt-6.1-terra", 5)]
    for width in (46, 62, 66, 114):
        names, under = picture([("agy", "codex", 9)], own, width=width)[-2:]
        assert re.fullmatch(rf" ● Claude {{{width - 15}}}● GPT", names), names  # from edge to edge
        assert (
            under.startswith(" ↻ opus-5-6 3") and under.endswith("↻ gpt-6.1-terra 5") and len(under) < width
        )
    for width in (46, 62, 66):  # a low graph has no row under the names: they stand outside, beside them
        low = picture([("agy", "codex", 9)], own, width=width, height=6)[-1]
        assert re.fullmatch(r" .*\d ↻ ● Claude {18,}● GPT ↻ .*\d", low), low


def test_many_alike_calls_share_a_row():
    codex = [Node("codex", f"job-{i}", i == 0, 0.5) for i in range(8)]
    parent = Node("codex", "lead", True, calls=(Node("claude", "x", True),))
    run = Running((Node("agy", "paper", True, 1.0, calls=(*codex, parent)),))
    text = [line.plain.rstrip() for line in running_lines(run, 60, 20)][1:]  # under who works
    assert text[1].startswith("├─▶ ● Codex ×8  1 working") and text[1].endswith("$4.0")
    assert text[2].startswith("└─▶ ● Codex  lead") and len(text) == 4
    lead = Node("claude", "web", True, subagents=2, calls=tuple(codex[:3]))
    row = next(x for x in running_lines(Running((lead,)), 60, 9) if "2 subagents" in x.plain)
    assert provider_color("claude") in {
        str(x.style) for x in row.spans
    }  # not the colour of the calls above it
    assert "×" not in "".join(
        x.plain for x in running_lines(Running((replace(run.roots[0], calls=(*codex[:2],)),)), 60, 9)
    )


def test_the_top_seat_goes_to_whoever_calls_the_others_most():
    def seats(*calls, own=()):
        rows = picture(calls, own, height=6)
        return re.findall("Claude|GPT|Gemini", rows[0]), re.findall("Claude|GPT|Gemini", rows[-1])

    assert seats(("agy", "codex", 10), own=OWN[:2]) == (["Gemini"], ["Claude", "GPT"])
    assert seats(("codex", "claude", 3), ("claude", "codex", 2)) == (["GPT"], ["Claude"])
    assert seats(*CALLS) == (["Claude"], ["GPT", "Gemini"])


def test_an_alert_colours_only_its_tag():
    session = Session("codex", "gpt-6.3-astra", 123_000, 300.0, 0.0, 0.5)
    (_, row, *_) = PulsePanel.section_now(Pulse(insights=Insights(sessions={"codex": session})), 120, NOW)
    painted = [row.plain[x.start : x.end] for x in row.spans if " on " in str(x.style)]
    assert " on " not in str(row.style) and painted == [" CACHE COLD "]


@pytest.mark.parametrize("height", (5, 6, 7, 8, 11, 16))
def test_every_graph_fits_and_shows_each_name_count_and_arrow_in_full(height):
    names = {"claude": "● Claude", "codex": "● GPT", "agy": "● Gemini"}
    low = (
        ("claude", "claude-haiku-5-5", 31),
        ("claude", "claude-opus-5-6", 12),
        ("codex", "gpt-6.1-terra", 5),
    )
    low += (("agy", "gemini-4-helium", 8), ("agy", "gemini-4-neon", 2))
    counts = ((141, 27, 163, 94, 75, 86), (99999,) * 6)
    for picked in range(1, 64):
        for numbers in counts:
            calls = [(a, b, n) for i, ((a, b, _), n) in enumerate(zip(CALLS, numbers)) if picked >> i & 1]
            here = {name for a, b, _ in calls for name in (a, b)}
            for own in ((), low[:2], low[2:], low):
                for width in (46, 55, 62, 77, 99):
                    rows = [x.plain for x in graph_lines(calls, own, (), width, height)]
                    text, case = "\n".join(rows), (calls, own, width, height)
                    assert len(rows) <= height and all(len(row) <= width for row in rows), case
                    assert all(names[node] in text for node in here), f"{case}\n{text}"
                    due = sorted(str(n) for *_, n in calls)  # no count inside a family is one of these
                    shown = sorted(x for x in re.findall(r"\d+", text) if x in due)
                    assert shown == due, f"{case}\n{text}"
                    assert sum(text.count(a) for a in "▼▲◀▶") == len(calls), f"{case}\n{text}"
                    assert not re.search("[^ ][▼▲]|[▼▲][^ ]", text), f"{case}\n{text}"  # nothing touches them
                    for m in re.finditer("▲", rows[1]):  # under the name of the top node
                        name = re.search("● (Claude|GPT|Gemini)", rows[0])
                        assert name.start() <= m.start() < name.end(), f"{case}\n{text}"
                    for family in {f for f, *_ in own if f in here}:  # by model, or at least their sum
                        assert "↻" in text, f"{case}\n{text}"
    for width, rows in ((20, 9), (45, 9), (62, 4), (62, 1)):
        (line,) = graph_lines(CALLS, low, (), width, rows)
        assert line.cell_len <= width


def test_a_running_call_is_brighter_than_history():
    def line(live):
        rows = graph_lines([("codex", "agy", 3)], (), live, 62, 9)[1:-1]
        drawn = {str(x.style) for row in rows for x in row.spans if "⠁" <= row.plain[x.start] <= "⣿"}
        return drawn - {CAP}  # the lane of the other direction

    assert line({("codex", "agy")}) != line(set()) == line({("agy", "codex")})
    assert len(line(set())) == 1


def test_a_call_counts_once_per_process(tmp_path, monkeypatch):
    found = [agent(1, "claude"), agent(2, "codex", 1), agent(3, "agy", 1, age=1.0)]  # 3 just forked
    calls = new_calls(found, NOW)
    assert calls == [("boot:2:1", NOW - HOUR, "claude", "codex", "", "")]
    first = Monitor(providers(), tmp_path, ledger=False, aftercare=False).history
    second = Monitor(providers(), tmp_path, ledger=False, aftercare=False).history
    for history in (first, first, second):  # two looks, and a second board
        history.note_calls(calls)
    assert second.calls_since(NOW - DAY) == [("claude", "codex", "", "")]
    found = [agent(1, "claude", sessions=("s1",)), agent(2, "codex", 1, ("a", "b"))]  # known a moment later
    second.note_calls(new_calls(found, NOW))
    first.note_calls(calls)  # a board that still sees no session does not erase it
    assert second.calls_since(NOW - DAY) == [("claude", "codex", "s1", "a")]  # "b" is a subagent inside it
    assert second.calls_since(NOW) == []
    with (
        monkeypatch.context() as m
    ):  # the same process, dated a little differently by the next look: no write
        m.setattr(second, "connect", lambda: pytest.fail("wrote a call it already knows"))
        second.note_calls([(k, at + 0.3, *rest) for k, at, *rest in new_calls(found, NOW)])
    second.record([], NOW + 40 * DAY)  # kept for 30 days, whether or not new calls come
    assert second.calls_since(0) == []


def test_the_names_of_the_programs():
    assert agents.NAMES == {"claude": "claude", "codex": "codex", "agy": "agy", "agy-bin": "agy"}


@pytest.mark.skipif(not agents.available(), reason="needs /proc")
def test_a_scan_finds_a_real_call_and_ignores_what_rota_starts(tmp_path, monkeypatch):
    # A board open for a day under WSL, where the wall time of the boot moves: what it read then is an hour off.
    monkeypatch.setattr(procs, "_boot_time", lambda: time.time() + HOUR)
    # Names that only this run knows: a board that is open on this machine would count real ones as real calls.
    mark = f"{os.getpid()}"
    claude, codex, agy = (tmp_path / f"{x}{mark}" for x in ("cl", "co", "ag"))
    monkeypatch.setattr(agents, "NAMES", {claude.name: "claude", codex.name: "codex", agy.name: "agy"})
    for path, real in ((claude, "sh"), (tmp_path / "rota", "sh"), (codex, "sleep"), (agy, "sleep")):
        shutil.copy(Path(shutil.which(real)).resolve(), path)
    if subprocess.run([codex, "0"]).returncode:
        pytest.skip("sleep is a multi-call binary here")
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(tmp_path)}
    script = f"{codex} 30 & {agy} 30 & {tmp_path}/rota -c '{codex} 30 & wait' & wait"
    caller = subprocess.Popen([claude, "-c", script], cwd=tmp_path, env=env, start_new_session=True)
    try:
        for _ in range(50):
            here = [a for a in agents.scan() if a.place == tmp_path.name]
            if sorted(a.provider for a in here) == ["agy", "claude", "codex", "codex"]:
                break
            time.sleep(0.1)
        parents = [a.parent for a in here if a.provider == "codex"]
        assert sorted(parents, key=bool) == [None, caller.pid]  # the one started through rota has no caller
        assert [a.parent for a in here if a.provider == "agy"] == [caller.pid]
        assert all(abs(a.started - time.time()) < 60 for a in here)
        monkeypatch.setenv("HOME", str(tmp_path))  # the name of a home is that of its user
        assert [a.place for a in agents.scan() if a.pid == caller.pid] == ["~"]
        link = tmp_path.with_name(tmp_path.name + "-link")
        link.symlink_to(tmp_path)
        monkeypatch.setenv("HOME", str(link))
        assert [a.place for a in agents.scan() if a.pid == caller.pid] == ["~"]
        dead = subprocess.Popen([codex, "0"])  # exited, not reaped yet
        time.sleep(0.3)
        assert dead.pid not in {a.pid for a in agents.scan()}
        dead.wait()
    finally:
        os.killpg(caller.pid, 9)
        caller.wait()


def test_a_coupon_close_to_its_expiry_turns_amber():
    def amber(value, hours, density):
        b = Benefit("Reset coupons", value, expires_at=time.time() + hours * HOUR)
        # A one-line card has room for the coupon only when there are no windows to show.
        windows = () if density == "micro" else (Window("weekly", "Weekly", 5.0, NOW + DAY),)
        data = card("1", *windows, benefits=(b,))
        lines = card_lines(data, 90, density, NOW)
        spans = [(line.plain[x.start : x.end], str(x.style)) for line in lines for x in line.spans]
        return any(style == WARN and (text.startswith("⟲") or "available" in text) for text, style in spans)

    for density in ("full", "roomy", "compact", "dense", "micro"):
        assert amber("1 available", 30, density), density
        assert not amber("1 available", 72, density) and not amber("0 available", 30, density)


def test_an_early_reset_is_said_beside_the_usage_line_for_a_day():
    weekly = Window("weekly", "Weekly", 0.0, NOW + 7 * DAY)  # unused since, so its reset time drifts
    short = Window("fiveHour", "5 hour", 0.0, NOW + HOUR)
    event = (NOW - HOUR, NOW + 2 * DAY, 79.3)
    gift = [
        replace(card("1", short, weekly), early=((NOW - HOUR, NOW + HOUR, 90.0), event)),
        replace(card("2", weekly), early=((NOW - 2 * HOUR, NOW + 2 * DAY, 17.0),)),
        replace(card("3", weekly), early=(None,)),
        replace(card("4", weekly, disabled=True), early=(event,)),
        card("5", weekly),  # a card built without history
    ]
    stay = SimpleNamespace(reason="Usage 2% · below the 90% threshold", target=None)
    move = SimpleNamespace(reason="Usage 95% reached the 90% threshold", target="2")
    full = panel_footer(gift, stay, NOW, 110).plain
    assert full.startswith("Early reset 1h ago · ")
    assert full.endswith(f" · #1 was 79%, #2 was 17% · {stay.reason}")
    assert panel_footer(gift, stay, NOW, 45).plain == "Early reset 1h ago · Usage 2%"
    assert panel_footer(gift, stay, NOW, 20).plain == "Early reset 1h ago"
    assert panel_footer(gift, stay, NOW - 0.5 * HOUR, 20).plain == "Early reset <1h ago"
    for width in (20, 34, 110):  # a switch that is due matters more
        assert panel_footer(gift, move, NOW, width).plain == move.reason
        assert panel_footer(gift, move, NOW, width, reason=False).plain == ""
    assert panel_footer(gift, stay, NOW + 26 * HOUR, 90).plain == stay.reason


def test_the_legend_never_parts_a_symbol_from_its_meaning():
    for width in (30, 60, 80, 120, 200):
        lines = legend_lines(width)
        assert all(len(line) <= width for line in lines)
        assert " · ".join(lines) == " · ".join(legend_lines(1000))
    assert any("! >=95%" in line for line in legend_lines(80))
    assert "┃ time passed" in " · ".join(legend_lines(80))


async def test_an_early_reset_fits_the_real_panel_even_when_its_pool_is_hidden(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)

    def reset_early():
        """As if the limits had been reset early; a reading that comes in later would undo it."""
        now = time.time()
        for data in app._full_data.values():
            if data.account.provider == "agy":
                data.early = tuple((now - HOUR, now + DAY, 60.0) for _ in data.account.windows)
        app.data["agy"] = [replace(d, early=()) for d in app.data["agy"]]
        app.policy = replace(app.policy, threshold=99.9)  # the demo has a switch due, which hides the news
        app.apply_styles(app.plan, app.visible_states())

    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        for size in ((80, 24), (140, 40), (238, 50)):
            await pilot.resize_terminal(*size)
            for _ in range(50):  # a busy machine takes longer to lay it out again
                reset_early()
                await pilot.pause(0.1)
                rows = [
                    "".join(seg.text for seg in strip) for strip in app.screen._compositor.render_strips()
                ]
                said = [r for r in rows if "Early reset 1h ago" in r]
                if said and app.size == size:
                    break
            assert said and all("…" not in r.split("Early reset")[1].split("╯")[0] for r in said), size


def test_a_full_limit_of_one_model_does_not_spend_credits():
    now, extra = time.time(), (Benefit("Extra usage", "4.20 / 30 USD"),)
    a = replace(card("1", benefits=extra, active=True).account, provider="claude", observed_at=now)
    week, fable = (
        Window("sevenDay", "Weekly", 20.0, now + DAY),
        Window("scoped:Fable", "Fable", 100.0, now + DAY),
    )
    assert spending(replace(a, windows=(week, fable)), now) is None
    assert spending(replace(a, windows=(replace(week, used=100.0), fable)), now) == "Extra usage"


def test_credits_turn_amber_only_while_the_account_in_use_spends_them():
    def amber(used, *benefits, active=True, density="full"):
        benefits = tuple(Benefit(label, value) for label, value in benefits)
        a = replace(
            card("1", Window("w", "5 hour", used, NOW + HOUR), benefits=benefits).account, active=active
        )
        a = replace(
            a, observed_at=time.time(), windows=(replace(a.windows[0], resets_at=time.time() + HOUR),)
        )
        data = CardData(a, (Estimate(None, "?"),), ((),))
        spans = [
            (x.plain[y.start : y.end], str(y.style))
            for x in card_lines(data, 90, density, time.time())
            for y in x.spans
        ]
        return [
            text
            for text, style in spans
            if WARN in style and text[:1] in "¤◈+" or WARN in style and " / " in text
        ]

    included, pool = (
        ("Included credits", "367.1 / 7000 · @ 01/01"),
        ("Credits", "available · balance not disclosed"),
    )
    assert amber(100.0, pool, included)[-1].startswith("367.1 / 7000")
    assert amber(100.0, pool, included, density="compact") == ["◈ 6,633"]
    assert amber(100.0, ("Credits", "125.5"))
    for quiet in (
        amber(99.6, pool, included),  # the plan still pays
        amber(100.0, pool, included, active=False),
        amber(100.0, ("Credits", "0")),
        amber(100.0, ("Credits", "none")),
        amber(100.0, ("Included credits", "7000 / 7000")),
        amber(100.0, included, ("Credit status", "limit reached")),
    ):
        assert quiet == []


def test_the_day_of_a_call_counts_and_the_best_one_is_kept():
    noon = datetime(2027, 1, 15, 12).timestamp()
    rows = [("agy", "/conversations/c1.db", "claude-opus-5-6", 9)]
    rows += [("claude", f"/p/s1/subagents/{x}.jsonl", "claude-haiku-5-5", 1) for x in "abcd"]
    starts = {
        rows[1][1]: noon - HOUR,
        rows[2][1]: noon - 3 * DAY,
        rows[3][1]: noon - 3 * DAY,
    }  # the 4th is older
    models = Models(rows, starts)
    calls = [
        (noon - 60, "claude", "codex", "", "", "k1"),
        (noon - 20 * HOUR, "agy", "codex", "c1", "", "k2"),  # yesterday, and by a Claude model
        (noon - 21 * HOUR, "", "codex", "", "", "k3"),
        (noon - 3 * DAY, "codex", "agy", "", "", "k4"),
    ]
    t = tally(calls, models, noon)
    assert (t.today, t.best) == (2, 3)
    assert datetime.fromtimestamp(t.best_day).day == 12
    assert t.recent == {("claude", "codex")}
    assert t.fresh == (("k1", ("claude", "codex")),)
    assert tally([], Models(), noon) == Tally()
    shown = build([], [], [c[1:5] for c in calls], models)
    assert shown.made == 7 and dict(((a, m), n) for a, m, n in shown.own)["claude", "claude-haiku-5-5"] == 3


def test_a_call_is_new_by_its_id():
    def at(*fresh, calls=()):
        return Running(calls=calls, tally=Tally(fresh=tuple(fresh)))

    one, two = ("k1", ("agy", "codex")), ("k2", ("agy", "codex"))
    assert arrived({"k1"}, at(one, two)) == {("agy", "codex"): 1}  # also when another call left the week
    assert arrived({"k1"}, at(("k1", ("claude", "codex")))) == {}  # its model became known: no new call
    assert arrived({"k1"}, at(one, calls=(("agy", "codex", 9),))) == {}  # an old session was found
    assert arrived(set(), None) == {}


def test_the_start_of_a_subagent_is_its_first_request_ever(tmp_path):
    ledger = Monitor(providers(), tmp_path, ledger=False, aftercare=False).ledger
    now, name = 1_800_001_800.0, "/p/s1/subagents/{}.jsonl".format
    with ledger.history.connect() as db:
        for x, hours in (("old", (200, 1)), ("exact", (2,)), ("hour", (100,))):
            for h in hours:
                row = ("claude", "m", int((now - h * HOUR) // 3600), name(x), 1, 0, 0, 0, 1)
                db.execute("INSERT INTO token_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
        request = ("claude", "m", name("exact"), now - 2 * HOUR + 60, 1, 0, 0, 1)
        columns = "(provider, model, source, ts, input, cache_read, cache_write, output)"
        db.execute(f"INSERT INTO recent_requests {columns} VALUES (?, ?, ?, ?, ?, ?, ?, ?)", request)
    rows, starts = ledger.models_since(now - 7 * DAY)
    assert {source for _, source, *_ in rows} == {name("old"), name("exact"), name("hour")}
    assert starts == {name("exact"): now - 2 * HOUR + 60, name("hour"): (now - 100 * HOUR) // 3600 * 3600}


def bright(lines, right=0):
    """(column, row) of the cells of lines that shine most, from column `right` on."""
    out = {}
    for y, line in enumerate(lines):
        for x, char in enumerate(line.plain):
            if x >= right and 0x2800 < ord(char) < 0x2900:
                out[x, y] = sum(line.get_style_at_offset(CONSOLE, x).color.triplet)
    return [cell for cell, v in out.items() if v == max(out.values())]


def test_a_wave_runs_from_the_caller_to_the_one_called():
    """Gemini stands on top, Claude below at the left and GPT at the right."""
    calls, pair = (("agy", "codex", 9), ("agy", "claude", 5)), ("agy", "codex")

    def frame(motion=None):
        return graph_lines(calls, (), frozenset({pair}), 66, 11, motion=motion)

    still = frame()
    waves = [bright(frame(Motion(beat=beat)), right=34) for beat in (5, 25, 60)]
    columns, rows = ([sum(c[k] for c in wave) / len(wave) for wave in waves] for k in (0, 1))
    assert columns == sorted(set(columns)) and rows == sorted(set(rows))
    assert frame(Motion(beat=500.0)) == still  # it has passed
    flow = [frame(Motion(flow, frozenset({pair}))) for flow in (4, 10)]
    assert bright(flow[0]) != bright(flow[1])
    assert all(x > 33 for lines in flow for x, _ in bright(lines))  # only where such a call runs
    assert [line.plain for line in flow[0]] == [line.plain for line in still]
    assert frame() == still  # a frame leaves the picture as it was


def test_a_new_call_is_written_on_its_line_and_then_the_count():
    calls, pair = (("agy", "codex", 219), ("agy", "claude", 5)), ("agy", "codex")

    def text(left, n=1):
        lines = graph_lines(calls, (), frozenset(), 66, 11, motion=Motion(new={pair: (n, left)}))
        return "\n".join(line.plain for line in lines)

    assert " +1 " in text(0.9) and "219" not in text(0.9)
    assert "219" in text(0.4) and "+1" not in text(0.4)
    assert "+1234"[:5] in text(0.9, 1234)  # never wider than the place of the count
    low = graph_lines(
        (("claude", "codex", 14), ("codex", "claude", 3), ("agy", "claude", 40)), (), frozenset(), 60, 5
    )
    assert {line.cell_len for line in low} == {60}


def test_the_score_stands_between_the_lines_or_in_the_title():
    day = datetime(2027, 1, 12, 9).timestamp()
    calls = (("agy", "codex", 400), ("agy", "claude", 300))
    running = Running(calls=calls, own=(("agy", "a", 15),), tally=Tally(15, 522, day))
    assert [line.plain for line in score_lines(running)] == [
        "╺━┓ ╺┓  ┏━╸    ",
        "  ┃  ┃  ┗━┓    ",
        "  ╹ ╺┻╸ ╺━┛    ",
        "calls in 7 days",
    ]
    assert [line.plain.strip() for line in day_lines(running)] == ["+15 today", "best day 522 · 01/12"]
    record = replace(running, tally=Tally(523, 522, day))
    assert day_lines(record)[1].plain == "BEST DAY THIS WEEK" and day_lines(Running()) == []
    text = [line.plain for line in running_lines(running, 114, 15)]
    rows = {
        words: next(y for y, line in enumerate(text) if words in line)
        for words in ("╹ ╺┻╸ ╺━┛", "calls in 7", "+15")
    }
    assert rows["╹ ╺┻╸ ╺━┛"] + 1 == rows["calls in 7"]
    at = text[rows["calls in 7"]].index("calls in 7"), text[rows["+15"]].index("+15")
    assert at[0] < 57 < at[1] and not any("7 days ·" in line or "calls · 7" in line for line in text)
    low = [line.plain for line in running_lines(running, 66, 8)]  # no room between the lines
    assert low[0].rstrip().endswith("+15 today") and any(
        line.startswith("715 calls · 7 days") for line in low
    )


def test_a_text_in_the_graph_touches_no_line():
    calls = (("agy", "codex", 306), ("agy", "claude", 273), ("claude", "codex", 31), ("codex", "agy", 4))
    for width in range(60, 151, 6):
        for height in range(9, 17):
            what = (calls, (), frozenset(), width, height, frozenset(), "Calls")
            rows = [line.plain for line in graph_lines(*what)]
            for size in ((15, 4), (22, 2)):
                for left in (True, False):
                    place = graph_room(*what, size, left)
                    if place is None:
                        continue
                    x, y = place
                    assert (x + size[0] < width / 2) == left and x > 0 and x + size[0] < width
                    assert x >= 2 and all(
                        row[x - 2 : x + size[0] + 2].strip() == "" for row in rows[y : y + size[1]]
                    )
            if width >= 90 and height >= 12:  # then a row above and below stays free as well
                assert graph_room(*what, (15, 4), True) and graph_room(*what, (22, 2), False), (width, height)
                x, y = graph_room(*what, (15, 4), True)
                assert all(row[x - 3 : x + 18].strip() == "" for row in rows[y : y + 4]), (width, height)


class Board:
    """The demo with a clock of its own for the panel's movement."""

    def __init__(self, tmp_path, monkeypatch, live=(), animations="full"):
        monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
        seed_history(monitor)
        monitor.demo_running = replace(monitor.demo_running, live=frozenset(live))
        monkeypatch.setattr("rota.ui.app.DEMO_CALL_S", 10_000)
        self.app = MonitorApp(monitor, demo=True)
        self.app.animation_level = animations
        self.now = 1000.0
        monkeypatch.setattr("rota.ui.running_view.time", SimpleNamespace(monotonic=lambda: self.now))

    @property
    def panel(self):
        return self.app.query_one(RunningPanel)

    @property
    def runs(self):
        return self.panel._frames._active.is_set()

    def painted(self):
        width, height = self.panel._room
        return [self.panel.render_line(y).text for y in range(height)]

    def settle(self):
        """Past every movement."""
        self.now += 60
        self.panel._beat = self.now - 5
        self.panel.step()

    def differs(self):
        """Characters on the screen that are not those of the panel at rest."""
        width, height = self.panel._room
        rest = [line.plain.ljust(width) for line in self.panel.lines(width, height)]
        rest += [" " * width] * (height - len(rest))
        return sum(a != b for x, y in zip(self.painted(), rest) for a, b in zip(x, y))


def drive(board, steps, size=(238, 50)):
    async def run():
        async with board.app.run_test(size=size) as pilot:
            await pilot.pause()
            await board.app.workers.wait_for_complete()  # the first reading changes the layout once more
            await pilot.pause(0.1)
            await steps(pilot)

    asyncio.run(run())


@pytest.mark.parametrize("size", [(238, 50), (120, 50)])
@pytest.mark.parametrize("animations", ["full", "none"])
def test_a_new_call_climbs_from_the_old_number(tmp_path, monkeypatch, animations, size):
    board = Board(tmp_path, monkeypatch, {("claude", "claude")}, animations)  # such a call has no line

    async def steps(pilot):
        board.settle()
        assert not board.runs and board.differs() == 0
        app, before = board.app, board.app.agents.made
        many = replace(app.agents, calls=(("claude", "codex", 34), *app.agents.calls[1:]))
        fresh = tuple((f"n{i}", ("claude", "codex")) for i in range(20))
        app.show_agents(replace(many, tally=replace(many.tally, fresh=fresh)))
        board.painted()
        if animations == "none":
            assert board.panel._frame() is None and not board.runs and board.differs() == 0
            return
        numbers = []
        for passed in (0.0, 0.3, 0.6, 2.0):
            board.now = 1060.0 + passed
            numbers.append(board.panel._frame()[1])
        assert numbers[0] == before == 72 and numbers == sorted(numbers) and numbers[-1] == 92
        board.now = 1060.0
        board.panel.refresh()
        first = "\n".join(board.painted())
        assert " +20 " in first or "+2" in first
        assert "92 calls" not in first and ("72 calls" in first) == (size[0] == 120)  # never the end first
        assert board.runs
        board.settle()
        assert not board.runs and board.differs() == 0

    drive(board, steps, size)


def test_the_clock_stands_still_while_no_graph_is_in_sight(tmp_path, monkeypatch):
    board = Board(tmp_path, monkeypatch, {("claude", "codex")})

    async def steps(pilot):
        board.panel.wake()
        assert board.runs
        for key, back in (("u", "u"), ("g", "gg"), ("i", "escape")):
            await pilot.press(key)
            await pilot.pause(0.3)
            board.panel.step()
            board.panel.wake()
            assert not board.runs, key
            for k in [back] if len(back) > 2 else back:
                await pilot.press(k)
                await pilot.pause(0.1)
            await pilot.pause(0.2)
            board.panel.wake()  # looked at every second
            assert board.runs, key
        await pilot.resize_terminal(80, 20)
        await pilot.pause(0.3)
        board.panel.step()
        board.panel.wake()
        assert not board.runs

    drive(board, steps)


def test_what_is_painted_always_fits_the_layout_of_the_moment(tmp_path, monkeypatch):
    """Moving or not, every paint shows one state: at most a count differs from the panel at rest."""
    board = Board(tmp_path, monkeypatch, {("claude", "codex")})

    async def steps(pilot):
        app = board.app
        for change in ("call", "claude", "all", "attention", (120, 50), (238, 50)):
            if change == "call":
                app.demo_call()
            elif change == "attention":
                app.stale = {"codex": Stale(provider=NOW, switched_at=NOW, procs=[SimpleNamespace(pid=1)])}
                app.update_below()
            elif isinstance(change, tuple):
                await pilot.resize_terminal(*change)
            else:
                app.filter = change
                app.arrange()
                app.update_below()
            for _ in range(3):
                assert board.differs() <= 12, change
                assert "\n".join(board.painted()).count("7 days") <= 2, change
                await pilot.pause(0.02)
                board.now += 0.1
                board.panel.step()

    drive(board, steps)


def test_a_filter_also_filters_the_movement(tmp_path, monkeypatch):
    board = Board(tmp_path, monkeypatch, {("agy", "codex")})

    async def steps(pilot):
        board.settle()
        app = board.app
        app.filter = "claude"
        app.arrange()
        app.update_below()
        board.painted()
        assert board.panel._frame() is None  # only a call that is not shown runs
        calls = tuple((a, b, n + 3 * ((a, b) == ("agy", "codex"))) for a, b, n in app.agents.calls)
        fresh = tuple((f"n{i}", ("agy", "codex")) for i in range(3))
        app.show_agents(replace(app.agents, calls=calls, tally=replace(app.agents.tally, fresh=fresh)))
        board.painted()
        assert board.panel._frame() is None
        before = only(app.agents, "claude").made
        calls = tuple((a, b, n + 20 * ((a, b) == ("claude", "codex"))) for a, b, n in app.agents.calls)
        fresh = (*fresh, *((f"m{i}", ("claude", "codex")) for i in range(20)))
        app.show_agents(replace(app.agents, calls=calls, tally=replace(app.agents.tally, fresh=fresh)))
        board.painted()
        motion, number, _ = board.panel._frame()
        assert set(motion.new) == {("claude", "codex")} and number == before

    drive(board, steps)


def test_a_look_that_changes_no_layout_repaints_only_the_panel(tmp_path, monkeypatch):
    board = Board(tmp_path, monkeypatch)

    async def steps(pilot):
        arranged = []
        monkeypatch.setattr(board.app, "arrange", lambda: arranged.append(1))
        board.app.demo_call()
        assert arranged == []
        board.app.show_agents(replace(board.app.agents, calls=(), own=()))  # the tree alone needs fewer rows
        assert arranged == [1]

    drive(board, steps)


def test_a_frame_repaints_only_the_graph_and_the_number(tmp_path, monkeypatch):
    board = Board(tmp_path, monkeypatch, {("claude", "codex")})

    async def steps(pilot):
        panel, asked = board.panel, []
        board.settle()
        panel.refresh()
        board.painted()
        monkeypatch.setattr(type(panel).__mro__[1], "refresh", lambda self, *r, **k: asked.append(r))
        board.now += 0.1
        panel.step()
        (regions,) = asked
        graph = panel._graph
        assert regions and all((r.x, r.width, r.height) == (graph.x, graph.width, 1) for r in regions)
        assert len({r.y for r in regions}) < graph.height  # one line runs: not every row has a part of it
        panel.step()
        assert len(asked) == 1  # the same moment again

    drive(board, steps)


def test_the_graph_takes_the_rows_there_are():
    many = tuple(Node("codex", f"p{i}", True, 1.0) for i in range(8))
    running = Running(many, calls=(("agy", "codex", 9), ("agy", "claude", 5)), open=(("codex", 8, 8),))
    running = replace(running, spent=(("codex", 8.0),))
    for rows, graph in ((10, 8), (14, 12), (30, 16)):
        text = [line.plain for line in running_lines(running, 110, rows)]
        assert text[0].split() == ["●", "Codex", "8", "$8.0"] and len(text) == min(rows, graph + 2)
    alone = Running(many, own=(("agy", "gemini-4-carbon", 5),))  # one family: its graph is one row
    text = [line.plain for line in running_lines(alone, 54, 10)]
    assert sum("Codex  p" in line for line in text) == 8 and "more" not in "".join(text)


def test_the_panel_forgets_ids_that_cannot_come_back(tmp_path, monkeypatch):
    board = Board(tmp_path, monkeypatch)

    async def steps(pilot):
        app = board.app
        for n in range(4):
            fresh = tuple((f"{n}-{i}", ("claude", "codex")) for i in range(50))
            app.show_agents(replace(app.agents, tally=replace(app.agents.tally, fresh=fresh)))
        assert board.panel._known == {f"3-{i}" for i in range(50)}

    drive(board, steps)


def test_a_device_that_comes_adds_its_week_at_once(tmp_path, monkeypatch):
    board = Board(tmp_path, monkeypatch)

    async def steps(pilot):
        board.settle()
        app, before = board.app, board.app.agents.made
        calls = (("claude", "codex", 14 + 107 + 1), *app.agents.calls[1:])
        fresh = (("mine", ("claude", "codex")),)  # one call here, in the same look that brought the device
        app.show_agents(replace(app.agents, calls=calls, tally=replace(app.agents.tally, fresh=fresh)))
        board.painted()
        numbers = []
        for passed in (0.0, 0.3, 2.0):
            board.now += passed
            numbers.append(board.panel._frame()[1])
        assert numbers[0] == before + 107 and numbers[-1] == before + 108
        # A device may claim more new calls than it has: the number stays one.
        fresh = tuple((f"n{i}", ("claude", "codex")) for i in range(9))
        few = Running(calls=(("claude", "codex", 1),), own=(("claude", "", 1),))
        app.show_agents(replace(few, tally=replace(few.tally, fresh=fresh)))
        board.painted()
        assert board.panel._frame()[1] == 0 and board.painted()

    drive(board, steps)


def test_both_panels_are_measured_as_wide_as_they_are_drawn(tmp_path, monkeypatch):
    board, asked = Board(tmp_path, monkeypatch), {}
    needed, lines = PulsePanel.rows_needed, RunningPanel.lines

    def rows_needed(data, width, room):
        asked["pulse"] = width
        return needed(data, width, room)

    def panel_lines(self, width, height):
        asked["running"] = width
        return lines(self, width, height)

    monkeypatch.setattr(PulsePanel, "rows_needed", staticmethod(rows_needed))
    monkeypatch.setattr(RunningPanel, "lines", panel_lines)

    async def steps(pilot):
        for width in (237, 238, 239, 240):
            await pilot.resize_terminal(width, 50)
            await pilot.pause(0.2)
            pulse = board.app.query_one("#pulse-below")
            assert pulse.display
            assert asked == {"running": board.panel.content_size.width, "pulse": pulse.content_size.width}

    drive(board, steps)


def test_a_graph_without_lines_does_not_start_the_clock(tmp_path, monkeypatch):
    board = Board(tmp_path, monkeypatch)
    board.app.monitor.demo_running = Running(own=(("claude", "claude-haiku-5-5", 6), ("codex", "gpt-6", 5)))
    board.app.agents = board.app.monitor.demo_running

    async def steps(pilot):
        board.settle()
        board.painted()
        assert board.panel._graph is not None
        board.now += 60
        board.panel.wake()
        assert not board.runs

    drive(board, steps)


def test_a_frame_never_mixes_two_filters(tmp_path, monkeypatch):
    """The layout for a new filter is made a little later: until then the frames keep to the old one."""
    board = Board(tmp_path, monkeypatch, {("claude", "codex"), ("agy", "claude")})

    async def steps(pilot):
        for before, after in (("all", "agy"), ("agy", "codex"), ("codex", "all")):
            board.app.filter = before
            board.panel.refresh()
            board.painted()
            board.app.filter = after
            board.now += 0.1
            board.panel.step()
            assert board.panel._frame()[1] == only(board.app.agents, before).made
            board.app.filter = before
            assert board.differs() == 0, (before, after)

    drive(board, steps)


@pytest.mark.parametrize("size", [(238, 50), (120, 50)])
def test_a_mouse_selection_finds_its_characters_while_the_graph_moves(tmp_path, monkeypatch, size):
    """Every character on the screen has the place it has in the text that is copied, also while the number gets a
    digit more."""
    board = Board(tmp_path, monkeypatch, {("claude", "codex")})
    start = board.app.monitor.demo_running
    calls = (("claude", "codex", 14 + 99 - start.made), *start.calls[1:])
    board.app.agents = replace(start, calls=calls)

    async def steps(pilot):
        panel = board.panel
        assert board.app.agents.made == 99
        board.painted()
        board.app.demo_call()
        text = board.painted()
        assert panel._frame()[1] == 99 and board.app.agents.made >= 100  # one call more, or three
        assert board.differs() > 0
        copied = [line.plain for line in panel.lines(*panel._room)]
        for y, line in enumerate(copied):
            x = 0
            for piece in panel.render_line(y):
                assert piece.style.meta["offset"] == (x, y)
                x += len(piece.text)
            for words in ("calls in 7 days", "calls · 7 days", "haiku-5-5", "today", "● Gemini", "GPT"):
                assert line.find(words) == text[y].find(words), words
        assert "7 days" in "".join(text)

    drive(board, steps, size)


def test_a_position_counts_characters_and_not_cells():
    strip = _strip(Text().append("한글", "#112233").append(" dir", "#445566"), 12, 3, 5)
    assert [(p.text, p.style.meta["offset"]) for p in strip] == [
        ("한글", (5, 3)),
        (" dir", (7, 3)),
        ("    ", (11, 3)),
    ]
    assert strip.cell_length == 12


def test_a_row_with_styles_over_each_other_is_painted_once():
    row = Text("Codex 8 requests → restart them", style="bold")
    row.stylize("#112233", 0, 20)
    row.stylize("#445566", 17, 31)
    strip = _strip(row, 40, 0)
    assert strip.text == row.plain.ljust(40) and strip.cell_length == 40 == sum(p.cell_length for p in strip)
    styles = {p.text.strip(): p.style for p in strip if p.text.strip()}
    assert styles["Codex 8 requests"].color.name == "#112233" and styles["→ r"].color.name == "#445566"
    assert all(style.bold for style in styles.values())
    billed = SimpleNamespace(billed=[("#1 a", 8, 0.0)], active_slot="2")
    stale = Stale("codex", NOW, (SimpleNamespace(role="codex"),))
    for width in range(24, 80):
        for line in attention({"codex": billed}, {"codex": stale}, width):
            assert _strip(line, width, 0).text == line.plain.ljust(width)


def test_the_number_lights_up_with_a_new_call():
    running = Running(calls=(("claude", "codex", 7),), own=())
    for glow, color in ((1.0, OK), (0.0, FG)):
        first = _strip(score_lines(running, 5, glow)[0], 60, 0)._segments[0]
        assert first.text.startswith("┏━╸") and first.style.color.name == color
