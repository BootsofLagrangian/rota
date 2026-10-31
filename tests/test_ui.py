import time
from dataclasses import replace

from textual.widgets import Static

from rota.demo import providers, seed_history
from rota.service import Monitor
from rota.ui import AccountCard, MonitorApp, SwitchDialog


def cards(app):
    return [c for c in app.query(AccountCard) if c.display and c.parent.display]


def board_fits(app):
    board = app.query_one("#board")
    return board.virtual_size.height <= board.size.height


async def test_board_filter_pool_and_switch(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(170, 48)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(cards(app)) == 10
        assert app.plan.cols in {2, 3} and app.plan.density in {"roomy", "full", "compact"}
        assert app.query_one("#details").display
        await pilot.click("#filter-claude")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(cards(app)) == 3
        assert app.plan.cols == 1 and app.plan.density == "full"
        await pilot.press("p")
        assert app.policy.pool == "gemini"
        await pilot.press("down", "s")
        await pilot.pause()
        assert isinstance(app.screen, SwitchDialog)
        await pilot.click("#confirm")
        await app.workers.wait_for_complete()
        assert monitor.providers["claude"].active == "2"
        await pilot.press("a")
        assert app.auto
        await pilot.press("a")
        assert not app.auto
        assert "DEMO" in str(app.query_one("#status", Static).render())


async def test_every_account_visible_at_any_size(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(cards(app)) == 10
        assert app.plan.density == "dense" and app.plan.details == 0
        assert board_fits(app)
        await pilot.press("right", "down", "left", "up")
        for size, density in (
            ((100, 30), None),
            ((120, 40), None),
            ((150, 40), None),
            ((220, 60), "full"),
            ((60, 20), "micro"),
        ):
            await pilot.resize_terminal(*size)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            if density:
                assert app.plan.density == density, size
            assert len(cards(app)) == 10
            if True:
                assert board_fits(app), size
                # masonry: no column is taller than the planned stack
                for ids in app.plan.columns:
                    assert sum(app.panels[p].styles.height.value for p in ids) <= app.plan.stack, size


async def test_manual_switch_lock_contention_keeps_app_alive(tmp_path):
    from filelock import FileLock

    monitor = Monitor(providers(), tmp_path, ledger=False)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        with FileLock(str(tmp_path / "rotation.lock")):
            await pilot.press("down", "s")
            await pilot.pause()
            await pilot.click("#confirm")
            await app.workers.wait_for_complete()
        assert not app.busy
        assert "Timeout" in str(app.query_one("#status", Static).render())
        assert monitor.providers["claude"].active == "1"
        await pilot.press("r")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(cards(app)) == 10


async def test_panels_fill_their_row_and_enrol_adds_an_account(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(170, 48)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        totals = [sum(app.panels[p].styles.height.value for p in ids) for ids in app.plan.columns]
        assert max(totals) == app.plan.stack and all(t <= app.plan.stack for t in totals), totals
        assert all(panel.density in {"roomy", "full", "compact"} for panel in app.panels.values())
        await pilot.press("n")
        await pilot.pause()
        await pilot.click("#enroll-claude")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(cards(app)) == 11
        assert "registered" in str(app.query_one("#status", Static).render())
        await pilot.click("#filter-agy")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert app.plan.cols == 1 and list(app.panels) == ["agy"]


async def test_refresh_keeps_widgets_when_accounts_unchanged(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(150, 42)) as pilot:
        for _ in range(3):
            await pilot.pause()
            await app.workers.wait_for_complete()
        before = {key: id(card) for key, card in app.cards.items()}
        await pilot.press("r")
        for _ in range(3):
            await pilot.pause()
            await app.workers.wait_for_complete()
        after = {key: id(card) for key, card in app.cards.items()}
        assert before == after  # same widgets, new data: no remount flash on refresh


def test_pulse_panel_compact_mode_keeps_only_numbers_and_alerts():
    from rota.pulse import Pulse, ValueRow
    from rota.ui import PulsePanel

    data = Pulse(
        api_cost={"claude": 174.0, "codex": 128.0},
        gen_cost={"claude": 120.0, "codex": 100.0},
        cache_cost={"claude": 54.0, "codex": 28.0},
        by_model={"claude-opus-5-5": 174.0, "gpt-6-astra": 128.0},
        values=[ValueRow("claude", "1", "a", "Max 20x", 50.0, 200.0, 100.0)],
        month_label="Oct 1–19",
        month_elapsed=0.6,
        price_note="prices: built-in table",
    )
    full = PulsePanel.section_money(data, 80)
    small = PulsePanel.section_money(data, 50, compact=True)
    assert len(small) == 4  # title + two provider rows + total
    assert len(full) > len(small)  # cost split, break-even, models, price note only on a roomy panel
    assert not hasattr(PulsePanel, "section_resets")  # countdowns live on the cards


def test_tiny_card_header_keeps_the_credit_balance_in_view():
    import time

    from rota.models import Account, Benefit, Window
    from rota.ui import brief_parts, build_card, header_line

    class NoHistory:
        def samples(self, *_):
            return []

        def early_reset(self, *_):
            return None

    now = time.time()
    benefits = (
        Benefit("Reset coupons", "2 available · first expiry 10/30 03:53"),
        Benefit("Credits", "41851.3"),
    )
    assert brief_parts(benefits) == ["¤ 41,851", "⟲ 2"]  # credits first, glyph + shortened value
    a = Account(
        "codex",
        "1",
        "Personal",
        "k",
        active=True,
        status="ok",
        observed_at=now,
        plan="Pro",
        windows=(Window("fiveHour", "5 hour", 10.0, now + 100),),
        benefits=benefits,
    )
    data = build_card(a, NoHistory(), now)
    wide = header_line(data, 60, "compact", now).plain
    assert "Pro" in wide and "¤ 41,851 · ⟲ 2" in wide
    tiny = header_line(data, 34, "dense", now).plain
    assert "ACTIVE" in tiny and "¤ 41,851" in tiny and "Pro" not in tiny
    assert "¤" not in header_line(data, 60, "full", now).plain  # full density has benefit rows instead


def test_agy_card_shows_claude_gpt_buckets_only_when_used_or_chosen():
    from rota.models import Account, Window
    from rota.ui import shown

    gem = Window("gemini-models", "Gemini · 5 hour", 14.6, 1e9, "gemini")
    idle = (
        Window("3p-5h", "Claude/GPT · 5 hour", 0.0, 1e9, "3p"),
        Window("3p-weekly", "Claude/GPT · Weekly", 0.0, 1e9, "3p"),
    )
    a = Account("agy", "1", "me", "k", windows=(gem, *idle))
    assert [w.key for w in shown(a).windows] == ["gemini-models"]  # idle Claude/GPT buckets stay off the card
    assert [w.key for w in shown(a, "3p").windows] == ["3p-5h", "3p-weekly"]
    assert [w.key for w in shown(a, "gemini").windows] == ["gemini-models"]
    busy = Account("agy", "1", "me", "k", windows=(gem, replace(idle[0], used=3.0), idle[1]))
    assert len(shown(busy).windows) == 3  # usage on Claude/GPT brings both buckets back
    only_3p = Account("agy", "2", "x", "k2", windows=idle)
    assert len(shown(only_3p, "gemini").windows) == 2  # never an empty card
    claude = Account("claude", "1", "c", "k3", windows=(Window("fiveHour", "5 hour", 1.0, 1e9),))
    assert shown(claude, "gemini") is claude


def test_restart_hint_text_names_the_daemon_and_clients():
    from rota import procs
    from rota.ui import stale_detail

    now = 1_800_000_000.0
    st = procs.Stale(
        "codex",
        now - 600,
        (
            procs.Proc(11211, now - 2 * 86400 - 3 * 3600, "app-server daemon", "codex app-server"),
            procs.Proc(1, now - 86400, "client", "codex resume"),
            procs.Proc(2, now - 86400, "client", "codex exec"),
        ),
    )
    assert stale_detail(st, now) == "app-server daemon pid 11211 (up 2d3h) + 2 Codex processes"
    only = procs.Stale("claude", now - 600, (procs.Proc(3, now - 86400, "client", "claude"),))
    assert stale_detail(only, now) == "1 Claude process"


def test_off_schedule_reset_marks_the_window_cycle_it_started():
    import time

    from rota.models import Account, Window
    from rota.ui import build_card, dense_chunk, window_line

    class H:
        def samples(self, *_):
            return []

        def early_reset(self, account, window, now):
            return (now - 600, now + 3 * 86400, 86.0)  # cleared ten minutes ago, three days early

    now = time.time()
    weekly = Window("weekly", "Weekly", 3.0, now + 7 * 86400 - 600)
    a = Account("codex", "2", "Studio", "id", active=True, status="ok", observed_at=now, windows=(weekly,))
    data = build_card(a, H(), now)
    assert "↯" in window_line(data, 0, 60, "compact", now).plain
    assert "↯" in window_line(data, 0, 110, "full", now).plain
    assert "↯" in dense_chunk(data, 0, 40, now).plain
    # Too narrow for a countdown (80-column boards): the mark survives right after the percent.
    tiny = dense_chunk(data, 0, 17, now).plain
    assert tiny.endswith("3%↯") and "↺" not in tiny
    assert window_line(data, 0, 22, "compact", now).plain.rstrip().endswith("3%↯")
    # Once a scheduled reset has passed, the mark goes: the event predates the current cycle.
    later = build_card(replace(a, windows=(replace(weekly, resets_at=now + 14 * 86400),)), H(), now)
    assert "↺" in window_line(later, 0, 60, "compact", now).plain


async def test_tiny_boards_fall_back_to_micro_lines_and_frameless_panels(tmp_path):
    """Every account stays on the board down to tiny terminals: one line per account, then the toolbar and
    footer give way, then the panel frames shrink to a title rule."""
    from rota.ui import micro_rows

    for size, frame, chrome in [
        ((60, 20), True, 4),
        ((100, 12), None, None),  # micro either way; whether the toolbar survives depends on a cell or two
        ((50, 16), False, 2),
        ((36, 30), True, 4),
    ]:
        monitor = Monitor(providers(), tmp_path / f"{size[0]}x{size[1]}", ledger=False)
        app = MonitorApp(monitor, demo=True)
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert len(cards(app)) == 10, size
            assert board_fits(app), size
            assert app.plan.density == "micro", size
            if frame is not None:
                assert app.plan.frame is frame and app.plan.chrome == chrome, size
                assert app.query_one("#toolbar").display is (chrome == 4)
    # A micro card is one line when its windows fit after the name, otherwise the windows flow below it.
    from rota.models import Account, Window

    a = Account(
        "claude",
        "1",
        "Personal",
        "id",
        status="ok",
        observed_at=time.time(),
        windows=(Window("fiveHour", "5 hour", 92.0, None), Window("sevenDay", "Weekly", 71.0, None)),
    )
    assert micro_rows(a, 40) == [[0, 1]]
    assert micro_rows(a, 20) == [[], [0, 1]]
