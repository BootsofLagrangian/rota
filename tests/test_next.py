"""The Next panel and the layout that puts it, and Pulse, under cards laid side by side."""

import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

from rota.domain.forecast import Estimate
from rota.domain.insights import Insights, Misbilled
from rota.domain.models import Account, Benefit, Window
from rota.domain.pulse import Pulse
from rota.engine.monitor import Monitor
from rota.engine.replay import pack, unpack
from rota.providers.builtin import benefits_from_usage
from rota.providers.demo import providers, seed_history
from rota.system.procs import Stale
from rota.ui import AccountCard, CardData, MonitorApp, PulsePanel, event_lines, upcoming
from rota.ui.cards import legend_lines, panel_footer
from rota.ui.next_view import attention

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


def test_events_are_in_time_order_across_accounts_and_leave_out_unused_windows():
    cards = [
        card(
            "1",
            Window("weekly", "Weekly", 40.0, NOW + 2 * DAY),
            Window("fable", "Fable", 8.0, NOW + 2 * DAY + 30),
        ),
        card(
            "2",
            Window("fiveHour", "5 hour", 0.0, NOW + HOUR),  # idle: nothing comes back at its reset
            Window("weekly", "Weekly", 90.0, NOW + 3 * DAY),
            forecasts=(Estimate(None, "?"), Estimate(120, "Growing")),
            benefits=(Benefit("Reset coupons", "2 available", expires_at=NOW + DAY),),
        ),
        card("3", Window("weekly", "Weekly", 50.0, NOW + HOUR), disabled=True),
        card("4", benefits=(Benefit("Reset coupons", "0 available", expires_at=NOW + HOUR),)),
        card("5", Window("weekly", "Weekly", 50.0, NOW - 1)),
    ]
    assert [(e.slot, e.what, e.urgent, e.rough) for e in upcoming(cards, NOW)] == [
        ("2", "Weekly at 100% ⟲2", True, True),
        ("2", "first of 2 coupons expires", True, False),
        ("1", "Weekly, Fable reset", False, False),
        ("2", "Weekly resets", False, False),
    ]


def test_a_window_that_resets_before_it_fills_is_only_a_reset():
    data = card("1", Window("weekly", "Weekly", 90.0, NOW + HOUR), forecasts=(Estimate(120, "Growing"),))
    assert [e.what for e in upcoming([data], NOW)] == ["Weekly resets"]


def test_an_estimate_stays_at_its_clock_time_while_the_card_ages():
    data = card("1", Window("weekly", "Weekly", 90.0, NOW + DAY), forecasts=(Estimate(5, "Growing"),))
    data.built_at = NOW
    assert upcoming([data], NOW)[0].at == upcoming([data], NOW + 240)[0].at == NOW + 300


def test_grouped_resets_take_the_earliest_time_and_percentages_never_round_to_a_limit():
    cards = [
        card("1", Window("a", "A", 5.0, NOW + 720), Window("b", "B", 99.6, NOW + 600)),
        card("2", Window("weekly", "Weekly", 0.4, NOW + 660)),
    ]
    events = upcoming(cards, NOW)
    assert [(e.slot, e.at) for e in events] == [("1", NOW + 600), ("2", NOW + 660)]
    assert " 99%" in event_lines(events, 64, 4, NOW)[0].plain


def test_a_panel_measured_for_pulse_draws_all_of_it():
    days = [(d, 5.0) for d in ("Fri", "Sat", "Sun", "Mon", "Tue", "Wed", "Today")]
    data = Pulse(api_cost={"claude": 240.0}, today_cost=5.0, daily_cost=days)
    for width in (50, 70, 110):
        for room in range(5, 30):
            rows = PulsePanel.rows_needed(data, width, room)
            shown = [x.plain for x in PulsePanel.body_lines(data, width, rows)]
            assert rows <= room and shown == [x.plain for x in PulsePanel.body_lines(data, width, room)]


def test_event_rows_fit_every_width_and_say_what_is_left_out():
    cards = [card(str(i), Window("weekly", "Weekly", 10.0 + i, NOW + i * DAY)) for i in range(1, 9)]
    events = upcoming(cards, NOW)
    for width in (24, 40, 64, 120, 230):
        lines = event_lines(events, width, 4, NOW)
        assert len(lines) <= 4 and all(line.cell_len == width for line in lines), width
    narrow = "\n".join(line.plain for line in event_lines(events, 64, 4, NOW))
    assert "+5 later" in narrow and "#3" in narrow and "#4" not in narrow
    wide = "\n".join(line.plain for line in event_lines(events, 230, 4, NOW))
    assert "later" not in wide and all(f"#{i} " in wide for i in range(1, 9))
    assert "Nothing resets" in event_lines([], 40, 4, NOW)[0].plain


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


def test_five_hour_windows_on_roomy_plans_show_only_when_they_matter():
    def slots(plan, used, minutes=None):
        data = card(
            "1",
            Window("fiveHour", "5 hour", used, NOW + 2 * HOUR),
            forecasts=(Estimate(minutes, "?"),),
            plan=plan,
        )
        return [e.what for e in upcoming([data], NOW)]

    for plan in ("Ultra", "Special", "Max 20x"):
        assert slots(plan, 50.0) == []
        assert slots(plan, 92.0) == ["5 hour resets"]
        assert slots(plan, 50.0, minutes=30) == ["5 hour at 100%", "5 hour resets"]
    assert slots("Edu", 50.0) == slots("Pro", 50.0) == slots("", 50.0) == ["5 hour resets"]


def test_a_full_window_says_when_the_account_holds_a_coupon():
    def whats(coupon, used=60.0, minutes=60):
        window = Window("weekly", "Weekly", used, NOW + DAY)
        data = card("1", window, forecasts=(Estimate(minutes, "?"),), benefits=(coupon,))
        return [e.what for e in upcoming([data], NOW)]

    assert whats(Benefit("Reset coupons", "1 available")) == ["Weekly at 100% ⟲1", "Weekly resets"]
    assert whats(Benefit("Reset coupons", "1 available"), 100.0, None) == ["Weekly resets ⟲1"]
    assert whats(Benefit("Reset coupons", "3 available", expires_at=NOW - 1))[0] == "Weekly at 100% ⟲"
    gone = Benefit("Reset coupons", "1 available", expires_at=NOW - 1)
    assert (
        whats(gone) == whats(Benefit("Reset coupons", "0 available")) == ["Weekly at 100%", "Weekly resets"]
    )


async def settle(app, pilot):
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


async def test_wide_board_puts_every_provider_side_by_side_with_next_and_pulse_below(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    seed_history(monitor)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(238, 50)) as pilot:
        await settle(app, pilot)
        assert app.plan.columns == (("claude",), ("codex",), ("agy",))
        assert app.plan.density == "full" and app.plan.pulse_below and not app.plan.pulse
        below, board = app.query_one("#below"), app.query_one("#board")
        assert below.region.y == board.region.bottom  # directly under the cards, no gap between
        assert app.query_one("#next").size.width and app.query_one("#pulse-below").display

        # A short terminal gives its rows to the cards.
        await pilot.resize_terminal(80, 20)
        await settle(app, pilot)
        assert not app.query_one("#below").display and len(app.query(AccountCard)) == 10


async def test_providers_go_side_by_side_before_pulse_gets_a_column(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(122, 17)) as pilot:
        await settle(app, pilot)
        two = [replace(s, accounts=s.accounts[:1]) for s in app.states if s.provider != "agy"]
        plan = app.make_plan(120, 17, two)
        assert plan.columns == (("claude",), ("codex",)) and plan.below and not plan.pulse


async def test_next_grows_when_the_pulse_brings_something_to_attend_to(tmp_path):
    monitor = Monitor(providers(), tmp_path, ledger=False, aftercare=False)
    app = MonitorApp(monitor, demo=True)
    async with app.run_test(size=(120, 60)) as pilot:
        await settle(app, pilot)
        billed = Misbilled("codex", "1", (("#2 two@example.test", 7, time.time()),), time.time(), True)
        app.pulse = Pulse(insights=Insights(misbilled={"codex": billed}))
        app.stale = {"codex": Stale("codex", time.time(), (SimpleNamespace(role="codex"),))}
        app.arrange()
        await settle(app, pilot)
        text = app.query_one("#next").render().plain
        assert "7 requests from old sessions billed to #2" in text and "example.test" not in text
        assert "resets" in text
        await pilot.click("#filter-claude")  # a filter shows only that provider's events
        await settle(app, pilot)
        text = app.query_one("#next").render().plain
        assert "Codex" not in text and "Claude #" in text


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
    move = SimpleNamespace(reason="Usage 95% · switch to #2", target="2")
    at = f"{datetime.fromtimestamp(NOW - HOUR):%H:%M}"
    full = panel_footer(gift, stay, NOW, 110).plain
    assert full.startswith("Early reset detected ") and at in full
    assert full.endswith(f" · #1 was 79%, #2 was 17% · {stay.reason}")
    assert panel_footer(gift, stay, NOW, 45).plain.endswith(f"{at} · Usage 2%")
    assert panel_footer(gift, stay, NOW, 34).plain.endswith(at)
    assert panel_footer(gift, stay, NOW, 22).plain == "Early reset detected"
    assert panel_footer(gift, move, NOW, 34).plain == move.reason  # a pending switch matters more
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
        app.apply_styles(app.plan, app.visible_states())
        for size in ((80, 24), (140, 40), (238, 50)):
            await pilot.resize_terminal(*size)
            await pilot.pause(0.2)
            rows = ["".join(seg.text for seg in strip) for strip in app.screen._compositor.render_strips()]
            said = [r for r in rows if "Early reset detected" in r]
            assert said and all("…" not in r.split("Early reset")[1].split("╯")[0] for r in said), size
