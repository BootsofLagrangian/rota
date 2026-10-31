import time
from dataclasses import replace

import pytest

from auth_monitor.forecast import estimate
from auth_monitor.history import History
from auth_monitor.models import Account, Benefit, ProviderState, SwitchResult, Window
from auth_monitor.providers import CCSwapProvider, parse_account
from auth_monitor.rotation import Policy, decide
from auth_monitor.service import Monitor

NOW = 1800000000.0


def account(slot="1", used=91, **kwargs):
    return Account(
        "claude",
        slot,
        "test",
        f"identity-{slot}",
        status="ok",
        observed_at=NOW,
        windows=(Window("fiveHour", "5h", used, NOW + 10000), Window("sevenDay", "week", 30, NOW + 86400)),
        **kwargs,
    )


def state(*accounts):
    return ProviderState("claude", "Claude", list(accounts))


def test_rotation_and_cooldown():
    s = state(account(active=True), account("2", 50), account("3", 20))
    assert decide(s, Policy(), NOW).target == "3"
    assert decide(s, Policy(), NOW, NOW - 10).target is None
    assert decide(state(account(used=89, active=True), account("2", 20)), Policy(), NOW).target is None


@pytest.mark.parametrize(
    "change",
    [
        {"disabled": True},
        {"switchable": False},
        {"status": "unavailable"},
        {"api_key": True},
        {"observed_at": NOW - 301},
        {"observed_at": NOW + 6},
        {"observed_at": None},
        {"limited_until": NOW + 60},
        {"windows": ()},
        {"windows": (Window("fiveHour", "5h", 1, NOW + 1000),)},
        {"windows": (Window("fiveHour", "5h", 1, NOW - 1), Window("sevenDay", "week", 1, NOW + 1000))},
        {"windows": (Window("fiveHour", "5h", None, NOW + 1000), Window("sevenDay", "week", 1, NOW + 1000))},
    ],
)
def test_unsafe_candidates_never_rotate(change):
    assert (
        decide(state(account(active=True), replace(account("2", 20), **change)), Policy(), NOW).target is None
    )


def test_missing_active_and_missing_global_windows_fail_closed():
    assert decide(state(account()), Policy(), NOW).target is None
    a = replace(account(active=True), windows=(Window("fiveHour", "5h", 99, NOW + 10000),))
    assert decide(state(a, account("2", 20)), Policy(), NOW).target is None


def test_agy_pool_is_independent():
    windows = (
        Window("gemini-5h", "G", 95, NOW + 10000, "gemini"),
        Window("gemini-weekly", "G", 10, NOW + 10000, "gemini"),
        Window("3p-5h", "C", 20, NOW + 10000, "3p"),
        Window("3p-weekly", "C", 10, NOW + 10000, "3p"),
    )
    a = replace(account(active=True), provider="agy", windows=windows)
    b = replace(a, slot="2", identity="2", active=False, windows=tuple(replace(w, used=5) for w in windows))
    s = ProviderState("agy", "AGY", [a, b])
    assert decide(s, Policy(pool="gemini"), NOW).target == "2"
    assert decide(s, Policy(pool="3p"), NOW).target is None


def samples(a, step=2):
    return [(NOW - i * 300, a.windows[0].used - i * step, a.windows[0].resets_at) for i in range(8, -1, -1)]


def test_estimate_conservative_and_burst_sensitive():
    a = account(used=50)
    result = estimate(a, a.windows[0], samples(a), NOW)
    assert result.minutes == 90  # (100 - 5 - 50) / (2/5 * 1.25)
    burst = samples(a)
    burst[-2] = (NOW - 300, 40, a.windows[0].resets_at)
    assert estimate(a, a.windows[0], burst, NOW).minutes is None  # backwards usage invalidates history
    burst = [(t, used if t < NOW else used + 10, reset) for t, used, reset in samples(a)]
    a = replace(a, windows=(replace(a.windows[0], used=60),))
    assert estimate(a, a.windows[0], burst, NOW).minutes < result.minutes


@pytest.mark.parametrize("kind", ["few", "idle", "stale", "reset", "gap", "coupon"])
def test_unreliable_estimate_suppressed(kind):
    a = account(used=50)
    data = samples(a)
    if kind == "few":
        data = data[-3:]
    if kind == "idle":
        data = [(t, 50, r) for t, _, r in data]
    if kind == "stale":
        a = replace(a, observed_at=NOW - 400)
    if kind == "reset":
        data = [(t, used, r - 100) for t, used, r in data]
    if kind == "gap":
        data = data[:2] + data[-2:]
    if kind == "coupon":
        data[-1] = (NOW, 10, a.windows[0].resets_at)
        a = replace(a, windows=(replace(a.windows[0], used=10),))
    assert estimate(a, a.windows[0], data, NOW).minutes is None


def test_history_dedup_identity_and_permissions(tmp_path):
    h = History(tmp_path)
    a = account()
    h.record([a], NOW)
    h.record([a], NOW)
    assert len(h.samples(a.key, "fiveHour", NOW)) == 1
    assert h.samples(replace(a, identity="new-owner").key, "fiveHour", NOW) == []
    assert h.path.stat().st_mode & 0o777 == 0o600


def test_history_notes_off_schedule_resets(tmp_path):
    from auth_monitor.insights import Blackout, blackout
    from auth_monitor.models import Account, ProviderState

    h = History(tmp_path)
    weekly = Window("weekly", "Weekly", 86.0, NOW + 4 * 86400)
    a = Account("codex", "2", "Studio", "id", active=True, status="ok", observed_at=NOW, windows=(weekly,))
    h.record([a], NOW)
    # Usage falls back three and a half days before the advertised reset: an off-schedule reset.
    cleared = replace(
        a, observed_at=NOW + 600, windows=(replace(weekly, used=0.0, resets_at=NOW + 600 + 7 * 86400),)
    )
    h.record([cleared], NOW + 600)
    assert h.early_reset(a.key, "weekly", NOW + 600) == (NOW + 600, NOW + 4 * 86400, 86.0)
    # A window that comes back without a reset time writes no sample; the same drop is not noted twice.
    again = replace(a, observed_at=NOW + 1200, windows=(replace(weekly, used=0.0, resets_at=None),))
    h.record([again], NOW + 1200)
    assert h.early_reset(a.key, "weekly", NOW + 1200)[0] == NOW + 600
    # A drop at the scheduled time is an ordinary reset.
    due = replace(
        a, observed_at=NOW + 7 * 86400 + 700, windows=(replace(weekly, used=1.0, resets_at=NOW + 14 * 86400),)
    )
    h.record([due], NOW + 7 * 86400 + 700)
    assert h.early_reset(a.key, "weekly", NOW + 7 * 86400 + 700)[0] == NOW + 600

    # An account without any 5-hour window (Claude Ultra, verified) cannot black out: it bridges every gap.
    capped = Account(
        "claude",
        "1",
        "A",
        "x",
        active=True,
        status="ok",
        observed_at=NOW,
        windows=(
            Window("fiveHour", "5 hour", 90.0, NOW + 3600),
            Window("sevenDay", "Weekly", 40.0, NOW + 86400),
        ),
    )
    uncapped = Account(
        "claude",
        "2",
        "B",
        "y",
        status="ok",
        observed_at=NOW,
        windows=(Window("sevenDay", "Weekly", 30.0, NOW + 86400),),
    )
    bo = blackout(ProviderState("claude", "Claude Code", [capped, uncapped]), 20.0, NOW)
    assert isinstance(bo, Blackout) and bo.uncapped == ("2",) and bo.gap_s == 0
    assert blackout(ProviderState("claude", "Claude Code", [capped]), 20.0, NOW).gap_s > 0


def test_adapter_preserves_unknown_and_zero_benefits():
    a = parse_account(
        "claude",
        {
            "number": 1,
            "usageStatus": "ok",
            "usageAgeSeconds": 0,
            "usage": {
                "fiveHour": {"pct": None},
                "resetCredits": {"available": 0},
                "spend": {"used": 0, "limit": 20, "currency": "USD"},
            },
        },
        NOW,
    )
    assert a.windows[0].used is None
    assert a.observed_at == NOW
    assert a.benefits[0].value == "0 available"
    assert "0 / 20 USD" == a.benefits[1].value


def test_aswap_failure_keeps_old_bars_but_is_not_eligible():
    a = parse_account(
        "agy",
        {
            "number": 1,
            "usageStatus": "token_expired",
            "usageAgeSeconds": 10,
            "usage": {"gemini-5h": {"usedPct": 5, "resetsAt": NOW + 1000}},
        },
        NOW,
    )
    assert a.windows[0].used == 5
    assert not a.fresh(NOW)


class FakeProvider:
    id = "claude"
    title = "Claude"

    def __init__(self):
        now = time.time()
        self.accounts = [
            replace(account(active=True), observed_at=now),
            replace(account("2", 20), observed_at=now),
        ]
        self.calls = []
        self.reads = 0
        self.change_identity = False

    def collect(self):
        self.reads += 1
        if self.change_identity and self.reads > 1:
            self.accounts[1] = replace(self.accounts[1], identity="replaced")
        return state(*self.accounts)

    def switch(self, slot):
        self.calls.append(slot)
        return SwitchResult(True, "switched")


def test_service_dry_run_apply_and_persistent_cooldown(tmp_path):
    provider = FakeProvider()
    monitor = Monitor({"claude": provider}, tmp_path)
    assert not monitor.rotate("claude", Policy()).switched
    assert provider.calls == []
    assert monitor.rotate("claude", Policy(), apply=True).switched
    assert provider.calls == ["2"]
    another = Monitor({"claude": provider}, tmp_path)
    assert not another.rotate("claude", Policy(), apply=True).switched
    assert provider.calls == ["2"]


def test_slot_replacement_refused(tmp_path):
    provider = FakeProvider()
    provider.change_identity = True
    monitor = Monitor({"claude": provider}, tmp_path)
    assert not monitor.rotate("claude", Policy(), apply=True).switched
    assert provider.calls == []


def test_exception_does_not_leak_secret(tmp_path):
    provider = FakeProvider()

    def fail():
        raise RuntimeError("secret-token-must-not-leak")

    provider.collect = fail
    monitor = Monitor({"claude": provider}, tmp_path)
    assert "secret-token" not in monitor.refresh()[0].error


def test_installed_ccswap_snapshot_contract():
    from claude_swap.models import AccountSnapshot, AccountsSnapshot
    from claude_swap.usage_store import UsageEntry

    entry = UsageEntry(
        last_good={"weekly": {"pct": 42, "resets_at": "2027-01-22T00:00:00Z"}, "credits": {"balance": 12}},
        fetched_at=NOW,
    )
    snap = AccountsSnapshot(
        "1", (AccountSnapshot("1", "test@example.com", "Pro", "org", True, "oauth", True, entry),), NOW
    )

    class Backend:
        def accounts_snapshot(self):
            return snap

    provider = CCSwapProvider("codex")
    provider._backend = Backend()
    a = provider.collect().accounts[0]
    assert a.windows[0].used == 42
    assert a.benefits[0].value == "12"
    assert a.status == "ok"
    assert a.observed_at == NOW


def test_gemini_pools_group_models_sharing_a_quota():
    from auth_monitor.providers import gemini_pools

    reset = "2026-10-17T18:18:43Z"
    models = {
        "gemini-3.5-flash-low": {
            "displayName": "Gemini 3.5 Flash (Low)",
            "modelProvider": "MODEL_PROVIDER_GOOGLE",
            "quotaInfo": {"remainingFraction": 0.75, "resetTime": reset},
        },
        "gemini-3-flash": {
            "displayName": "Gemini 3 Flash",
            "modelProvider": "MODEL_PROVIDER_GOOGLE",
            "quotaInfo": {"remainingFraction": 0.75, "resetTime": reset},
        },
        "tab_x": {"modelProvider": "MODEL_PROVIDER_GOOGLE", "quotaInfo": {"remainingFraction": 1}},
        "claude-opus": {
            "displayName": "Claude Opus 5.5 (High)",
            "modelProvider": "MODEL_PROVIDER_ANTHROPIC",
            "quotaInfo": {"remainingFraction": 1, "resetTime": reset},
        },
    }
    pools = gemini_pools(models, NOW)
    assert len(pools) == 1
    w = pools[0]
    assert (w.key, w.label, w.pool) == ("gemini-models", "Gemini · 5 hour", "gemini")
    assert w.used == 25 and w.resets_at is not None


def test_agy_rotation_accepts_model_pool_window():
    windows = (
        Window("gemini-models", "Gemini", 95, NOW + 10000, "gemini"),
        Window("3p-5h", "C", 20, NOW + 10000, "3p"),
        Window("3p-weekly", "C", 10, NOW + 10000, "3p"),
    )
    a = replace(account(active=True), provider="agy", windows=windows)
    b = replace(
        account(), provider="agy", slot="2", identity="b", windows=tuple(replace(w, used=5) for w in windows)
    )
    s = ProviderState("agy", "AGY", [a, b])
    assert decide(s, Policy(pool="gemini"), NOW).target == "2"
    assert decide(s, Policy(pool="all"), NOW).target == "2"
    only_3p = replace(a, windows=windows[1:])
    assert decide(ProviderState("agy", "AGY", [only_3p, b]), Policy(pool="gemini"), NOW).target is None


def test_plan_labels():
    from auth_monitor.providers import claude_plan, codex_plan

    creds = '{"claudeAiOauth": {"accessToken": "x", "subscriptionType": "max", "rateLimitTier": "default_claude_max_20x"}}'
    assert claude_plan(creds) == "Ultra"  # renamed 2026-10-30; the credential keeps the old tier id
    assert claude_plan(creds.replace("max_20x", "max_5x")) == "Max"
    assert claude_plan('{"claudeAiOauth": {"subscriptionType": "max"}}') == "Max"
    assert claude_plan('{"claudeAiOauth": {"subscriptionType": "pro"}}') == "Pro"
    assert claude_plan("not json") == ""
    assert codex_plan("pro") == "Pro" and codex_plan("") == ""


def test_switch_refusal_message_is_surfaced(tmp_path):
    from claude_swap.exceptions import SwitchError

    from auth_monitor.service import Monitor

    class Refusing:
        id, title = "claude", "Claude Code"

        def collect(self):
            return ProviderState(
                "claude", "Claude Code", [account(active=True), replace(account(), slot="2", identity="b")]
            )

        def switch(self, slot):
            raise SwitchError(
                "Account-2 has a live session-mode Claude instance (PID 7); exit the session first"
            )

    monitor = Monitor({"claude": Refusing()}, tmp_path, ledger=False)
    target = monitor.refresh()[0].accounts[1]
    result = monitor.manual_switch("claude", "2", target.key)
    assert not result.switched
    assert "SwitchError: Account-2 has a live session-mode Claude instance" in result.message
    assert "PID 7" in result.message


def test_pulse_aggregates_burn_and_plan_value(tmp_path):
    from auth_monitor import pulse
    from auth_monitor.history import History

    h = History(tmp_path)
    a = replace(account(active=True), plan="Max 20x")
    t0 = NOW - 3600
    h.bulk(
        [
            (a.key, "fiveHour", t0, 10.0, NOW + 5000),
            (a.key, "fiveHour", t0 + 900, 25.0, NOW + 5000),  # +15 points
            (a.key, "fiveHour", t0 + 1800, 5.0, NOW + 9000),  # reset: ignored
            (a.key, "fiveHour", t0 + 2700, 20.0, NOW + 9000),  # +15 points
            (a.key, "sevenDay", t0, 40.0, NOW + 90000),
            (a.key, "sevenDay", t0 + 900, 70.0, NOW + 90000),  # weekly deltas are not burn events
        ]
    )
    a = replace(
        a,
        windows=(Window("fiveHour", "5 hour", 20, NOW + 9000), Window("sevenDay", "Weekly", 50, NOW + 90000)),
    )
    result = pulse.compute([ProviderState("claude", "Claude Code", [a])], h, NOW)
    assert round(result.total_points) == 30
    assert result.peak_hour is not None and len(result.daily) == 7
    row = result.values[0]
    assert row.plan == "Max 20x" and row.plan_value == 200
    assert row.spent == 100 and result.plan_total == 200
    assert 0 < result.month_elapsed <= 1 and result.month_label
    assert [label for _, label in result.resets] == ["Claude Code #1 5 hour", "Claude Code #1 Weekly"]


def test_ledger_tails_transcripts_incrementally(tmp_path):
    import json

    from auth_monitor.history import History
    from auth_monitor.ledger import Ledger, cost_usd

    claude_dir = tmp_path / "claude" / "proj"
    codex_dir = tmp_path / "codex" / "2026" / "10" / "18"
    claude_dir.mkdir(parents=True)
    codex_dir.mkdir(parents=True)
    stamp = "2026-10-18T05:00:00.000Z"
    usage = {
        "input_tokens": 1000,
        "cache_creation_input_tokens": 500,
        "cache_read_input_tokens": 10000,
        "output_tokens": 2000,
        "cache_creation": {"ephemeral_1h_input_tokens": 500},
    }
    entry = {
        "type": "assistant",
        "timestamp": stamp,
        "requestId": "req_1",
        "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": usage},
    }
    transcript = claude_dir / "s.jsonl"
    transcript.write_text(json.dumps(entry) + "\n" + json.dumps(entry) + "\n")  # streamed duplicate
    rollout = codex_dir / "rollout.jsonl"
    rollout.write_text(
        json.dumps({"timestamp": stamp, "type": "turn_context", "payload": {"model": "gpt-6-astra"}})
        + "\n"
        + json.dumps(
            {
                "timestamp": stamp,
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 5000,
                            "cached_input_tokens": 4000,
                            "output_tokens": 100,
                        }
                    },
                },
            }
        )
        + "\n"
    )
    ledger = Ledger(
        History(tmp_path / "state"), roots={"claude": tmp_path / "claude", "codex": tmp_path / "codex"}
    )
    now = 1792738800.0  # 2026-10-22, inside the 8-day window of the stamp
    assert ledger.scan(now) == 2
    summary = ledger.summary(now)
    claude_cost = cost_usd("claude-opus-5-5", 1000, 2000, 10000, 0, 500)
    codex_cost = cost_usd("gpt-6-astra", 1000, 100, 4000)
    assert round(summary.cost["claude"], 6) == round(claude_cost, 6)  # the duplicate line was ignored
    assert round(summary.cost["codex"], 6) == round(codex_cost, 6)
    assert ledger.scan(now) == 0  # nothing new
    with transcript.open("a") as fh:
        fh.write(
            json.dumps({**entry, "requestId": "req_2", "message": {**entry["message"], "id": "msg_2"}}) + "\n"
        )
    assert ledger.scan(now) == 1
    assert round(ledger.summary(now).cost["claude"], 6) == round(2 * claude_cost, 6)
    assert round(cost_usd("claude-opus-5-5", 1_000_000, 0), 2) == 4.0


def test_snapshot_round_trip(tmp_path):
    from dataclasses import asdict

    from auth_monitor.history import History

    h = History(tmp_path)
    a = replace(account(active=True), plan="Max 20x", benefits=(Benefit("Credits", "12"),))
    states = [
        ProviderState("claude", "Claude Code", [a]),
        ProviderState("agy", "Antigravity", [], error="down"),
    ]
    h.save_snapshot(states, NOW)
    saved_at, loaded = h.load_snapshot()
    assert saved_at == NOW
    assert [asdict(s) for s in loaded] == [asdict(s) for s in states]
    assert loaded[0].accounts[0].key == a.key


def test_price_book_layers_and_litellm_conversion(tmp_path):
    import json

    from auth_monitor import prices

    table = {
        "claude-opus-5-5": {
            "input_cost_per_token": 4e-6,
            "output_cost_per_token": 2e-5,
            "cache_read_input_token_cost": 2e-7,
            "cache_creation_input_token_cost": 5e-6,
            "cache_creation_input_token_cost_above_1hr": 8e-6,
        },
        "gemini/gemini-4-argon": {
            "input_cost_per_token": 2e-6,
            "output_cost_per_token": 1e-5,
            "cache_read_input_token_cost": 1e-7,
        },
        "anthropic.claude-opus-5-5": {
            "input_cost_per_token": 9e-6,
            "output_cost_per_token": 9e-5,
        },  # loses to bare id
        "mistral-large": {
            "input_cost_per_token": 1e-6,
            "output_cost_per_token": 1e-6,
        },  # other family: ignored
    }
    converted = prices.from_litellm(table)
    assert converted["claude-opus-5-5"] == (4.0, 20.0, 0.2, 5.0, 8.0)
    assert converted["gemini-4-argon"] == (2.0, 10.0, 0.1, 0.0, 0.0)
    assert "mistral-large" not in converted
    (tmp_path / "prices.json").write_text(
        json.dumps(
            {
                "fetched_at": NOW - 86400,
                "source": "LiteLLM",
                "models": {m: dict(zip(prices.RATE_KEYS, r)) for m, r in converted.items()},
            }
        )
    )
    prices.set_override(tmp_path, "gpt-7-test", [3, 15, 0.3, 0, 0], "claude:Max 20x", 180)
    book = prices.PriceBook.load(tmp_path)
    assert (
        book.rates_for("claude-opus-5-5-20270101") == (4.0, 20.0, 0.2, 5.0, 8.0)
        and book.origin["claude-opus-5-5"] == "snapshot"
    )
    assert (
        book.rates_for("gpt-7-test-mini") == (3.0, 15.0, 0.3, 0.0, 0.0)
        and book.origin["gpt-7-test"] == "local"
    )
    assert book.rates_for("gpt-6-luna")[0] == 0.10  # untouched built-in row still answers
    assert book.plan_price("claude", "Max 20x") == 180 and book.plan_price("codex", "Pro") == 200
    assert round(book.cost("claude-opus-5-5", 1_000_000, 0), 2) == 4.0
    note = book.describe(["claude-opus-5-5", "gpt-7-test"], NOW)
    assert "LiteLLM 1d ago" in note and "local overrides" in note


def test_ledger_requests_and_cost_split(tmp_path):
    import json

    from auth_monitor.history import History
    from auth_monitor.ledger import Ledger
    from auth_monitor.pulse import break_even

    now = 1792738800.0
    claude_dir = tmp_path / "claude" / "p"
    claude_dir.mkdir(parents=True)
    stamp = "2026-10-22T19:00:00.000Z"  # within the 48h window of `now`
    usage = {"input_tokens": 1000, "cache_read_input_tokens": 1_000_000, "output_tokens": 1000}
    (claude_dir / "s.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": stamp,
                "requestId": "r1",
                "message": {"id": "m1", "model": "claude-opus-5-5", "usage": usage},
            }
        )
        + "\n"
    )
    ledger = Ledger(History(tmp_path / "state"), roots={"claude": tmp_path / "claude"})
    ledger.scan(now)
    s = ledger.summary(now, 7)
    assert round(s.cache["claude"], 3) == 0.2  # 1M cache reads at $0.20/M
    assert round(s.generation["claude"], 3) == round((1000 * 4 + 1000 * 20) / 1e6, 3)
    assert len(s.daily_split) == 7 and round(sum(g + c for _, g, c in s.daily_split), 3) == round(s.total, 3)
    rows = ledger.requests_since(now - 3600 * 48)
    assert len(rows) == 1 and rows[0][1] == "claude-opus-5-5" and rows[0][4] == 1_000_000
    assert ledger.requests_since(now) == []
    series = [(100, 50.0), (101, 50.0), (102, 50.0)]
    assert break_even(series, 75.0) == 101 * 3600 + 0.5 * 3600
    assert break_even(series, 1000.0) is None and break_even(series, 0) is None


def test_trend_is_smoothed_against_bursts():
    from auth_monitor.ui import trend

    now = 10_000.0
    steady = [(now - 3600 + i * 300, 10 + i * 0.5) for i in range(13)]  # 6 %/h for an hour
    assert round(trend(steady, now)) == 6
    burst = steady[:-1] + [(now, steady[-2][1] + 5)]  # +5 points in the last 5 minutes = 60 %/h instantaneous
    smoothed = trend(burst, now)
    assert 6 < smoothed < 30  # the burst moves the arrow, but nowhere near the instantaneous 60 %/h


def test_insights_rules():
    from auth_monitor import insights

    five = Window("fiveHour", "5 hour", 20, NOW + 10000)
    week = Window("sevenDay", "Weekly", 90, NOW + 2 * 86400)
    a = replace(account(active=True), windows=(five, week))
    growth_map = {
        (a.key, "fiveHour"): 300.0,
        (a.key, "sevenDay"): 60.0,
    }  # 3 full 5h bursts cost 60 weekly pts
    b = insights.binding(a, growth_map, NOW)
    assert b is not None and round(b.weekly_per_burst) == 20 and round(b.bursts_left, 2) == 0.5
    assert b.binding == "weekly" and round(b.per_day, 2) == 0.25
    assert insights.binding(a, {}, NOW) is None  # no history → no claim

    standby = replace(
        account(), slot="2", identity="b", windows=(Window("fiveHour", "5 hour", 0, None), week)
    )
    state = ProviderState("claude", "Claude Code", [a, standby])
    bo = insights.blackout(state, 40.0, NOW)  # 40 %/h: 80 pts + 100 pts of headroom = 4.5 h chain
    assert bo is not None and round(bo.runway_s / 3600, 2) == 4.5
    assert bo.first_reset_s == 10000 and bo.gap_s == 0  # first reset arrives before the chain ends
    slow = insights.blackout(state, 100.0, NOW)  # 1.8 h chain vs reset in 2.78 h → ~1 h blackout
    assert round(slow.gap_s) == 10000 - round(1.8 * 3600)

    pw = insights.prewarm(state, 40.0, NOW)
    assert pw is not None and pw.slot == "2" and round(pw.active_exhaust_s / 3600, 1) == 2.0
    assert insights.prewarm(state, 5.0, NOW) is None  # 16 h of headroom: nothing to pre-warm yet

    fo = insights.failover({"claude": 24.0, "codex": -38.0, "agy": -51.0}, {"claude": 18.0})
    assert fo is not None and (fo.hot, fo.cool) == ("claude", "agy") and round(fo.minutes) == 80
    assert insights.failover({"claude": 5.0, "codex": -3.0}, {}) is None

    weights = [0.0] * 168
    for hour in range(9, 18):  # work only 09–18 every day
        for day in range(7):
            weights[day * 24 + hour] = 1.0
    from datetime import datetime

    start = datetime.fromtimestamp(NOW).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    noon = start + 12 * 3600
    linear = (noon - start) / 86400
    mine = insights.rhythm_pace(weights, start, start + 86400, noon)
    assert round(linear, 2) == 0.5 and round(mine, 2) == round(3 / 9, 2)  # 3 of 9 working hours done by noon

    reqs = [("claude", "claude-opus-5-5", NOW - 60 * i, 1000, 200_000, 0, 50) for i in range(20)]
    stop = insights.stop_work(reqs, [state], 100.0, NOW)
    hot_state = ProviderState("claude", "Claude Code", [replace(a, windows=(replace(five, used=90), week))])
    stop_hot = insights.stop_work(reqs, [hot_state], 100.0, NOW)
    assert stop_hot is not None and stop_hot.ratio > 150 and stop_hot.requests_30m == 20
    assert stop is None or stop.reason == "late-night loop"  # depends on the local hour of NOW


def test_pulse_carries_insights_from_history_and_ledger(tmp_path):
    from auth_monitor import pulse
    from auth_monitor.history import History
    from auth_monitor.ledger import Ledger
    from auth_monitor.prices import PriceBook

    h = History(tmp_path)
    five = Window("fiveHour", "5 hour", 80, NOW + 7200)
    week = Window("sevenDay", "Weekly", 60, NOW + 3 * 86400)
    a = replace(account(active=True), plan="Max 20x", windows=(five, week))
    rows = []
    for i in range(0, 7 * 24):  # a week of samples: 5h climbs 12 pt/h and resets, weekly climbs 0.5 pt/h
        at = NOW - 7 * 86400 + i * 3600
        rows.append((a.key, "fiveHour", at, 10 + 12 * (i % 5), NOW + 7200))
        rows.append((a.key, "sevenDay", at, 0.5 * i, NOW + 3 * 86400))
    h.bulk(rows)
    ledger = Ledger(h, roots={}, prices=PriceBook.load(None))
    ledger.seed_requests(
        [("claude", "claude-opus-5-5", NOW - 60 * i, 1_000, 150_000, 0, 800) for i in range(1, 30)]
    )
    state = ProviderState("claude", "Claude Code", [a])
    result = pulse.compute([state], h, NOW, ledger=ledger)
    ins = result.insights
    assert ins is not None
    b = ins.bindings[a.key]  # 1608 5h-points vs 83.5 weekly points observed → one full burst ≈ 5.2 weekly pt
    assert b.binding == "5h" and 5.0 < b.weekly_per_burst < 5.5 and 7 < b.bursts_left < 8
    assert "claude" in ins.blackouts and ins.blackouts["claude"].rate > 0
    assert ins.sessions["claude"].context_tokens == 151_000 and ins.sessions["claude"].ttl_left_s > 0
    assert ins.leverages["claude"].hit_30m is not None and ins.leverages["claude"].hit_30m > 0.9


def test_growth_tolerates_reset_stamp_jitter():
    from auth_monitor import insights, pulse

    base = NOW - 3600
    rows = [  # CCSwap's resets_at drifts by a second between polls; the window is still the same window
        ("k", "fiveHour", base, 10.0, NOW + 5000.3),
        ("k", "fiveHour", base + 300, 14.0, NOW + 4999.6),
        ("k", "fiveHour", base + 600, 20.0, NOW + 5000.9),
        ("k", "fiveHour", base + 900, 2.0, NOW + 23000.0),  # a real reset: new stamp, hours apart
        ("k", "fiveHour", base + 1200, 5.0, NOW + 23000.4),
    ]
    assert insights.growth(rows, base) == {("k", "fiveHour"): 13.0}
    assert [round(d) for _, d in pulse.burn_events(rows, NOW)] == [4, 6, 3]


def test_codex_requests_carry_their_login_and_misbilling_is_detected(tmp_path):
    import json

    from auth_monitor import insights
    from auth_monitor.history import History
    from auth_monitor.ledger import Ledger
    from auth_monitor.prices import PriceBook

    now = time.time()  # the scanner skips files older than 35 days, so this test runs on the real clock
    root = tmp_path / "codex"
    root.mkdir()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - 120)) + ".000Z"
    lines = [
        {
            "timestamp": stamp,
            "type": "session_meta",
            "payload": {"creator_account_id": "acct-old", "id": "s1"},
        },
        {"timestamp": stamp, "type": "turn_context", "payload": {"model": "gpt-6-astra"}},
        {
            "timestamp": stamp,
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {
                        "input_tokens": 1000,
                        "cached_input_tokens": 800,
                        "output_tokens": 50,
                    }
                },
            },
        },
    ]
    path = root / "rollout.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    h = History(tmp_path)
    ledger = Ledger(h, roots={"codex": root}, prices=PriceBook.load(None))
    ledger.scan(now)
    path.write_text(path.read_text() + json.dumps(lines[2]) + "\n")  # a later turn: scanned from the offset
    ledger.scan(now)
    assert ledger.requests_by_account("codex", now - 3600) == [
        ("acct-old", 2, pytest.approx(now - 120, abs=1))
    ]

    old = replace(account(), slot="1", identity="old", account_id="acct-old", provider="codex")
    new = replace(account(active=True), slot="2", identity="new", account_id="acct-new", provider="codex")
    state = ProviderState("codex", "OpenAI Codex", [old, new])
    mb = insights.misbilled(state, ledger.requests_by_account("codex", now - 3600), now - 3600, False)
    assert mb is not None and mb.active_slot == "2" and mb.billed[0][:2] == ("#1 test", 2)
    assert (
        insights.misbilled(
            ProviderState("codex", "x", [replace(old, active=True)]), [("acct-old", 2, NOW)], NOW, False
        )
        is None
    )
    assert insights.misbilled(state, [(None, 5, NOW)], NOW, False) is None  # Claude rows have no login id


def test_summary_windows_follow_agy_usage_groups():
    from auth_monitor.providers import summary_windows

    groups = [
        {
            "displayName": "Gemini Models",
            "buckets": [
                {
                    "bucketId": "gemini-weekly",
                    "window": "weekly",
                    "resetTime": "2026-10-22T12:42:56Z",
                    "remainingFraction": 0.704,
                },
                {
                    "bucketId": "gemini-5h",
                    "window": "5h",
                    "resetTime": "2026-10-19T07:35:34Z",
                    "remainingFraction": 0.775,
                },
            ],
        },
        {
            "displayName": "Claude and GPT models",
            "buckets": [
                {
                    "bucketId": "3p-weekly",
                    "window": "weekly",
                    "resetTime": "2026-10-26T02:35:34Z",
                    "remainingFraction": 1,
                },
                {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1},
            ],
        },
        {
            "displayName": "Imagen",
            "buckets": [{"bucketId": "imagen-daily", "window": "daily", "remainingFraction": 0.5}],
        },
        "garbage",
    ]
    windows = summary_windows(groups, NOW)
    assert [(w.key, w.pool) for w in windows] == [
        ("gemini-weekly", "gemini"),
        ("gemini-5h", "gemini"),
        ("3p-weekly", "3p"),
        ("3p-5h", "3p"),
        ("imagen-daily", "imagen"),
    ]
    assert windows[0].used == pytest.approx(29.6) and windows[0].label == "Gemini · Weekly"
    assert windows[1].used == pytest.approx(22.5) and windows[1].resets_at is not None
    assert windows[3].resets_at is None and windows[3].used == 0
    assert windows[4].label == "Imagen · daily"  # an unknown bucket keeps its group name and window


def test_process_scanner_classifies_and_finds_stale_codex():
    from auth_monitor import procs

    boot = 1_792_135_129.0
    stat = "11211 (codex app-server) S 1 11211 11211 0 -1 4194560 100 0 0 0 5 3 0 0 20 0 9 0 42593 1 2 3 4"
    assert procs.parse_start(stat, boot, ticks=100) == pytest.approx(boot + 425.93)
    assert procs.parse_ppid(stat) == 1
    assert (
        procs.classify(["/x/app-server-daemon/releases/0.163.0/bin/codex", "app-server"])
        == "app-server daemon"
    )
    assert procs.classify(["node", "/home/u/.nvm/node/bin/codex", "app-server"]) == "app-server daemon"
    # `codex app-server daemon …` manages the daemon; the pid-update-loop is the updater Codex leaves running.
    updater = ["/x/app-server-daemon/releases/0.163.0/bin/codex", "app-server", "daemon", "pid-update-loop"]
    assert procs.classify(updater) is None
    assert procs.classify(["codex", "app-server", "daemon", "restart"]) is None
    assert (
        procs.classify(["node", "/home/u/.nvm/.../@openai/codex/bin/codex.js", "resume", "--last"])
        == "client"
    )
    assert procs.classify(["/bin/bash", "-c", "codex resume"]) is None  # the wrapper shell, not Codex
    assert procs.classify(["npm", "exec", "@playwright/mcp@latest"]) is None

    # wrapper → binary → code-mode-host is one session; a second session and the daemon stay separate
    tree = {100: 1, 101: 100, 102: 101, 200: 50, 201: 200, 300: 1, 50: 1}
    found = {
        pid: procs.Proc(pid, NOW - pid, "client" if pid != 300 else "app-server daemon", "codex", tree[pid])
        for pid in (100, 101, 102, 200, 201, 300)
    }
    assert sorted(p.pid for p in procs.session_roots(found, tree.get)) == [100, 200, 300]

    switched = NOW - 600
    old_daemon = procs.Proc(11211, NOW - 2 * 86400, "app-server daemon", "codex app-server")
    old_client = procs.Proc(451405, NOW - 86400, "client", "codex resume --last")
    fresh = procs.Proc(270114, NOW - 60, "client", "codex")
    st = procs.stale("codex", switched, [old_daemon, old_client, fresh], now=NOW)
    assert st is not None and st.daemon == old_daemon and st.clients == 1
    assert procs.stale("codex", switched, [fresh], now=NOW) is None
    claude_old = procs.Proc(7, NOW - 86400, "client", "claude")
    # Claude Code re-reads its credentials file per request, so its sessions are never "stale".
    assert procs.stale("claude", switched, [claude_old], now=NOW) is None
    agy_old = procs.Proc(8, NOW - 86400, "client", "agy")
    assert procs.stale("agy", switched, [agy_old], now=NOW).clients == 1  # reported, never restarted
    assert (
        procs.stale("codex", NOW - 8 * 86400, [old_daemon], now=NOW) is None
    )  # a week-old switch is history
    assert procs.stale("codex", 0, [old_daemon], now=NOW) is None  # never switched from this board


def test_aftercare_restarts_the_codex_daemon_and_counts_leftovers():
    import subprocess

    from auth_monitor import aftercare, procs

    switched = NOW
    daemon = procs.Proc(11211, NOW - 86400, "app-server daemon", "codex app-server")
    client = procs.Proc(1, NOW - 3600, "client", "codex resume")
    calls = []

    def fake_runner(argv, timeout=40.0):
        calls.append(argv[1:])
        return subprocess.CompletedProcess(argv, 0, "", "")

    managed = lambda: 11211  # noqa: E731  — what daemon.pid registers
    report = aftercare.run(
        "codex", switched, runner=fake_runner, processes=[daemon, client], registered_daemon=managed
    )
    assert calls == [["app-server", "daemon", "restart"]]
    assert report.actions == ["Codex app-server daemon restarted (was pid 11211)"] and report.leftovers == 1
    assert "1 Codex process started before the switch still holds" in report.message

    failing = lambda argv, timeout=40.0: subprocess.CompletedProcess(argv, 1, "", "boom")  # noqa: E731
    report = aftercare.run("codex", switched, runner=failing, processes=[daemon], registered_daemon=managed)
    assert report.error == "boom" and not report.actions and "cleanup failed · boom" in report.message

    # No managed daemon (daemon_auto_start off): `restart` would start one, so nothing runs and every
    # pre-switch process is only counted, an unregistered app-server included.
    report = aftercare.run(
        "codex", switched, runner=fake_runner, processes=[daemon, client], registered_daemon=lambda: None
    )
    assert len(calls) == 1 and not report.actions and report.leftovers == 2 and not report.error
    # The registered daemon came up after the switch: it already has the new login.
    report = aftercare.run(
        "codex", switched, runner=fake_runner, processes=[daemon, client], registered_daemon=lambda: 999
    )
    assert len(calls) == 1 and not report.actions and report.leftovers == 2

    # Claude Code follows the switch by itself: nothing to restart, nothing to report.
    report = aftercare.run("claude", switched, runner=fake_runner, processes=[client])
    assert len(calls) == 1 and report.leftovers == 0 and not report.actions and report.message == ""
    agy = procs.Proc(9, NOW - 3600, "client", "agy")
    report = aftercare.run("agy", switched, runner=fake_runner, processes=[agy])  # counted only
    assert len(calls) == 1 and report.leftovers == 1 and "1 Antigravity process" in report.message
    assert aftercare.run("codex", switched, runner=fake_runner, processes=[]).message == ""
