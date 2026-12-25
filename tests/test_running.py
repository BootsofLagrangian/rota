"""The Running now panel, and the layout that puts it, and Pulse, under cards laid side by side."""

import os
import shutil
import subprocess
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from rota.domain.forecast import Estimate
from rota.domain.insights import Insights, Misbilled
from rota.domain.models import Account, Benefit, Window
from rota.domain.pulse import Pulse
from rota.domain.running import Node, Running, build, new_calls
from rota.engine.monitor import Monitor
from rota.engine.replay import pack, unpack
from rota.providers.builtin import benefits_from_usage
from rota.providers.demo import providers, seed_history
from rota.system import agents
from rota.system.procs import Stale
from rota.ui import AccountCard, CardData, MonitorApp, PulsePanel, running_lines
from rota.ui.cards import card_lines, legend_lines, panel_footer
from rota.ui.running_view import attention, call_lines, only
from rota.ui.theme import WARN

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
        assert "Claude  web" in text and "└─▶ 3 subagents" not in text and "● 3 subagents" in text
        await pilot.click("#filter-agy")
        await settle(app, pilot)
        text = app.query_one("#running").render().plain
        assert "Antigravity  notes" in text and "web" not in text and "Codex" not in text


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
    run = build(found, spend, [("claude", "codex", 3)])
    leaf = Node("claude", "dir3", True)
    codex = Node("codex", "dir2", False, 1.125, 2, calls=(leaf,))
    assert run.roots == (Node("claude", "dir1", True, 2.0, 1, 2, 0.75, (codex,)),)
    assert dict(run.idle) == {"agy": 1, "codex": 1, "claude": 1}
    assert (run.working, run.total) == (2, 6)

    text = [line.plain.rstrip() for line in running_lines(run, 60, 20)]
    assert text[0].startswith("● Claude  dir1") and text[0].endswith("$2.0")
    assert text[1].startswith("├─▶ ○ Codex  dir2  2 threads") and text[2] == "│   └─▶ ● Claude  dir3"
    assert text[3].startswith("└─▶ ● 2 subagents")
    assert text[4] == "○ idle  Antigravity 1 · Codex 1 · Claude 1"
    assert text[-2:] == ["Calls · 7 days", "Claude ─── 3 ─▶ Codex"]
    assert only(run, "agy").roots == () and only(run, "codex").roots == run.roots
    assert (only(run, "agy").working, only(run, "agy").total) == (0, 1)


def test_running_lines_fit_any_panel():
    roots = tuple(Node("claude", "a-very-long-directory-name", True, 12.5, 1, 4, 3.0) for _ in range(6))
    calls = (("claude", "codex", 14), ("claude", "agy", 3), ("agy", "claude", 6))
    run = Running(roots, (("codex", 3),), calls, (("claude", 6, 6), ("codex", 0, 3)))
    for width in (20, 34, 66, 114):
        for height in range(1, 30):
            lines = running_lines(run, width, height)
            assert len(lines) <= height and all(line.cell_len <= width for line in lines), (width, height)
    short = [line.plain for line in running_lines(run, 66, 5)]
    assert "+9 more" in short[3] and short[4].startswith("○ idle")
    assert [x.plain.rstrip() for x in call_lines(calls, 60, 4)][1:] == [
        "Claude      ─┬─ 14 ─▶ Codex",
        "             └─  3 ─▶ Antigravity",
        "Antigravity ───  6 ─▶ Claude",
    ]
    assert "Claude → Codex 14 · Antigravity → Claude 6" in call_lines(calls, 90, 1)[0].plain
    assert running_lines(Running(), 40, 5)[0].plain.strip() == "No agent is running"


def test_a_call_counts_once_per_process(tmp_path):
    found = [agent(1, "claude"), agent(2, "codex", 1), agent(3, "agy", 1, age=1.0)]  # 3 just forked
    calls = new_calls(found, NOW)
    assert calls == [("boot:2:1", NOW - HOUR, "claude", "codex")]
    first = Monitor(providers(), tmp_path, ledger=False, aftercare=False).history
    second = Monitor(providers(), tmp_path, ledger=False, aftercare=False).history
    for history in (first, first, second):  # two looks, and a second board
        history.note_calls(calls)
    assert second.calls_since(NOW - DAY) == [("claude", "codex", 1)]
    assert second.calls_since(NOW) == []
    second.record([], NOW + 40 * DAY)  # kept for 30 days, whether or not new calls come
    assert second.calls_since(0) == []


@pytest.mark.skipif(not agents.available(), reason="needs /proc")
def test_a_scan_finds_a_real_call_and_ignores_what_rota_starts(tmp_path):
    for name, real in (("claude", "sh"), ("rota", "sh"), ("codex", "sleep")):
        shutil.copy(Path(shutil.which(real)).resolve(), tmp_path / name)
    if subprocess.run([tmp_path / "codex", "0"]).returncode:
        pytest.skip("sleep is a multi-call binary here")
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(tmp_path)}
    script = f"{tmp_path}/codex 30 & {tmp_path}/rota -c '{tmp_path}/codex 30 & wait' & wait"
    caller = subprocess.Popen(
        [tmp_path / "claude", "-c", script], cwd=tmp_path, env=env, start_new_session=True
    )
    try:
        for _ in range(50):
            here = [a for a in agents.scan() if a.place == tmp_path.name]
            if [a.provider for a in here].count("codex") == 2:
                break
            time.sleep(0.1)
        codex = [a.parent for a in here if a.provider == "codex"]
        assert sorted(codex, key=bool) == [None, caller.pid]  # the one started through rota has no caller
        assert all(abs(a.started - time.time()) < 60 for a in here)
        dead = subprocess.Popen([tmp_path / "codex", "0"])  # exited, not reaped yet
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
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        now = time.time()
        for data in app._full_data.values():
            if data.account.provider == "agy":
                data.early = tuple((now - HOUR, now + DAY, 60.0) for _ in data.account.windows)
        app.data["agy"] = [replace(d, early=()) for d in app.data["agy"]]
        app.policy = replace(app.policy, threshold=99.9)  # the demo has a switch due, which hides the news
        app.apply_styles(app.plan, app.visible_states())
        for size in ((80, 24), (140, 40), (238, 50)):
            await pilot.resize_terminal(*size)
            await pilot.pause(0.2)
            rows = ["".join(seg.text for seg in strip) for strip in app.screen._compositor.render_strips()]
            said = [r for r in rows if "Early reset 1h ago" in r]
            assert said and all("…" not in r.split("Early reset")[1].split("╯")[0] for r in said), size
