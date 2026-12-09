import time
from dataclasses import replace

import pytest
from textual.widgets import Static

from rota.engine.monitor import Monitor
from rota.providers.demo import providers, seed_history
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
    from rota.domain.pulse import Pulse, ValueRow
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
    assert len(small) == 5  # title + two provider rows + total + today
    assert len(full) > len(small)  # cost split, break-even, models, price note only on a roomy panel
    assert not hasattr(PulsePanel, "section_resets")  # countdowns live on the cards


def test_tiny_card_header_keeps_the_credit_balance_in_view():
    import time

    from rota.domain.models import Account, Benefit, Window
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
    from rota.domain.models import Account, Window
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
    from rota.system import procs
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


def test_past_usage_drops_do_not_look_like_future_warnings_on_cards():
    from rota.domain.models import Account, Window
    from rota.ui import build_card, dense_chunk, early_mark, window_line

    class H:
        def samples(self, *_):
            return []

        def early_reset(self, *_):
            return (now - 600, now + 3 * 86400, 86.0)

    now = time.time()
    weekly = Window("weekly", "Weekly", 3.0, now + 7 * 86400 - 600)
    a = Account("codex", "2", "Studio", "id", active=True, status="ok", observed_at=now, windows=(weekly,))
    data = build_card(a, H(), now)
    assert early_mark(weekly, data.early[0], now) is not None
    for line in (
        window_line(data, 0, 60, "compact", now),
        window_line(data, 0, 110, "full", now),
        dense_chunk(data, 0, 40, now),
    ):
        assert "@" in line.plain
        assert not any(symbol in line.plain for symbol in ("↯", "⚠", "reset"))
    later = replace(weekly, resets_at=now + 14 * 86400)
    assert early_mark(later, data.early[0], now) is None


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
    from rota.domain.models import Account, Window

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


async def test_inspect_failed_account_and_remove_confirmation_on_tiny_terminal(tmp_path):
    from rota.ui import AccountInfoDialog, RemoveDialog

    adapters = providers()
    original = adapters["claude"].collect

    def collect():
        state = original()
        state.accounts = [
            replace(
                a,
                status="relogin_required",
                diagnostic="Login expired or revoked. Sign in again with n.",
                access_expires_at=time.time() - 3600,
            )
            if a.slot == "3"
            else a
            for a in state.accounts
        ]
        return state

    adapters["claude"].collect = collect
    monitor = Monitor(adapters, tmp_path, ledger=False)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(60, 20)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        app.select(next(a.key for a in adapters["claude"].collect().accounts if a.slot == "3"))
        await pilot.press("i")
        await pilot.pause()
        assert isinstance(app.screen, AccountInfoDialog)
        body = str(app.screen.query_one("#account-info-body", Static).render())
        assert (
            "Usage status: sign in again" in body and "Login expired" in body and "Saved access token" in body
        )
        assert app.screen.query_one("#account-info").region.height <= 20
        await pilot.press("escape")
        await pilot.press("d")
        await pilot.pause()
        assert isinstance(app.screen, RemoveDialog)
        await pilot.click("#cancel")
        await app.workers.wait_for_complete()
        assert "3" not in adapters["claude"].removed
        await pilot.press("d")
        await pilot.pause()
        await pilot.click("#confirm")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "3" in adapters["claude"].removed
        assert len(cards(app)) == 9
        assert not app.busy


async def test_save_current_login_from_board_does_not_start_login_cli(tmp_path):
    adapters = providers()

    def forbidden(workdir):
        raise AssertionError("current-login capture must not start the sign-in flow")

    adapters["claude"].enroll_login = forbidden
    monitor = Monitor(adapters, tmp_path, ledger=False)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("n")
        await pilot.pause()
        await pilot.click("#current-claude")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(cards(app)) == 11
        assert not app.busy
        assert "registered" in str(app.query_one("#status", Static).render())


def test_ultra_empty_session_placeholder_is_hidden_without_altering_raw_constraints():
    from rota.domain.models import Account, ProviderState, Window
    from rota.domain.rotation import Policy, decide
    from rota.ui import shown

    now = time.time()
    placeholder = Window("fiveHour", "5 hour", 0.0, None)
    weekly = Window("sevenDay", "Weekly", 2.0, now + 86400)
    fable = Window("scoped:Fable", "Fable", 3.0, now + 86400)
    account = Account(
        "claude",
        "3",
        "Sunny",
        "sunny",
        active=True,
        status="ok",
        observed_at=now,
        plan="Ultra",
        windows=(placeholder, weekly, fable),
    )
    assert [w.key for w in shown(account).windows] == ["sevenDay", "scoped:Fable"]
    assert account.windows == (placeholder, weekly, fable)
    assert decide(ProviderState("claude", "Claude", [account]), Policy(), now).target is None
    assert len(shown(replace(account, windows=(replace(placeholder, used=5), weekly))).windows) == 2
    assert (
        len(shown(replace(account, windows=(replace(placeholder, resets_at=now + 300), weekly))).windows) == 1
    )
    assert (
        len(
            shown(
                replace(account, windows=(replace(placeholder, used=0.5, resets_at=now + 300), weekly))
            ).windows
        )
        == 2
    )
    assert len(shown(replace(account, plan="Pro")).windows) == 3


def test_reset_clock_avoids_previous_minute_for_subsecond_boundary_jitter():
    from datetime import datetime

    from rota.ui import reset_clock

    at = datetime.fromisoformat("2026-11-04T16:00:00+00:00").timestamp()
    assert (
        reset_clock(at - 0.471)
        == reset_clock(at + 0.249)
        == datetime.fromtimestamp(at).strftime("%m/%d %H:%M")
    )
    assert reset_clock(at - 30.5) == datetime.fromtimestamp(at - 30).strftime("%m/%d %H:%M")


async def test_weekly_only_details_do_not_claim_verified_exemption(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(170, 48)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        app.select(next(a.key for a in monitor.providers["claude"].collect().accounts if a.slot == "3"))
        await pilot.pause()
        detail = str(app.query_one("#details", Static).render())
        assert "no 5-hour window reported" in detail
        assert "only the weekly window applies" not in detail


def test_forecast_symbols_distinguish_warning_empty_reset_and_unknown():
    from rota.domain.forecast import Estimate
    from rota.ui import forecast_text, trend_text

    result = Estimate(21, "recent pace")
    assert forecast_text(result, used=90).plain == "~ 21m"
    assert forecast_text(result, used=97).plain == "~ 21m"  # warning state adds no second ETA
    assert forecast_text(Estimate(0, "exhausted"), used=100).plain == ""
    assert forecast_text(Estimate(0, "soon"), used=94).plain == "~ <1m"
    assert forecast_text(Estimate(None, "reset first", reset_first=True)).plain == "> @"
    assert forecast_text(Estimate(None, "insufficient history")).plain == "~ ?"
    assert trend_text(-400, width=None).plain == ""
    assert trend_text(-400, width=None, idle=True).plain == "idle"
    assert trend_text(8, width=None).plain == "▸"
    assert trend_text(22, width=None).plain == "▸▸"
    assert trend_text(45, width=None).plain == "▸▸▸"


def test_symbolic_card_rows_fit_without_truncating_times():
    from rota.domain.forecast import Estimate
    from rota.domain.models import Account, Window
    from rota.ui import CardData, card_lines, window_line

    now = time.time()
    window = Window("fiveHour", "5 hour", 92, now + 120 * 60)
    a = Account(
        "claude", "1", "Personal", "identity", active=True, status="ok", observed_at=now, windows=(window,)
    )
    data = CardData(a, (Estimate(21, "pace"),), ((),))
    for width in (44, 55, 66, 80, 110):
        density = "full" if width >= 66 else "compact"
        line = window_line(data, 0, width, density, now)
        assert line.cell_len <= width
        assert "@ 2h00m" in line.plain
        assert "~ 21m" in " ".join(line.plain.split())
        assert "reset" not in line.plain and "↯" not in line.plain
        assert "⚠≈" not in line.plain
    for density in ("dense", "micro"):
        for width in (16, 24, 40):
            assert all(line.cell_len <= width for line in card_lines(data, width, density, now))


def test_current_warning_is_a_status_without_a_second_eta():
    from dataclasses import replace

    from rota.domain.forecast import Estimate
    from rota.domain.models import Account, Window
    from rota.ui import CardData, card_lines

    now = time.time()
    a = Account("claude", "1", "Near limit", "identity", status="ok", observed_at=now)
    for used, marker in ((94, ""), (95, "!"), (100, "x")):
        current = replace(a, windows=(Window("fiveHour", "5 hour", used, now + 3600),))
        result = Estimate(0 if used == 100 else None, "no history")
        data = CardData(current, (result,), ((),))
        for density in ("micro", "dense", "compact", "full"):
            lines = card_lines(data, 80, density, now)
            plain = "\n".join(line.plain for line in lines)
            if marker:
                assert f"{used}%{'' if density == 'micro' else ' '}{marker}" in plain
            assert "⚠≈" not in plain
            stale = CardData(replace(current, observed_at=now - 400), (Estimate(None, "stale"),), ((),))
            stale_lines = "\n".join(line.plain for line in card_lines(stale, 80, density, now))
            assert "!" not in stale_lines and "% x" not in stale_lines


@pytest.mark.parametrize("reset_first", [False, True])
@pytest.mark.parametrize("elapsed, reset_in", [(301, 3600), (61, 60)])
def test_cached_forecasts_expire_between_polls(monkeypatch, reset_first, elapsed, reset_in):
    from types import SimpleNamespace

    from rota import ui
    from rota.domain.forecast import Estimate
    from rota.domain.models import Account, Window

    now = time.time()
    window = Window("fiveHour", "5 hour", 97, now + reset_in)
    account = Account("claude", "1", "Personal", "identity", status="ok", observed_at=now, windows=(window,))
    result = Estimate(None, "reset first", reset_first=True) if reset_first else Estimate(21, "pace")
    data = ui.CardData(account, (result,), ((),))
    before = " ".join(ui.window_line(data, 0, 80, "full", now).plain.split())
    assert ("> @" if reset_first else "~ 21m") in before
    after = ui.window_line(data, 0, 80, "full", now + elapsed).plain
    assert "~ ?" in " ".join(after.split()) and "~ 21m" not in after and "> @" not in after
    assert "!" not in after
    monkeypatch.setattr(ui.dialogs, "time", SimpleNamespace(time=lambda: now + elapsed))
    body = ui.AccountInfoDialog(account, data).body_text().plain
    assert "~ ?" in body and "~ 21m" not in body
    # > @ remains in the explanatory legend, but cannot appear as this window's forecast.
    assert "  > @" not in body


def test_fully_used_quota_needs_no_forecast_even_without_a_reset_clock():
    from rota.domain.forecast import Estimate
    from rota.domain.models import Account, Window
    from rota.ui import CardData, window_line

    now = time.time()
    account = Account(
        "claude",
        "1",
        "Personal",
        "identity",
        status="ok",
        observed_at=now,
        windows=(Window("fiveHour", "5 hour", 100, None),),
    )
    data = CardData(account, (Estimate(None, "missing reset clock"),), ((),))
    line = window_line(data, 0, 80, "full", now).plain
    assert "100% x" in line and "100.0%" not in line and "@ ?" in " ".join(line.split()) and "∅≈" not in line
    line = window_line(data, 0, 80, "full", now + 301).plain
    assert "% x" not in line and "~ ?" in " ".join(line.split())


@pytest.mark.parametrize(
    "density,width",
    [("compact", 44), ("roomy", 55), ("full", 66), ("full", 100), ("dense", 24), ("dense", 40)],
)
def test_quota_columns_stay_aligned_across_accounts_and_statuses(density, width):
    from rich.cells import cell_len

    from rota.domain.forecast import Estimate
    from rota.domain.models import Account, Window
    from rota.ui import CardData, card_lines

    now = time.time()
    windows = (
        (
            Window("fiveHour", "5 hour", 3, now + 120),
            Window("sevenDay", "Weekly", 95, now + 6 * 86400),
            Window("custom", "긴 모델 이름", 71, now + 3600),
        ),
        (Window("fiveHour", "5 hour", 97, None), Window("sevenDay", "Weekly", 100, now + 3600)),
        (Window("sevenDay", "Weekly", None, None),),
    )
    peers = tuple(
        CardData(
            Account("claude", str(i), "계정" * (i + 1), str(i), status="ok", observed_at=now, windows=ws),
            tuple(Estimate(0 if w.used == 100 else 21, "pace") for w in ws),
            tuple(() if i else ((now - 300, 1), (now, 3)) for _ in ws),
        )
        for i, ws in enumerate(windows)
    )
    percent_columns, cap_columns, reset_columns, forecast_columns = set(), set(), set(), set()
    for data in peers:
        for row in card_lines(data, width, density, now, peers)[1:]:
            plain = row.plain
            assert row.cell_len <= width
            pct_end = plain.index("%") if "%" in plain else plain.index("n/a") + 2
            percent_columns.add(cell_len(plain[:pct_end]))
            cap = min(i for i, char in enumerate(plain) if char in "┤┫")
            cap_columns.add(cell_len(plain[:cap]))
            if "@" in plain:
                reset_columns.add(cell_len(plain[: plain.index("@")]))
            if "~" in plain:
                forecast_columns.add(cell_len(plain[: plain.index("~")]))
    assert len(percent_columns) == len(cap_columns) == 1
    assert len(reset_columns) <= 1 and len(forecast_columns) <= 1
    if density in {"full", "compact", "roomy"}:
        assert len(reset_columns) == len(forecast_columns) == 1


def test_quota_indicators_use_ascii_and_separate_marker_from_time():
    import unicodedata

    from rota.domain.forecast import Estimate
    from rota.domain.models import Window
    from rota.ui import forecast_text, reset_text, time_cell, trend_text

    now = time.time()
    time_indicators = [
        reset_text(Window("weekly", "Weekly", 0, now + 3600), now),
        reset_text(Window("weekly", "Weekly", 0, None), now),
        forecast_text(Estimate(32, "pace")),
        forecast_text(Estimate(None, "reset first", reset_first=True)),
        forecast_text(Estimate(None, "unknown")),
    ]
    assert all(t.plain.isascii() and t.cell_len == len(t.plain) for t in time_indicators)
    for t in (trend_text(12), trend_text(25), trend_text(45), trend_text(-400), trend_text(-12000)):
        assert t.cell_len == len(t.plain)
        assert all(unicodedata.east_asian_width(ch) != "A" for ch in t.plain)
    assert time_cell(time_indicators[0], 7).plain == "@ 1h00m"
    assert time_cell(time_indicators[2], 7).plain == "~   32m"


def test_micro_percentage_positions_do_not_move_when_usage_grows():
    from rich.cells import cell_len

    from rota.domain.models import Account, Window
    from rota.ui import CardData, micro_lines

    now = time.time()
    peers = tuple(
        CardData(
            Account(
                "codex",
                str(i),
                "테스트" * (i + 1),
                str(i),
                status="ok",
                observed_at=now,
                windows=(
                    Window("fiveHour", "5 hour", used, now + 3600),
                    Window("sevenDay", "Weekly", used, now + 86400),
                ),
            ),
            (),
            ((), ()),
        )
        for i, used in enumerate((1, 95, 100))
    )
    positions = set()
    for data in peers:
        row = micro_lines(data, 56, now, peers)[0]
        positions.add(tuple(cell_len(row.plain[:i]) for i, char in enumerate(row.plain) if char == "%"))
        assert row.cell_len == 56
    assert len(positions) == 1


@pytest.mark.parametrize("density,width", [("roomy", 55), ("full", 80)])
def test_header_plan_and_status_columns_align(density, width):
    from rich.cells import cell_len

    from rota.domain.models import Account
    from rota.ui import CardData, header_line

    now = time.time()
    peers = tuple(
        CardData(
            Account("claude", str(i), name, str(i), status="ok", observed_at=now, plan=plan, active=i == 0),
            (),
            (),
        )
        for i, (name, plan) in enumerate((("Personal", "Ultra"), ("직장 계정", "Pro"), ("Research", "Max")))
    )
    plan_columns, status_columns = set(), set()
    for data in peers:
        line = header_line(data, width, density, now, peers)
        plan_columns.add(cell_len(line.plain[: line.plain.index(data.account.plan)]))
        status_columns.add(cell_len(line.plain[: line.plain.index("just now")]))
        assert line.cell_len == width
    assert len(plan_columns) == len(status_columns) == 1


@pytest.mark.parametrize("provider_filter", ["all", "claude"])
async def test_refresh_replaces_the_shared_column_inputs(tmp_path, provider_filter):
    from rota.domain.models import Window
    from rota.ui import quota_columns

    monitor = Monitor(providers(), tmp_path, ledger=False)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(170, 48)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        app.filter = provider_filter
        app.arrange()
        await app.workers.wait_for_complete()
        await pilot.pause()
        now = time.time()
        original = app.data["claude"]
        refreshed = [
            replace(
                data,
                account=replace(
                    data.account, windows=(Window("custom", "긴 모델 이름 변경", 95, now + 3600),)
                ),
                forecasts=(data.forecasts[0],),
                samples=((),),
                early=(),
            )
            for data in original
        ]
        app.data["claude"] = refreshed
        assert app.sync_cards()
        expected = quota_columns(refreshed, 66, "full", now)
        for data in refreshed:
            card = app.cards[data.account.key]
            assert card.peers is refreshed and card.data is data
            assert quota_columns(card.peers, 66, "full", now) == expected
        assert expected.label > quota_columns(original, 66, "full", now).label


async def test_enter_key_is_not_swallowed_by_toolbar_and_switch_dialog_keyboard_flow(tmp_path):
    from textual.widgets import Button

    monitor = Monitor(providers(), tmp_path, ledger=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(150, 42)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert all(not btn.can_focus for btn in app.query("#toolbar Button"))

        # Active account (#1) short-circuits without opening SwitchDialog or touching cooldown.
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, SwitchDialog)
        assert "already active" in str(app.query_one("#status", Static).render())
        assert monitor.history.last_switch("claude") == 0

        # Clicking toolbar buttons does not steal Enter from subsequent card navigation.
        await pilot.click("#filter-claude")
        await pilot.pause()
        await pilot.press("j", "enter")
        await pilot.pause()
        assert isinstance(app.screen, SwitchDialog)
        assert app.screen.focused == app.screen.query_one("#confirm", Button)
        await pilot.press("h")
        await pilot.pause()
        assert app.screen.focused == app.screen.query_one("#cancel", Button)
        await pilot.press("q")
        await pilot.pause()
        assert not isinstance(app.screen, SwitchDialog)
        assert monitor.providers["claude"].active == "1"

        # Two-keystroke confirmation: Enter opens SwitchDialog on #confirm, Enter confirms switch.
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SwitchDialog)
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert monitor.providers["claude"].active == "2"

        # Toggling #auto ON immediately rotates over-threshold providers, and Enter still targets cards.
        await pilot.click("#auto")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.auto
        assert monitor.providers["codex"].active == "2"
        await pilot.press("j", "enter")  # selects #3 (inactive) and opens SwitchDialog without toggling #auto
        await pilot.pause()
        assert app.auto and isinstance(app.screen, SwitchDialog)
        await pilot.press("escape")


async def test_masonry_cursor_order_and_persisted_user_preferences(tmp_path):
    # Real-mode (demo=False) defaults AGY pool to 'gemini' and remembers pool + filter across restarts.
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=False)
    assert app.policy.pool == "gemini"
    assert app.filter == "all"
    async with app.run_test(size=(150, 42)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        visual = [p for col in app.plan.columns for p in col]
        provider_seq = []
        for k in app.ordered_keys():
            p = app.cards[k].data.account.provider
            if not provider_seq or provider_seq[-1] != p:
                provider_seq.append(p)
        assert provider_seq == visual
        await pilot.press("p")  # gemini -> 3p
        await pilot.press("f")  # all -> claude
        await pilot.pause()
        assert app.policy.pool == "3p" and app.filter == "claude"

    app2 = MonitorApp(monitor, demo=False)
    assert app2.policy.pool == "3p"
    assert app2.filter == "claude"


def test_stale_ok_label_sub_unit_weekly_trend_and_idle_window_note():
    from rota.domain.models import Account, Window
    from rota.ui import AccountInfoDialog, CardData, header_line, idle_window_clock, window_trend_text

    now = time.time()
    stale = Account("claude", "2", "Backup", "id", status="ok", observed_at=now - 420)
    line = header_line(CardData(stale, (), ()), 60, "compact", now).plain
    assert "stale · 7m ago" in line and "ok · 7m ago" not in line

    five = Window("fiveHour", "5 hour", 11.9, now + 5 * 3600)
    week = Window("sevenDay", "Weekly", 29.9, now + 5 * 86400)
    samples = ((now - 3600, 19.3), (now, 20.0))  # +0.7%/h -> quiet on 5h, light ▸ on weekly
    assert window_trend_text(five, samples, now, width=None).plain == ""
    assert window_trend_text(week, samples, now, width=None).plain == "▸"
    assert (
        window_trend_text(five, ((now - 3600, 9.8), (now, 10.0)), now, width=None, idle=True).plain == "idle"
    )

    idle_five = Window("fiveHour", "5 hour", 0.0, now + 5 * 3600)
    idle_acct = Account("agy", "1", "Me", "id2", status="ok", observed_at=now, windows=(idle_five,))
    assert idle_window_clock(idle_acct, idle_five, now)
    assert not idle_window_clock(
        Account(
            "agy",
            "1",
            "Me",
            "id2",
            status="ok",
            observed_at=now - 6 * 3600,
            windows=(Window("fiveHour", "5 hour", 0.0, now - 3600),),
        ),
        Window("fiveHour", "5 hour", 0.0, now - 3600),
        now,
    )
    body = AccountInfoDialog(idle_acct).body_text().plain
    assert "(idle · starts on use)" in body
    frac_acct = Account("agy", "1", "Me", "id2", status="ok", observed_at=now, windows=(five, week))
    assert "11.9% used" in AccountInfoDialog(frac_acct).body_text().plain


async def test_remove_dialog_defaults_to_cancel_and_ultra_placeholder_details_not_duplicated(tmp_path):
    from textual.widgets import Button

    from rota.domain.models import Window
    from rota.ui import RemoveDialog

    adapters = providers()
    orig_collect = adapters["claude"].collect

    def collect_with_placeholder():
        st = orig_collect()
        st.accounts = [
            replace(
                a,
                plan="Ultra",
                windows=(Window("fiveHour", "5 hour", 0.0, None), *a.windows[1:]),
            )
            if a.slot == "3"
            else a
            for a in st.accounts
        ]
        return st

    adapters["claude"].collect = collect_with_placeholder
    monitor = Monitor(adapters, tmp_path, ledger=False, aftercare=False)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(170, 48)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        # RemoveDialog focuses #cancel first so accidental Enter cancels instead of deleting.
        await pilot.press("d")
        await pilot.pause()
        assert isinstance(app.screen, RemoveDialog)
        assert app.screen.focused == app.screen.query_one("#cancel", Button)
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, RemoveDialog)
        assert not adapters["claude"].removed

        # Selecting Ultra #3 with (0%, None) fiveHour placeholder renders only one 5-hour explanation line.
        app.select(next(a.key for a in adapters["claude"].collect().accounts if a.slot == "3"))
        await pilot.pause()
        detail = str(app.query_one("#details", Static).render())
        assert "no active reset window reported" in detail
        assert "no 5-hour window reported" not in detail


async def test_manual_refresh_forces_once_and_throttles_rapid_repeats(tmp_path):
    adapters = providers()
    calls: list[bool] = []
    orig_collect = adapters["agy"].collect

    def tracked_collect(force: bool = False):
        calls.append(force)
        return orig_collect()

    adapters["agy"].collect = tracked_collect
    monitor = Monitor(adapters, tmp_path, ledger=False, aftercare=False)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(160, 44)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert calls == [False]  # initial mount refresh uses background cache policy

        await pilot.press("r")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert calls == [False, True]  # first manual refresh forces a fresh upstream lookup

        await pilot.press("r")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert calls == [False, True]  # rapid repeat is throttled within cooldown
        assert "wait" in app.message and "forcing another lookup" in app.message


async def test_pulse_toggle_top_ticker_pool_visibility_and_provider_jump_memory(tmp_path):
    from textual.widgets import Button

    from rota.domain.insights import Blackout, Insights
    from rota.domain.pulse import Pulse, ValueRow
    from rota.records.ledger import Totals
    from rota.ui import PulsePanel

    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(105, 32)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        # On 105x32, side-by-side Pulse is hidden until toggled; inject rich Pulse + blackout alert.
        assert app.plan.pulse == 0
        app.pulse = Pulse(
            api_cost={"claude": 20000.0, "codex": 12800.0},
            gen_cost={"claude": 4000.0, "codex": 2800.0},
            cache_cost={"claude": 16000.0, "codex": 10000.0},
            today_cost=432.0,
            values=[ValueRow("claude", "1", "Personal", "Ultra", 50.0, 1100.0, 550.0)],
            month_label="Nov 1–15",
            month_elapsed=0.5,
            daily_cost=[
                ("Sat", 110.0),
                ("Sun", 140.0),
                ("Mon", 220.0),
                ("Tue", 310.0),
                ("Wed", 280.0),
                ("Thu", 390.0),
                ("Today", 432.0),
            ],
            tokens={"claude": Totals(input=100_000_000, cache_read=1_300_000_000, output=18_400_000)},
            insights=Insights(blackouts={"claude": Blackout(3600.0, 7200.0, 3600.0, 25.0)}),
        )
        app.update_top()
        top_text = app.query_one("#top", Static).render().plain
        assert "+$432 today" in top_text
        assert "$32.8k API" in top_text
        assert "BLACKOUT" in top_text

        # Remember per-provider selection across 1 / 2 / 3 jump keys.
        await pilot.press("1", "j")  # select Claude #2
        await pilot.pause()
        claude_second = app.selected()
        assert claude_second.provider == "claude" and claude_second.slot == "2"
        await pilot.press("2", "j")  # select Codex #2
        await pilot.pause()
        assert app.selected().provider == "codex" and app.selected().slot == "2"
        await pilot.press("1")  # jump back to Claude -> remembers #2 instead of resetting to #1
        await pilot.pause()
        assert app.selected().provider == "claude" and app.selected().slot == "2"

        # Pressing `u` enters full-board Pulse view; #details hides and PulsePanel fills #board.
        await pilot.press("u")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.pulse_view
        assert len(app.query(PulsePanel)) == 1
        assert not app.query_one("#details").display
        assert app.query_one("#pulse", Button).has_class("-on")
        pulse_rendered = app.query_one(PulsePanel).render().plain
        assert "Today · $432" in pulse_rendered
        assert "Tokens 1.42B" in pulse_rendered and "of input from cache" in pulse_rendered
        # While PulsePanel is visible on screen, #top omits the duplicate BLACKOUT pill.
        assert "BLACKOUT" not in app.query_one("#top", Static).render().plain

        # Pressing `u` again returns to the cards and preserves selection.
        await pilot.press("u")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert not app.pulse_view
        assert len(cards(app)) == 10
        assert app.selected().provider == "claude" and app.selected().slot == "2"

        # #pool button hides on Claude/Codex filters and reappears on AGY / All.
        assert app.query_one("#pool", Button).display
        await pilot.click("#filter-claude")
        await pilot.pause()
        assert not app.query_one("#pool", Button).display
        await pilot.click("#filter-agy")
        await pilot.pause()
        assert app.query_one("#pool", Button).display

        # Medium-wide screens (160–185 cols) show cards + side-by-side PulsePanel without pressing `u`.
        await pilot.click("#all")
        await pilot.resize_terminal(160, 36)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.plan.pulse >= 38
        assert len(cards(app)) == 10 and len(app.query(PulsePanel)) == 1


def test_pulse_partial_days_account_info_benefits_and_details_chain_uncapped():
    from rota.domain.insights import Binding as CapBinding
    from rota.domain.insights import Blackout, Insights
    from rota.domain.models import Account, Benefit, Window
    from rota.domain.pulse import Pulse
    from rota.ui import WARN, AccountInfoDialog, PulsePanel

    now = time.time()
    data = Pulse(
        api_cost={"claude": 240.0},
        today_cost=35.0,
        daily_cost=[
            (d, float(i * 10 + 5)) for i, d in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Today"))
        ],
    )
    compact_money = "\n".join(t.plain for t in PulsePanel.section_money(data, 44, compact=True))
    assert "Today · $35" in compact_money
    partial_days = PulsePanel.section_days(data, 50, max_rows=4)
    assert len(partial_days) == 4  # header + last 3 days ending in Today
    assert "Today" in partial_days[-1].plain and "Fri" in partial_days[1].plain
    assert PulsePanel.section_days(data, 50, max_rows=2) == []

    acct = Account(
        "claude",
        "1",
        "Personal",
        "k1",
        active=True,
        status="ok",
        observed_at=now,
        plan="Ultra",
        windows=(Window("sevenDay", "Weekly", 24.0, now + 4 * 86400),),
        benefits=(
            Benefit("Reset coupons", "2 available"),
            Benefit("Extra usage", "4.20 / 30 USD"),
            Benefit("Gemini pool covers", "Argon, Flash", source="meta"),
        ),
    )
    pulse = Pulse(
        insights=Insights(
            bindings={acct.key: CapBinding("weekly", 18.0, 4.2, 1.05, 100.0)},
            blackouts={"claude": Blackout(0.0, None, 0.0, 20.0, uncapped=("1", "2"))},
        )
    )
    info = AccountInfoDialog(acct, pulse=pulse).body_text().plain
    assert "Benefits & coverage" in info
    assert "2 available" in info and "4.20 / 30 USD" in info and "Argon, Flash" in info
    assert "Operational insights" in info
    assert "4.2 full bursts left" in info
    assert "no 5-hour cap on #1, #2 · weekly headroom governs" in info
    assert "lasts 0m" not in info
    assert WARN  # sanity check palette import


async def test_details_inspector_ultra_copy_chain_uncapped_and_status_warn(tmp_path):
    from rota.domain.insights import Blackout, Insights
    from rota.domain.pulse import Pulse
    from rota.ui import WARN

    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(170, 48)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        app.pulse = Pulse(
            insights=Insights(blackouts={"claude": Blackout(0.0, None, 0.0, 18.0, uncapped=("1", "3"))})
        )
        # Select Claude #3 (Ultra, weekly-only)
        app.select(next(a.key for a in monitor.providers["claude"].collect().accounts if a.slot == "3"))
        await pilot.pause()
        details_widget = app.query_one("#details", Static)
        assert "Ultra" in str(details_widget.border_title)
        detail = details_widget.render().plain
        assert "not capped on Ultra" in detail
        assert "Ultra verification is not established" not in detail
        assert "no 5-hour cap on #1, #3 · weekly headroom governs" in detail
        assert "lasts 0m" not in detail

        # Lowercase 'held' in status message highlights in WARN
        app.status("Switch held · target session busy")
        rendered_status = app.query_one("#status", Static).render()
        assert any(WARN in str(span.style) for span in rendered_status.spans)


def test_external_clipboard_utf16_bom_for_wsl_clip(monkeypatch):
    from types import SimpleNamespace

    from rota import ui

    calls = []

    def fake_run(argv, *, input=b"", timeout=None, check=False, stdout=None, stderr=None):
        calls.append((list(argv), input))
        return SimpleNamespace(returncode=0)

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,123,0")
    monkeypatch.setattr(
        ui.shutil,
        "which",
        lambda name: (
            "/usr/bin/tmux"
            if name == "tmux"
            else "/mnt/c/Windows/System32/clip.exe"
            if name == "clip.exe"
            else None
        ),
    )
    monkeypatch.setattr(ui.subprocess, "run", fake_run)

    sample = "복사 테스트 · #3 [Education] ▸▸"
    ui._write_external_clipboard(sample)
    assert len(calls) == 2
    assert calls[0][0] == ["/usr/bin/tmux", "load-buffer", "-w", "-"]
    assert calls[0][1] == sample.encode("utf-8")
    assert calls[1][0] == ["/mnt/c/Windows/System32/clip.exe"]
    assert calls[1][1] == sample.encode("utf-16")
    assert calls[1][1].startswith(b"\xff\xfe")

    # Non-zero exit from clip.exe / wl-copy falls back cleanly to X11 xclip.
    calls.clear()
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(ui.os.path, "isfile", lambda _p: False)
    monkeypatch.setattr(
        ui.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"clip.exe", "wl-copy", "xclip"} else None,
    )

    def fallback_run(argv, *, input=b"", timeout=None, check=False, stdout=None, stderr=None):
        calls.append((list(argv), input))
        return SimpleNamespace(returncode=0 if "xclip" in argv[0] else 1)

    monkeypatch.setattr(ui.subprocess, "run", fallback_run)
    ui._write_external_clipboard("fallback ok")
    assert [c[0][0] for c in calls] == ["/usr/bin/clip.exe", "/usr/bin/wl-copy", "/usr/bin/xclip"]
    assert calls[-1][1] == b"fallback ok"


async def test_drag_to_copy_announces_toast_and_status_without_switching_card(tmp_path):
    from rota.ui import OK, clean_selected_text

    assert clean_selected_text("hello   \n  world    \n") == "hello\n  world"
    assert clean_selected_text("     \n   ") == ""

    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(160, 44)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        initial_key = app.selected_key
        other_card = next(c for k, c in app.cards.items() if k != initial_key)
        # Drag across `other_card` (unselected): must copy text, show toast + OK status, and NOT select `other_card`.
        await pilot.mouse_down(other_card, offset=(2, 0))
        await pilot.mouse_up(other_card, offset=(16, 0))
        await pilot.pause()

        assert app.selected_key == initial_key
        assert app.clipboard
        assert not app.clipboard.endswith("   ")
        assert app.message.startswith("Copied · ")
        status_render = app.query_one("#status", Static).render()
        assert any(OK in str(span.style) for span in status_render.spans)
        assert len(app._notifications) == 1
        assert next(iter(app._notifications)).message.startswith("Copied · ")

        # Pressing `ctrl+c` while text is selected keeps the stripped text (no fit() right-padding).
        dragged_clean = app.clipboard
        app._clipboard = "untouched"
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert app.clipboard == dragged_clean
        assert not app.clipboard.endswith("   ")

        # Clear selection by clicking once, then press `y` to yank the selected account's label.
        app.screen.clear_selection()
        expected_label = app.selected().label
        await pilot.press("y")
        await pilot.pause()
        assert app.clipboard == expected_label
        assert f'"{expected_label}"' in app.message


async def test_codex_education_card_details_and_modal_credit_sizing(tmp_path):
    import time

    from rota.domain.models import Account, Benefit, ProviderState, Window
    from rota.domain.pulse import Pulse
    from rota.records.ledger import CodexCreditStats
    from rota.ui import AccountInfoDialog, benefit_line, brief_parts, card_benefits

    now = time.time()
    edu = Account(
        "codex",
        "3",
        "student@uni.ac.kr",
        "edu-key",
        status="ok",
        observed_at=now,
        plan="Edu",
        account_id="edu-acct-id",
        windows=(
            Window("fiveHour", "5 hour", 0.0, now + 18000),
            Window("weekly", "Weekly", 0.0, now + 604800),
        ),
        benefits=(
            Benefit("Reset coupons", "0 available"),
            Benefit("Credits", "available · balance not disclosed"),
        ),
    )
    # Compact header skips 0 coupons and shows `¤ pool` instead of `¤ available · ⟲ 0`.
    assert brief_parts(edu.benefits) == ["¤ pool"]
    # Roomy/full card suppresses 0 Pro coupons on Edu and explains the overflow pool.
    c_bens = card_benefits(edu)
    assert len(c_bens) == 1
    assert "monthly Edu pool · used only after 5h/7d hit 100%" in c_bens[0].value

    # Disclosed Included credits (`used / limit`) renders a visual progress bar.
    capped = Benefit("Included credits", "120 / 500 (380 left) · resets 12/01")
    b_line = benefit_line(capped, 10, 72, "full").plain
    assert "24%" in b_line and "120 / 500" in b_line

    stats = CodexCreditStats(
        account_mtd={},
        model_medians=(("gpt-6.1-sol", 1.36, 50), ("gpt-6-astra", 8.37, 20)),
    )
    pulse = Pulse(codex_credits=stats)
    info = AccountInfoDialog(edu, pulse=pulse).body_text().plain
    assert "Codex Edu & monthly credits" in info
    assert "Included 5-hour and Weekly windows spend first (0 credits)" in info
    assert "1,000 credits = $40" in info
    assert "500 cr ≈ 14 sessions" in info

    # Also verify live #details rendering when selecting Codex #3 Education on the board.
    class EduCodexProvider:
        id = "codex"
        title = "OpenAI Codex"

        def collect(self, force=False):
            return ProviderState("codex", "OpenAI Codex", [edu])

    monitor = Monitor({"codex": EduCodexProvider()}, tmp_path, ledger=False, aftercare=False)
    app = MonitorApp(monitor, demo=False)
    async with app.run_test(size=(160, 44)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        app.pulse = pulse
        app.select(edu.key)
        await pilot.pause()
        detail = app.query_one("#details", Static).render().plain
        assert "Edu pool" in detail
        assert "5h & Weekly spend first (0 cr)" in detail
        assert "Estimate" in detail
        assert "sol ~34 cr" in detail and "e.g. 500 cr ≈ 14 sol / 2 astra" in detail

    # Edge cases: pooled Edu account with explicit `Credits: none` vs disclosed `balance=1250`,
    # plus colliding model suffixes (`gpt-5.3-codex` vs `gpt-5.2-codex`).
    from rota.ui import codex_credit_detail_lines

    edu_none = replace(edu, benefits=(Benefit("Credits", "none"),))
    none_lines = "\n".join(t.plain for t in codex_credit_detail_lines(edu_none, pulse, 9, 140))
    assert "no overflow credits reported" in none_lines
    assert "500 cr" not in none_lines

    edu_bal = replace(edu, benefits=(Benefit("Credits", "1250"),))
    collide_pulse = Pulse(
        codex_credits=CodexCreditStats(
            account_mtd={"edu-acct-id": (2, 4.0)},
            model_medians=(("gpt-5.3-codex", 1.0, 10), ("gpt-5.2-codex", 2.0, 8)),
        )
    )
    bal_lines = "\n".join(t.plain for t in codex_credit_detail_lines(edu_bal, collide_pulse, 9, 140))
    assert "1,250 cr (≈ $50 API)" in bal_lines
    assert "5.3-codex" in bal_lines and "5.2-codex" in bal_lines
    bal_modal = AccountInfoDialog(edu_bal, pulse=collide_pulse).body_text().plain
    assert "Available balance: 1,250 credits" in bal_modal


async def test_credit_cap_dialog_sets_and_clears_edu_7000_cap(tmp_path):
    """Pressing `c` on Codex Education opens `CreditCapDialog`, saves a 7,000 cr cap with auto 1st-UTC reset,
    updates the card progress bar & `#details` session capacity immediately, and clears cleanly."""
    from textual.widgets import Button, Input, Static

    from rota.domain.models import Account, Benefit, ProviderState, Window
    from rota.domain.pulse import Pulse
    from rota.engine.monitor import Monitor
    from rota.records.ledger import CodexCreditStats
    from rota.ui import CreditCapDialog, MonitorApp

    now = time.time()
    edu = Account(
        provider="codex",
        slot="3",
        label="student1@uni.ac.kr",
        identity="student1@uni.ac.kr|org-uni|False",
        status="ok",
        observed_at=now,
        plan="Edu",
        account_id="edu-uni-3",
        windows=(
            Window("fiveHour", "5 hour", 0.0, now + 18000),
            Window("weekly", "Weekly", 0.0, now + 604800),
        ),
        benefits=(
            Benefit("Reset coupons", "0 available"),
            Benefit("Credits", "available · balance not disclosed"),
            Benefit("Subscription start", "2026-06-01T00:00:00+00:00", "meta"),
        ),
    )

    class EduProvider:
        id = "codex"
        title = "OpenAI Codex"

        def collect(self, force=False):
            return ProviderState("codex", "OpenAI Codex", [edu])

    stats = CodexCreditStats(
        account_mtd={"edu-uni-3": (2, 2.72)},
        model_medians=(("gpt-6.1-sol", 1.36, 50), ("gpt-6-astra", 8.37, 20)),
        account_overage={},
    )
    monitor = Monitor({"codex": EduProvider()}, tmp_path, ledger=False, aftercare=False)
    app = MonitorApp(monitor, demo=False)
    async with app.run_test(size=(160, 44)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        app.select(edu.key)
        await pilot.press("c")
        await pilot.pause()
        assert isinstance(app.screen, CreditCapDialog)
        cap_input = app.screen.query_one("#cap-limit", Input)
        cap_input.value = "7000"
        await pilot.click("#save")
        await pilot.pause()
        await app.workers.wait_for_complete()
        app.pulse = Pulse(codex_credits=stats)
        app.update_details()
        await pilot.pause()

        card_txt = app.cards[edu.key].render().plain
        assert "0 / 7000 · @" in card_txt and "…" not in card_txt
        detail = app.query_one("#details", Static).render().plain
        assert "cap 0 / 7000 · @" in detail and "(7,000 cr left · local)" in detail
        assert "matches contract" in detail
        assert "0 cr billed (2 sess / $2.7 absorbed by 5h/7d)" in detail
        assert "7,000 cr left ≈ 205 sol / 33 astra" in detail

        # Clear the cap via `c` -> `#clear` button and confirm fallback returns cleanly.
        await pilot.press("c")
        await pilot.pause()
        assert isinstance(app.screen, CreditCapDialog)
        clear_btn = app.screen.query_one("#clear", Button)
        assert clear_btn is not None
        await pilot.click("#clear")
        await pilot.pause()
        await app.workers.wait_for_complete()
        card_after = app.cards[edu.key].render().plain
        assert "monthly Edu pool" in card_after


async def test_credit_cap_custom_reset_day_offset_roundtrip_and_modal_guard(tmp_path):
    """Custom `reset_day=15` + `offset=250` preserves `250` on reopen, blocks modal stacking on `c`,
    and renders full local cap metadata even on non-pooled Pro accounts with `Credits=none`."""
    from textual.widgets import Button, Input, Static

    from rota.domain.models import Account, Benefit, ProviderState, Window
    from rota.engine.monitor import Monitor
    from rota.ui import CreditCapDialog, MonitorApp

    now = time.time()
    pro_acct = Account(
        provider="codex",
        slot="1",
        label="pro@user.example",
        identity="pro@user.example|org-pro|False",
        status="ok",
        observed_at=now,
        plan="Pro",
        account_id="pro-1",
        windows=(Window("fiveHour", "5 hour", 10.0, now + 18000),),
        benefits=(Benefit("Credits", "none"),),
    )

    class ProProvider:
        id = "codex"
        title = "OpenAI Codex"

        def collect(self, force=False):
            return ProviderState("codex", "OpenAI Codex", [pro_acct])

    monitor = Monitor({"codex": ProProvider()}, tmp_path, ledger=False, aftercare=False)
    app = MonitorApp(monitor, demo=False)
    async with app.run_test(size=(160, 44)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        app.select(pro_acct.key)
        await pilot.press("c")
        await pilot.pause()
        assert isinstance(app.screen, CreditCapDialog)
        app.screen.query_one("#cap-limit", Input).value = "7000"
        app.screen.query_one("#cap-reset", Input).value = "15"
        app.screen.query_one("#cap-offset", Input).value = "250"

        # Focus Save button (non-Input) and press `c` -> must NOT stack a second CreditCapDialog!
        app.screen.query_one("#save", Button).focus()
        await pilot.pause()
        await pilot.press("c")
        await pilot.pause()
        assert sum(isinstance(s, CreditCapDialog) for s in app.screen_stack) == 1

        await pilot.click("#save")
        await pilot.pause()
        await app.workers.wait_for_complete()

        detail = app.query_one("#details", Static).render().plain
        assert "(6,750 cr left · local)" in detail
        assert "saved · day 15 UTC" in detail
        assert "+250 cr manual" in detail

        # Reopen `CreditCapDialog` via `c` -> `#cap-offset` must still show "250", not "0"!
        await pilot.press("c")
        await pilot.pause()
        assert isinstance(app.screen, CreditCapDialog)
        assert app.screen.query_one("#cap-reset", Input).value == "15"
        assert app.screen.query_one("#cap-offset", Input).value == "250"

        # Setting Pro tier `500` via `#cap-pro-tier` renders compact `Pro+` badge on card (and `Pro $500` in details),
        # while `Clear` restores `Pro`!
        app.screen.query_one("#cap-pro-tier", Input).value = "500"
        app.screen.query_one("#cap-limit", Input).value = ""
        await pilot.click("#save")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert " Pro+ " in app.cards[pro_acct.key].render().plain
        assert "Pro $500" in str(app.query_one("#details", Static).border_title)

        await pilot.press("c")
        await pilot.pause()
        assert isinstance(app.screen, CreditCapDialog)
        assert app.screen.query_one("#cap-pro-tier", Input).value == "500"
        await pilot.click("#clear")
        await pilot.pause()
        await app.workers.wait_for_complete()
        card_plain = app.cards[pro_acct.key].render().plain
        assert "  Pro  " in card_plain and "Pro+" not in card_plain


def test_compact_tier_badges_preserve_alignment_and_distinct_styles():
    """Two-level family-tinted badge scales (`Claude` clay-terracotta, `Codex` pine-viridian, `AGY` slate-cobalt,
    `Pro+` crown gold) keep 7 distinct 256-color pill backgrounds (`!= PANEL`), CVD-safe redundant bar glyphs,
    and anchored `Edu` / `Pro+` badges on 48-col `compact` cards."""
    from rich.color import ColorSystem
    from rich.style import Style

    from rota.domain.models import Account, Benefit
    from rota.domain.pulse import Pulse
    from rota.ui import (
        BAD,
        BADGE_AGY_HIGH,
        BADGE_AGY_LITE,
        BADGE_APEX,
        BADGE_CLAUDE_HIGH,
        BADGE_CLAUDE_LITE,
        BADGE_CODEX_HIGH,
        BADGE_CODEX_LITE,
        OK_BAR,
        PANEL,
        WARN,
        CardData,
        PulsePanel,
        bar,
        brief_parts,
        header_line,
        percent,
        plan_badge,
    )

    assert plan_badge("codex", "Pro $500") == ("Pro+", BADGE_APEX)
    assert plan_badge("codex", "Pro") == ("Pro", BADGE_CODEX_HIGH)
    assert plan_badge("codex", "Pro $100") == ("Pro-", BADGE_CODEX_LITE)
    assert plan_badge("codex", "Edu") == ("Edu", BADGE_CODEX_LITE)
    assert plan_badge("agy", "Ultra") == ("Ultra", BADGE_AGY_HIGH)
    assert plan_badge("agy", "Ultra Lite") == ("Ultra-", BADGE_AGY_LITE)
    assert plan_badge("claude", "Ultra") == ("Ultra", BADGE_CLAUDE_HIGH)
    assert plan_badge("claude", "Max") == ("Max", BADGE_CLAUDE_LITE)
    assert plan_badge("claude", "Pro") == ("Pro", BADGE_CLAUDE_LITE)

    # All 7 family/crown badge tokens must map to 7 distinct 8-bit pill backgrounds strictly `!= PANEL`!
    panel_8bit = Style.parse(f"on {PANEL}").bgcolor.downgrade(ColorSystem.EIGHT_BIT).number
    all_badge_tokens = (
        BADGE_CLAUDE_LITE,
        BADGE_CLAUDE_HIGH,
        BADGE_CODEX_LITE,
        BADGE_CODEX_HIGH,
        BADGE_AGY_LITE,
        BADGE_AGY_HIGH,
        BADGE_APEX,
    )
    bg_8bit = [Style.parse(st).bgcolor.downgrade(ColorSystem.EIGHT_BIT).number for st in all_badge_tokens]
    assert all(idx != panel_8bit for idx in bg_8bit)
    assert len(set(bg_8bit)) == 7

    # CVD-safe redundant bar glyph textures (<70% `━`, 70–89% `═`, ≥90% `▓` + underlined `%`)
    assert "━" in bar(42, 12).plain and "═" not in bar(42, 12).plain
    assert "═" in bar(78, 12).plain and "━" not in bar(78, 12).plain
    assert "▓" in bar(94, 12).plain and "━" not in bar(94, 12).plain
    assert Style.parse(str(percent(94).style)).underline is True
    assert OK_BAR != WARN and WARN != BAD and OK_BAR != BAD

    # PulsePanel renders family `●` dots on top models and `▲` live current-hour cursor on 24h rhythm axis
    p_sample = Pulse(
        api_cost={"claude": 200.0, "codex": 100.0},
        by_model={"claude-opus-5-5": 200.0, "gpt-6-astra": 100.0},
        hourly_cost=[float(h + 1) for h in range(24)],
    )
    money_txt = "\n".join(t.plain for t in PulsePanel.section_money(p_sample, 72))
    rhythm_txt = "\n".join(t.plain for t in PulsePanel.section_rhythm(p_sample, 40))
    assert "Top models · ● claude-opus-5-5 $200  ·  ● gpt-6-astra $100" in money_txt
    assert "▲" in rhythm_txt and "▲ now" in rhythm_txt

    # Zero-balance `Credits: 0` is suppressed in compact `brief_parts`, and `Included credits` omits "left".
    assert brief_parts((Benefit("Credits", "0"), Benefit("Reset coupons", "2 available"))) == ["⟲ 2"]
    assert brief_parts((Benefit("Included credits", "3579 / 7000 · @ 12/01"),)) == ["◈ 3,421"]

    now = 1_790_000_000.0
    peers = [
        CardData(Account("codex", "1", "user@a.com", "k1", status="ok", observed_at=now, plan="Pro"), (), ()),
        CardData(
            Account(
                "codex",
                "2",
                "demoagentcodex1@gmail.com",
                "k2",
                active=True,
                status="ok",
                observed_at=now,
                plan="Pro $500",
                benefits=(Benefit("Credits", "0"), Benefit("Reset coupons", "2 available")),
            ),
            (),
            (),
        ),
        CardData(
            Account(
                "codex",
                "3",
                "student1@uni.ac.kr",
                "k3",
                status="ok",
                observed_at=now,
                plan="Edu",
                benefits=(Benefit("Included credits", "3579 / 7000 · @ 12/01"),),
            ),
            (),
            (),
        ),
    ]
    h1 = header_line(peers[0], 68, "full", now, peers).plain
    h2 = header_line(peers[1], 68, "full", now, peers).plain
    h3 = header_line(peers[2], 68, "full", now, peers).plain
    assert " Pro+ " in h2 and "Pro $500" not in h2
    # `ACTIVE` / timestamp column starts at the exact same offset across Pro (3), Pro+ (4), and Edu (3)!
    assert h1.index("just now") == h2.index("just now") == h3.index("just now")

    # Even on 48-col `compact` cards with credit/coupon facts, `Pro+` and `Edu` stay anchored instead of dropping!
    c2 = header_line(peers[1], 48, "compact", now, peers).plain
    c3 = header_line(peers[2], 48, "compact", now, peers).plain
    assert " Pro+ " in c2 and "⟲ 2" in c2 and "¤ 0" not in c2
    assert " Edu " in c3 and "◈ 3,421" in c3


def test_status_label_says_what_is_wrong():
    from rota.domain.diagnostics import status_label
    from rota.domain.models import Account

    now = 1_000_000.0
    base = Account("claude", "1", "one@example.test", "one@example.test||False", status="unavailable")
    assert (
        status_label(replace(base, error="http-429", retry_at=now + 42 * 60), now)
        == "backing off · retry 42m"
    )
    assert status_label(replace(base, error="http-429", retry_at=now - 5), now) == "rate limited · retrying"
    assert status_label(replace(base, error="http-401"), now) == "login expired"
    assert status_label(replace(base, status="token_expired"), now) == "login expired"
    assert status_label(replace(base, status="relogin_required"), now) == "sign in again"
    assert status_label(replace(base, error="timeout", retry_at=now + 90), now) == "lookup failed · retry 1m"
    assert status_label(replace(base, status="ok"), now) == "stale"


def test_pulse_alerts_name_accounts_and_actions_even_when_narrow():
    from rota.domain.insights import Blackout, Failover, Insights, Prewarm, StopWork
    from rota.domain.pulse import Pulse
    from rota.ui.pulse_view import PulsePanel
    from rota.ui.theme import ALERT_BAD, ALERT_OK, ALERT_ROUTE, ALERT_WARN

    now = 4242424242.0
    data = Pulse(
        insights=Insights(
            stop=StopWork(
                4242.0, 42, "5h window nearly spent", now + 3600, provider="agy", slot="2", used=99
            ),
            blackouts={"codex": Blackout(3600.0, 7200.0, 3600.0, 42.0)},
            failover=Failover("agy", "claude", 42.0, -42.0, 42),
            prewarms={"codex": Prewarm("4", "Standby", 4200.0)},
        ),
    )
    for width in (38, 160):
        lines = PulsePanel.section_now(data, width, now)
        assert all(line.cell_len <= width for line in lines)
        joined = " ".join(line.plain.strip() for line in lines)
        assert "SLOW DOWN  Antigravity #2 · 5h quota 99% used → pause or run /compact" in joined
        assert "first 5h reset" in joined
        assert "All providers · ~4,242 tokens read per output token in 30 min" in joined
        assert "BLACKOUT  Codex · 5h quota may run out in 1h00m even with account switches → pause" in joined
        assert (
            "SHIFT WORK  Antigravity · quota use 42 percentage points above an even pace → use Claude"
            in joined
        )
        assert "for about 42m" in joined and "Claude · 42 percentage points below an even pace" in joined
        assert "PRE-WARM  Codex #4 · 5h window hasn't started → send one request now" in joined
        for tag, style in (
            ("SLOW DOWN", ALERT_BAD),
            ("BLACKOUT", ALERT_WARN),
            ("SHIFT WORK", ALERT_ROUTE),
            ("PRE-WARM", ALERT_OK),
        ):
            assert any(
                span.style == style for span in next(line for line in lines if tag in line.plain).spans
            )
    data.insights.stop = StopWork(float("inf"), 42, "late-night loop", None)
    joined = "\n".join(line.plain for line in PulsePanel.section_now(data, 100, now))
    assert "All providers · little output overnight" in joined
    assert "tokens read with no output in 30 min" in joined
    assert PulsePanel.section_now(Pulse(insights=Insights()), 100, now) == []


def test_pulse_history_explains_quota_and_api_cost_units():
    from rota.domain.pulse import Pulse, ValueRow
    from rota.ui.pulse_view import PulsePanel

    data = Pulse(
        hourly=[4242.0] + [0.0] * 23,
        daily=[("Tue", 4200.0), ("Today", 42.0)],
        values=[ValueRow("agy", "4", "Standby", "Pro", 42, 100, 42)],
    )
    money = PulsePanel.section_money(data, 38, compact=True)
    assert money[0].plain == "Plan cost scaled by quota used"
    assert "Antigravity · $42 of $100/mo" in money[1].plain
    assert "API cost needs local token records" in money[-1].plain
    rhythm = PulsePanel.section_rhythm(data, 38)
    assert "5h quotas used by local hour · 7 days" in rhythm[0].plain
    assert any("42.42 full 5h quotas in 7 days" in line.plain for line in rhythm)
    daily = PulsePanel.section_days(data, 38)
    assert "5h quotas used per day" in daily[0].plain
    assert daily[-1].plain.startswith("Today · 0.42")
    data.daily_cost = [("Today", 4242.0)]
    data.daily_split = [("Today", 4200.0, 42.0)]
    data.hourly_cost = [4242.0] + [0.0] * 23
    assert "API cost by local hour" in PulsePanel.section_rhythm(data, 38)[0].plain
    daily = PulsePanel.section_days(data, 48)
    assert "API cost per day" in daily[0].plain
    assert daily[-1].plain.startswith("Today · $4,242 · $4,200 other tokens")


def test_pulse_recent_usage_explains_cache_and_quota_cost():
    from rota.domain.insights import Insights, Leverage, Session
    from rota.domain.pulse import Pulse
    from rota.ui.pulse_view import PulsePanel

    data = Pulse(
        insights=Insights(
            leverages={
                "claude": Leverage("claude", 42.0, 10.0, 4.2, 0.42, 0.84, True),
                "codex": Leverage("codex", 42.0, None, None, None, None, False),
            },
            sessions={
                "claude": Session("claude", "claude-opus-5-5", 42000, 120, 2520, 0.42),
                "codex": Session("codex", "gpt-6-astra", 4242, 420, 0, 0),
            },
        ),
    )
    text = "\n".join(line.plain for line in PulsePanel.section_recent(data, 140))
    assert "Recent usage" in text
    assert "Claude · $4.2 at API rates per 1% of quota used · last 30 min" in text
    assert "Codex · $42 at API rates · last 30 min" in text
    assert "42% of input from cache in last 30 min · down from 84% in prior 30 min" in text
    assert "last reply 2m ago · cache likely expires in 42m · /compact may cut input ~42%" in text
    assert "cache likely expired, next reply may cost more" in text


def test_pulse_keeps_complete_alerts_and_equal_bar_scales_when_space_is_short():
    from rota.domain.insights import Blackout, Failover, Insights, Prewarm, StopWork
    from rota.domain.pulse import Pulse
    from rota.ui.pulse_view import PulsePanel, _stack_pulse_blocks

    now = 4242424242.0
    data = Pulse(
        api_cost={"claude": 4242.0, "codex": 4242.0, "agy": 4242.0},
        daily_cost=[("Tue", 4242.0), ("Today", 4242.0)],
        insights=Insights(
            stop=StopWork(4242.0, 42, "late-night loop", None),
            blackouts={"codex": Blackout(3600.0, 7200.0, 3600.0, 42.0)},
            failover=Failover("agy", "claude", 42.0, -42.0, 42),
            prewarms={"codex": Prewarm("4", "Standby", 4200.0)},
        ),
    )
    alerts = PulsePanel.section_now(data, 48, now, max_rows=9)
    joined = " ".join(line.plain.strip() for line in alerts)
    assert "→ pause or run /compact" in joined
    assert "→ use Claude" in joined
    assert "PRE-WARM" not in joined or "→ send one request now" in joined
    assert "tokens read per output token" not in joined
    providers = PulsePanel.section_money(data, 34, compact=True)[1:4]
    days = PulsePanel.section_days(data, 34)[1:]
    for rows in (providers, days):
        counts = {row.plain.count("━") + row.plain.count("╍") for row in rows}
        assert len(counts) == 1 and counts != {0}
    data.insights = Insights(failover=data.insights.failover)
    blocks = [("alerts", None), ("money", PulsePanel.section_money(data, 34, compact=True))]
    lines = _stack_pulse_blocks(blocks, data, 34, 13, now)
    joined = " ".join(line.plain.strip() for line in lines)
    assert "→ use Claude" in joined and "Today · $0.0" in joined
    assert "below an even pace" not in joined
