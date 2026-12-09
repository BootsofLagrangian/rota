import time
from dataclasses import replace

import pytest

from rota.domain.forecast import estimate
from rota.domain.models import Account, Benefit, ProviderState, SwitchResult, Window
from rota.domain.rotation import Policy, decide
from rota.engine.monitor import Monitor
from rota.providers.builtin import CodingProvider, parse_account
from rota.records.history import History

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
    assert result.minutes == 100  # (100 - 50) / (2/5 * 1.25)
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
    from rota.domain.insights import Blackout, blackout
    from rota.domain.models import Account, ProviderState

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


def test_internal_coding_snapshot_contract():
    from rota.providers.claude.snapshot import AccountSnapshot, AccountsSnapshot
    from rota.providers.claude.usage.store import UsageEntry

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

    provider = CodingProvider("codex")
    provider._backend = Backend()
    a = provider.collect().accounts[0]
    assert a.windows[0].used == 42
    assert a.benefits[0].value == "12"
    assert a.status == "ok"
    assert a.observed_at == NOW


def test_gemini_pools_group_models_sharing_a_quota():
    from rota.providers.builtin import gemini_pools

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
    from rota.domain.plans import codex_plan
    from rota.providers.builtin import claude_plan

    creds = '{"claudeAiOauth": {"accessToken": "x", "subscriptionType": "max", "rateLimitTier": "default_claude_max_20x"}}'
    assert claude_plan(creds) == "Ultra"  # renamed 2026-10-30; the credential keeps the old tier id
    assert claude_plan(creds.replace("max_20x", "max_5x")) == "Max"
    assert claude_plan('{"claudeAiOauth": {"subscriptionType": "max"}}') == "Max"
    assert claude_plan('{"claudeAiOauth": {"subscriptionType": "pro"}}') == "Pro"
    assert claude_plan("not json") == ""
    assert codex_plan("pro") == "Pro" and codex_plan("") == ""


def test_switch_refusal_message_is_surfaced(tmp_path):
    from rota.engine.monitor import Monitor
    from rota.providers.errors import SwitchError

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
    from rota.domain import pulse
    from rota.records.history import History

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

    from rota.records.history import History
    from rota.records.ledger import Ledger, cost_usd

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

    from rota.records.history import History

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

    from rota.records import prices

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
    assert "API rates from LiteLLM · fetched 1 day ago" in note and "includes custom rates" in note


def test_ledger_requests_and_cost_split(tmp_path):
    import json

    from rota.domain.pulse import break_even
    from rota.records.history import History
    from rota.records.ledger import Ledger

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
    from rota.ui import trend

    now = 10_000.0
    steady = [(now - 3600 + i * 300, 10 + i * 0.5) for i in range(13)]  # 6 %/h for an hour
    assert round(trend(steady, now)) == 6
    burst = steady[:-1] + [(now, steady[-2][1] + 5)]  # +5 points in the last 5 minutes = 60 %/h instantaneous
    smoothed = trend(burst, now)
    assert 6 < smoothed < 30  # the burst moves the arrow, but nowhere near the instantaneous 60 %/h


def test_insights_rules():
    from rota.domain import insights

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
    from rota.domain import pulse
    from rota.records.history import History
    from rota.records.ledger import Ledger
    from rota.records.prices import PriceBook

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
    from rota.domain import insights, pulse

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

    from rota.domain import insights
    from rota.records.history import History
    from rota.records.ledger import Ledger
    from rota.records.prices import PriceBook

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
    from rota.providers.builtin import summary_windows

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
    from rota.system import procs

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

    from rota.engine import aftercare
    from rota.system import procs

    switched = NOW
    daemon = procs.Proc(11211, NOW - 86400, "app-server daemon", "codex app-server")
    client = procs.Proc(1, NOW - 3600, "client", "codex resume")
    calls = []

    def fake_runner(argv, timeout=40.0):
        calls.append(argv[1:])
        return subprocess.CompletedProcess(argv, 0, "", "")

    managed = lambda: 11211  # noqa: E731  — what daemon.pid registers
    import functools

    run = functools.partial(aftercare.run, which=lambda _name: "/usr/bin/codex")  # CI runners have no codex
    report = run("codex", switched, runner=fake_runner, processes=[daemon, client], registered_daemon=managed)
    assert calls == [["app-server", "daemon", "restart"]]
    assert report.actions == ["Codex app-server daemon restarted (was pid 11211)"] and report.leftovers == 1
    assert "1 Codex process started before the switch still holds" in report.message

    failing = lambda argv, timeout=40.0: subprocess.CompletedProcess(argv, 1, "", "boom")  # noqa: E731
    report = run("codex", switched, runner=failing, processes=[daemon], registered_daemon=managed)
    assert report.error == "boom" and not report.actions and "cleanup failed · boom" in report.message

    # No managed daemon (daemon_auto_start off): `restart` would start one, so nothing runs and every
    # pre-switch process is only counted, an unregistered app-server included.
    report = run(
        "codex", switched, runner=fake_runner, processes=[daemon, client], registered_daemon=lambda: None
    )
    assert len(calls) == 1 and not report.actions and report.leftovers == 2 and not report.error
    # The registered daemon came up after the switch: it already has the new login.
    report = run(
        "codex", switched, runner=fake_runner, processes=[daemon, client], registered_daemon=lambda: 999
    )
    assert len(calls) == 1 and not report.actions and report.leftovers == 2

    # Claude Code follows the switch by itself: nothing to restart, nothing to report.
    report = run("claude", switched, runner=fake_runner, processes=[client])
    assert len(calls) == 1 and report.leftovers == 0 and not report.actions and report.message == ""
    agy = procs.Proc(9, NOW - 3600, "client", "agy")
    report = run("agy", switched, runner=fake_runner, processes=[agy])  # counted only
    assert len(calls) == 1 and report.leftovers == 1 and "1 Antigravity process" in report.message
    assert run("codex", switched, runner=fake_runner, processes=[]).message == ""


@pytest.mark.parametrize("reset_minutes", [80, 95])
def test_forecast_distinguishes_reset_first_from_unknown(reset_minutes):
    a = account(used=50)
    result = estimate(a, a.windows[0], samples(a), NOW)
    assert result.minutes == 100
    assert not result.reset_first
    # Crossing 95% before a reset is not a second forecast: only 100% matters here.
    early = replace(a.windows[0], resets_at=NOW + reset_minutes * 60)
    result = estimate(
        replace(a, windows=(early,)), early, [(t, used, early.resets_at) for t, used, _ in samples(a)], NOW
    )
    assert result.minutes is None and result.reset_first
    result = estimate(replace(a, windows=(early,)), early, [], NOW)
    assert result.minutes is None and not result.reset_first


def test_forecast_does_not_claim_reset_is_before_simultaneous_depletion():
    a = account(used=50)
    window = replace(a.windows[0], resets_at=NOW + 100 * 60)
    result = estimate(
        replace(a, windows=(window,)), window, [(t, u, window.resets_at) for t, u, _ in samples(a)], NOW
    )
    assert result.minutes == 100 and not result.reset_first


@pytest.mark.parametrize("resets_at", [None, NOW + 10000])
def test_warning_state_does_not_pretend_a_forecast_is_available(resets_at):
    a = account(used=97)
    a = replace(a, windows=(replace(a.windows[0], resets_at=resets_at),))
    result = estimate(a, a.windows[0], [], NOW)
    assert result.minutes is None
    a = account(used=100)
    a = replace(a, windows=(replace(a.windows[0], resets_at=resets_at),))
    result = estimate(a, a.windows[0], [], NOW)
    assert result.minutes == 0
    stale = replace(a, observed_at=NOW - 400)
    result = estimate(stale, stale.windows[0], [], NOW)
    assert result.minutes is None


def test_forecast_tolerates_resets_at_subsecond_jitter_and_fresh_until():
    a = account(used=50)
    jitter = [0.0, -0.85, 0.62, -1.35, 0.41, -0.92, 1.18, -0.44, 0.0]
    jittered = [(t, used, reset + jitter[idx]) for idx, (t, used, reset) in enumerate(samples(a))]
    result = estimate(a, a.windows[0], jittered, NOW)
    assert result.minutes == 100

    # Scheduled slow-poll inactive accounts stay fresh until next_poll_at + grace, then expire.
    polled_at = NOW - 450
    slow = replace(
        a,
        observed_at=polled_at,
        fresh_until=NOW + 120,
        windows=(Window("fiveHour", "5h", 50, NOW + 10000), Window("sevenDay", "week", 30, NOW + 86400)),
    )
    slow_samples = [(polled_at - i * 300, 50 - i * 2, NOW + 10000 + (i % 2) * 0.9) for i in range(8, -1, -1)]
    assert slow.fresh(NOW)
    assert not slow.fresh(NOW + 200)
    assert estimate(slow, slow.windows[0], slow_samples, NOW).minutes is not None
    assert estimate(slow, slow.windows[0], slow_samples, NOW + 200).minutes is None


def test_coding_provider_sets_fresh_until_from_next_poll_at():
    from rota.providers.claude.snapshot import AccountSnapshot, AccountsSnapshot
    from rota.providers.claude.usage.store import UsageEntry

    entry = UsageEntry(
        last_good={"seven_day": {"pct": 20, "resets_at": "2027-01-22T00:00:00Z"}},
        fetched_at=NOW - 480,
        next_poll_at=NOW + 120,
    )
    broken = UsageEntry(
        last_good={"seven_day": {"pct": 20, "resets_at": "2027-01-22T00:00:00Z"}},
        fetched_at=NOW - 480,
        next_poll_at=NOW + 120,
        last_error="HTTP 500",
    )
    snap = AccountsSnapshot(
        "1",
        (
            AccountSnapshot("1", "a@example.com", "Ultra", "org1", False, "oauth", True, entry),
            AccountSnapshot("2", "b@example.com", "Ultra", "org2", False, "oauth", True, broken),
        ),
        NOW,
    )

    class Backend:
        def accounts_snapshot(self):
            return snap

    provider = CodingProvider("claude")
    provider._backend = Backend()
    collected = provider.collect().accounts
    assert collected[0].fresh(NOW)
    assert not collected[0].fresh(NOW + 250)
    assert not collected[1].fresh(NOW)


def test_claude_ultra_cross_plan_and_agy_gemini_primary_rotation():
    # Claude Ultra active with sevenDay + scoped:Fable (no fiveHour) rotates to Ultra #2 or placeholder #3.
    u1 = Account(
        "claude",
        "1",
        "Ultra 1",
        "u1",
        active=True,
        status="ok",
        observed_at=NOW,
        plan="Ultra",
        windows=(
            Window("sevenDay", "Weekly", 93.0, NOW + 86400),
            Window("scoped:Fable", "Fable", 15.0, NOW + 86400),
        ),
    )
    u2 = Account(
        "claude",
        "2",
        "Ultra 2",
        "u2",
        status="ok",
        observed_at=NOW - 480,
        fresh_until=NOW + 120,
        plan="Ultra",
        windows=(Window("sevenDay", "Weekly", 25.0, NOW + 86400),),
    )
    u3 = Account(
        "claude",
        "3",
        "Ultra 3",
        "u3",
        status="ok",
        observed_at=NOW - 540,
        fresh_until=NOW + 120,
        plan="Ultra",
        windows=(Window("fiveHour", "5 hour", 0.0, None), Window("sevenDay", "Weekly", 8.0, NOW + 86400)),
    )
    assert decide(ProviderState("claude", "Claude Code", [u1, u2, u3]), Policy(), NOW).target == "3"

    # Cross-plan Codex: 5h + weekly active account rotates to weekly-only Pro account.
    edu = Account(
        "codex",
        "3",
        "Edu",
        "c3",
        active=True,
        status="ok",
        observed_at=NOW,
        plan="Edu",
        windows=(
            Window("fiveHour", "5 hour", 94.0, NOW + 3600),
            Window("weekly", "Weekly", 30.0, NOW + 86400),
        ),
    )
    pro = Account(
        "codex",
        "1",
        "Pro",
        "c1",
        status="ok",
        observed_at=NOW,
        plan="Pro",
        windows=(Window("weekly", "Weekly", 12.0, NOW + 86400),),
    )
    assert decide(ProviderState("codex", "OpenAI Codex", [pro, edu]), Policy(), NOW).target == "1"

    # AGY: Gemini is primary under pool='gemini' and pool='all'; idle 3p-5h (0%, None) never blocks rotation.
    agy_active = Account(
        "agy",
        "1",
        "Main",
        "g1",
        active=True,
        status="ok",
        observed_at=NOW,
        windows=(
            Window("gemini-models", "Gemini · 5 hour", 95.0, NOW + 3600, "gemini"),
            Window("3p-5h", "Claude/GPT · 5 hour", 0.0, None, "3p"),
            Window("3p-weekly", "Claude/GPT · Weekly", 0.0, NOW + 86400, "3p"),
        ),
    )
    agy_cand = Account(
        "agy",
        "2",
        "Backup",
        "g2",
        status="ok",
        observed_at=NOW,
        windows=(Window("gemini-models", "Gemini · 5 hour", 10.0, NOW + 3600, "gemini"),),
    )
    agy_state = ProviderState("agy", "Antigravity", [agy_active, agy_cand])
    assert decide(agy_state, Policy(pool="gemini"), NOW).target == "2"
    assert decide(agy_state, Policy(pool="all"), NOW).target == "2"
    assert decide(agy_state, Policy(pool="3p"), NOW).target is None


def test_codex_incremental_scan_preserves_model_and_repairs_gpt_fallback_once(tmp_path):
    import json

    from rota.records.ledger import Ledger, cost_usd
    from rota.records.prices import PriceBook

    now = time.time()
    root = tmp_path / "codex"
    root.mkdir()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - 120)) + ".000Z"
    turn = {"timestamp": stamp, "type": "turn_context", "payload": {"model": "gpt-6-astra"}}
    usage_event = {
        "timestamp": stamp,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {
                    "input_tokens": 10_000,
                    "cached_input_tokens": 2_000,
                    "output_tokens": 1_000,
                }
            },
        },
    }
    rollout = root / "session.jsonl"
    rollout.write_text(json.dumps(turn) + "\n" + json.dumps(usage_event) + "\n")
    state_dir = tmp_path / "state"
    h = History(state_dir)
    book = PriceBook.load(None)
    ledger = Ledger(h, roots={"codex": root}, prices=book)
    ledger.scan(now)
    # Append a second token_count without repeating turn_context; incremental scan must keep gpt-6-astra.
    with rollout.open("a") as fh:
        fh.write(json.dumps(usage_event) + "\n")
    ledger.scan(now)
    summary = ledger.summary(now)
    assert "gpt" not in summary.by_model
    expected = 2 * cost_usd("gpt-6-astra", 8_000, 1_000, 2_000)
    assert summary.by_model["gpt-6-astra"] == pytest.approx(expected)

    # Simulate pre-upgrade DB state where the file had been mis-recorded under fallback model 'gpt'.
    hour = int((now - 120) // 3600)
    with h.connect() as db:
        db.execute("DELETE FROM prefs WHERE key='codex_model_repair_v1'")
        db.execute("DELETE FROM token_usage WHERE source=?", (str(rollout),))
        db.execute(
            "INSERT INTO token_usage VALUES ('codex', 'gpt', ?, ?, 16000, 4000, 0, 0, 2000)",
            (hour, str(rollout)),
        )
    repaired = Ledger(h, roots={"codex": root}, prices=book)
    repaired.scan(now)
    summary2 = repaired.summary(now)
    assert "gpt" not in summary2.by_model
    assert summary2.by_model["gpt-6-astra"] == pytest.approx(expected)
    assert h.get_pref("codex_model_repair_v1") == "1"


def test_manual_switch_noop_does_not_trigger_cooldown_and_prefetched_rotate_skips_collect(tmp_path):
    provider = FakeProvider()
    monitor = Monitor({"claude": provider}, tmp_path, ledger=False, aftercare=False)
    active = provider.accounts[0]
    res = monitor.manual_switch("claude", "1", active.key)
    assert not res.switched and "already active" in res.message
    assert provider.calls == []
    assert monitor.history.last_switch("claude") == 0

    # Clean switched=False return from backend also leaves cooldown untouched.
    provider.switch = lambda slot: SwitchResult(False, "Already active · no switch needed")
    res2 = monitor.manual_switch("claude", "2", provider.accounts[1].key)
    assert not res2.switched
    assert monitor.history.last_switch("claude") == 0

    # Prefetched state below threshold avoids a second provider.collect() call.
    cool = ProviderState(
        "claude", "Claude", [replace(active, windows=(Window("sevenDay", "w", 20, time.time() + 3600),))]
    )
    before_reads = provider.reads
    rot = monitor.rotate("claude", Policy(), apply=True, prefetched=cool)
    assert not rot.switched and provider.reads == before_reads


def test_weekly_only_insights_cache_ttl_and_external_switch_misbilling(tmp_path):
    from rota.domain import insights
    from rota.records.ledger import Ledger
    from rota.records.prices import PriceBook

    h = History(tmp_path)
    u1 = Account(
        "claude",
        "1",
        "Ultra",
        "u1",
        active=True,
        status="ok",
        observed_at=NOW,
        plan="Ultra",
        windows=(
            Window("fiveHour", "5 hour", 0.0, None),
            Window("sevenDay", "Weekly", 75.0, NOW + 3.5 * 86400),
        ),
    )
    c1 = Account(
        "codex",
        "1",
        "Old",
        "c1",
        account_id="acct-old",
        status="ok",
        observed_at=NOW,
        plan="Pro",
        windows=(Window("weekly", "Weekly", 10.0, NOW + 6 * 86400),),
    )
    c2 = Account(
        "codex",
        "2",
        "Active",
        "c2",
        active=True,
        account_id="acct-active",
        status="ok",
        observed_at=NOW,
        plan="Pro",
        windows=(Window("weekly", "Weekly", 12.0, NOW + 6 * 86400),),
    )
    h.bulk([(u1.key, "sevenDay", NOW - 3600 + i * 600, 68.0 + i * 1.0, NOW + 3.5 * 86400) for i in range(7)])
    book = PriceBook.load(None)
    ledger = Ledger(h, roots={}, prices=book)
    # Claude request 7 minutes ago: 5m cache TTL has expired unless 1h cache writes exist.
    ledger.seed_requests(
        [
            ("claude", "claude-opus-5-5", NOW - 420, 2_000, 120_000, 0, 500),
            ("claude", "claude-opus-5-5", NOW - 600, 2_000, 120_000, 0, 500),
            ("claude", "claude-opus-5-5", NOW - 900, 2_000, 120_000, 0, 500),
            # Old Codex login used 2 hours ago before an external switch: must NOT trigger misbilled.
            ("codex", "gpt-6-astra", NOW - 7200, 1_000, 50_000, 0, 200, "acct-old"),
            ("codex", "gpt-6-astra", NOW - 120, 1_000, 50_000, 0, 200, "acct-active"),
        ]
    )
    states = [
        ProviderState("claude", "Claude Code", [u1]),
        ProviderState("codex", "OpenAI Codex", [c1, c2]),
    ]
    ins = insights.compute(states, h, ledger, book, 50.0, NOW)
    assert insights.short_window(u1) is None
    assert "claude" not in ins.prewarms
    assert ins.leverages["claude"].per_point is not None
    assert ins.failover is not None and ins.failover.hot == "claude" and ins.failover.cool == "codex"
    assert ins.sessions["claude"].ttl_left_s == 0.0
    assert "codex" not in ins.misbilled

    # Recording a 1h cache write upgrades Claude session TTL to 1h; a recent wrong-account request flags misbilled.
    ledger.seed([("claude", "claude-opus-5-5", int(NOW // 3600), 1000, 0, 0, 5000, 100)])
    ledger.seed_requests([("codex", "gpt-6-astra", NOW - 300, 1_000, 10_000, 0, 100, "acct-old")])
    ins2 = insights.compute(states, h, ledger, book, 50.0, NOW)
    assert ins2.sessions["claude"].ttl_left_s > 3000
    assert "codex" in ins2.misbilled


def test_cli_accepts_global_flags_after_subcommand_and_persists_pool(tmp_path, capsys):
    import json

    from rota.cli import main

    with pytest.raises(SystemExit) as ver:
        main(["--version"])
    assert ver.value.code == 0
    assert "rota" in capsys.readouterr().out

    code = main(["list", "--demo", "--json", "--data-dir", str(tmp_path)])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["demo"] is True and len(payload["providers"]) == 3

    h = History(tmp_path / "prefs")
    assert h.get_pref("agy_pool", "gemini") == "gemini"
    h.set_pref("agy_pool", "3p")
    assert h.get_pref("agy_pool", "gemini") == "3p"

    # Read-only `list --pool` does not overwrite the saved board preference; `--demo` rejects price writes.
    data_dir = tmp_path / "saved"
    History(data_dir).set_pref("agy_pool", "gemini")
    assert main(["list", "--demo", "--pool", "3p", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    assert History(data_dir).get_pref("agy_pool") == "gemini"
    for bad in (
        ["prices", "set", "--demo", "--data-dir", str(data_dir), "gpt-7-x", "1", "2"],
        ["prices", "plan", "--demo", "--data-dir", str(data_dir), "claude", "Ultra", "180"],
        ["prices", "update", "--demo", "--data-dir", str(data_dir)],
    ):
        with pytest.raises(SystemExit) as err:
            main(bad)
        assert err.value.code != 0
    assert not (data_dir / "prices.local.json").exists()
    assert not (data_dir / "prices.json").exists()


def test_agy_cross_pool_isolation_and_multi_pool_gemini_models_keys(tmp_path):
    from rota.domain import insights, pulse

    h = History(tmp_path)
    agy = Account(
        "agy",
        "1",
        "Main",
        "g1",
        active=True,
        status="ok",
        observed_at=NOW,
        plan="Ultra Lite",
        windows=(
            Window("gemini-models", "Gemini · 5 hour", 85.0, NOW + 7200, "gemini"),
            Window("3p-5h", "Claude/GPT · 5 hour", 0.0, None, "3p"),
            Window("3p-weekly", "Claude/GPT · Weekly", 100.0, NOW + 3 * 86400, "3p"),
        ),
    )
    h.bulk(
        [
            (agy.key, "gemini-models", NOW - 1800, 50.0, NOW + 7200),
            (agy.key, "gemini-models", NOW, 85.0, NOW + 7200),
            (agy.key, "3p-weekly", NOW - 1800, 90.0, NOW + 3 * 86400),
            (agy.key, "3p-weekly", NOW, 100.0, NOW + 3 * 86400),
        ]
    )
    s = ProviderState("agy", "Antigravity", [agy])
    p_gem = pulse.compute([s], h, NOW, pool="gemini")
    assert p_gem.values[0].used == 85.0  # never hijacked by 3p-weekly
    assert p_gem.insights.bindings == {}  # never mixes gemini 5h with 3p weekly
    bo = insights.blackout(s, 15.0, NOW, pool="gemini")
    assert bo is not None and bo.runway_s > 0  # 3p-weekly=100% does not lock out gemini-models
    assert insights.pace(agy, agy.windows[0], NOW) == pytest.approx(1 - 7200 / (5 * 3600))

    # Multi-pool gemini-models:1 is recognized as a 5h short window (not uncapped or weekly).
    multi = replace(
        agy,
        windows=(
            Window("gemini-models:1", "Gemini pool 1 · 5 hour", 40.0, NOW + 3600, "gemini"),
            Window("gemini-models:2", "Gemini pool 2 · 5 hour", 10.0, NOW + 7200, "gemini"),
        ),
    )
    assert insights.short_window(multi, "gemini").key == "gemini-models:1"
    assert insights.pace(multi, multi.windows[0], NOW) == pytest.approx(0.8)
    bo_multi = insights.blackout(ProviderState("agy", "Antigravity", [multi]), 20.0, NOW, pool="gemini")
    assert bo_multi is not None and bo_multi.uncapped == ()


def test_parse_codex_ignores_malformed_or_non_dict_lines():
    import json

    from rota.records.ledger import parse_codex

    state = {"model": "gpt-6-astra", "account": "acct-1"}
    for line in (
        b'["turn_context", "session_meta"]\n',
        b'{"type": "turn_context", "payload": "not-a-dict"}\n',
        b'{"type": "session_meta", "payload": ["creator_account_id"]}\n',
        b'{"type": "other", "note": "turn_context", "payload": {"model": "wrong"}}\n',
    ):
        assert parse_codex(line, state) is None
    assert state == {"model": "gpt-6-astra", "account": "acct-1"}

    # A token_count event whose metadata happens to mention turn_context still parses cleanly.
    tok = {
        "timestamp": "2026-11-14T00:00:00Z",
        "type": "event_msg",
        "note": "turn_context",
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10}
            },
        },
    }
    parsed = parse_codex((json.dumps(tok) + "\n").encode(), state)
    assert parsed is not None and parsed[1] == "gpt-6-astra"


def test_ewma_rate_forecast_and_burn_ignore_reset_drops_and_agy_replica_jitter():
    from rota.domain import insights, pulse
    from rota.providers.agy.manager import _stabilize_reading

    # 1. Off-schedule reset (54% -> 6% over 300s, then 6% -> 10% across 5m polls) never produces -557%/h.
    reset_ts = NOW + 3 * 86400
    claude_series = [(NOW - 6300, 54.0, reset_ts)] + [
        (NOW - (20 - i) * 300, float(6 + i // 5), reset_ts) for i in range(21)
    ]
    rate = insights.ewma_rate(claude_series, NOW)
    assert rate is not None and 1.5 < rate < 4.0

    # Integer-quantized weekly slow burn (~2.4%/h) estimates >=18h to burnout, never ~6h from single-poll +1%.
    week_win = Window("sevenDay", "Weekly", 10.0, reset_ts)
    claude_acct = Account(
        "claude", "1", "Ultra", "id-c1", active=True, status="ok", observed_at=NOW, windows=(week_win,)
    )
    est = estimate(claude_acct, week_win, claude_series, NOW)
    assert est.minutes is not None and est.minutes >= 18 * 60
    assert est.burn_minutes == est.minutes

    # When reset happens earlier than burnout, reset_first=True still preserves burn_minutes and recent-pace text.
    early_ts = NOW + 6 * 3600
    early_reset_win = Window("sevenDay", "Weekly", 10.0, early_ts)
    early_series = [(t, u, early_ts) for t, u, _ in claude_series[1:]]
    early_est = estimate(claude_acct, early_reset_win, early_series, NOW)
    assert early_est.reset_first is True and early_est.minutes is None
    assert early_est.burn_minutes == est.minutes
    assert "to 100% at recent pace" in early_est.reason

    # 2. AGY replica jitter (±0.9 pt every minute) never produces negative trend, phantom burn, or ~? forecast wipeout.
    agy_reset = NOW + 4 * 3600
    agy_series = []
    for i in range(20):
        t = NOW - (19 - i) * 60
        base = 10.0 + i * 0.5
        jitter = -0.8 if i % 4 == 2 else 0.0
        agy_series.append((t, round(base + jitter, 1), agy_reset))
    agy_win = Window("gemini-5h", "Gemini · 5 hour", agy_series[-1][1], agy_reset, "gemini")
    agy_acct = Account(
        "agy", "1", "AGY", "id-a1", active=True, status="ok", observed_at=NOW, windows=(agy_win,)
    )
    agy_rate = insights.ewma_rate(agy_series, NOW)
    assert agy_rate is not None and agy_rate > 20.0
    agy_est = estimate(agy_acct, agy_win, agy_series, NOW)
    assert agy_est.minutes is not None and 60 < agy_est.minutes < 200

    # Oscillating flat series (29.8 <-> 28.9) yields 0 burn rate and does not accumulate phantom burn points.
    bounce_rows = [
        ("agy:1:x", "gemini-5h", NOW - (10 - i) * 60, 29.8 if i % 2 == 0 else 28.9, agy_reset)
        for i in range(11)
    ]
    assert insights.ewma_rate([(r[2], r[3], r[4]) for r in bounce_rows], NOW) == 0.0
    assert sum(d for _, d in pulse.burn_events(bounce_rows, NOW)) == 0.0
    assert insights.growth(bounce_rows, NOW - 3600) == {}

    # 3. AGY _stabilize_reading ignores stale replicas returning an older reset window or <=2% downward lag.
    from datetime import datetime, timezone

    def _iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    new_week_iso = _iso(NOW + 6 * 86400)
    old_week_iso = _iso(NOW - 300)
    five_h_iso = _iso(NOW + 4 * 3600)
    prev = {
        "ts": NOW - 60,
        "groups": [
            {
                "display_name": "Gemini",
                "buckets": [
                    {"bucket_id": "gemini-weekly", "remaining_fraction": 1.0, "reset_time": new_week_iso},
                    {"bucket_id": "gemini-5h", "remaining_fraction": 0.702, "reset_time": five_h_iso},
                ],
            }
        ],
    }
    lagging = {
        "ts": NOW,
        "groups": [
            {
                "display_name": "Gemini",
                "buckets": [
                    {"bucket_id": "gemini-weekly", "remaining_fraction": 0.072, "reset_time": old_week_iso},
                    {"bucket_id": "gemini-5h", "remaining_fraction": 0.711, "reset_time": five_h_iso},
                ],
            }
        ],
    }
    stabilized = _stabilize_reading(prev, lagging)
    buckets = {b["bucket_id"]: b for b in stabilized["groups"][0]["buckets"]}
    assert buckets["gemini-weekly"]["reset_time"] == new_week_iso
    assert buckets["gemini-weekly"]["remaining_fraction"] == 1.0
    assert buckets["gemini-5h"]["remaining_fraction"] == 0.702


def test_force_refresh_bypasses_poll_ttl_while_respecting_backoff():
    from rota.providers.claude.usage.store import _row_eligible

    fresh_row = {
        "fetchedAt": NOW - 10,
        "nextPollAt": NOW + 500,
    }
    assert not _row_eligible(fresh_row, NOW, respect_plans=True)
    assert _row_eligible(fresh_row, NOW, respect_plans=True, force=True)

    backed_off = {
        "fetchedAt": NOW - 10,
        "nextPollAt": NOW + 500,
        "backoffUntil": NOW + 120,
    }
    assert not _row_eligible(backed_off, NOW, respect_plans=True, force=True)


def test_phase2_review_regressions(tmp_path):
    from datetime import datetime, timezone

    from rota.domain import insights, pulse
    from rota.providers.agy.manager import _stabilize_reading
    from rota.providers.builtin import AgyProvider
    from rota.ui import build_card, percent, window_line

    # 1. Dormant (0%, None) or reset-dropped (5%, None) windows never inherit pre-reset 50% -> 95% samples.
    h = History(tmp_path)
    dormant_win = Window("fiveHour", "5 hour", 0.0, None)
    dormant_acct = Account(
        "claude", "1", "Max", "id-d1", active=True, status="ok", observed_at=NOW, windows=(dormant_win,)
    )
    h.bulk(
        [
            (dormant_acct.key, "fiveHour", NOW - 1800, 50.0, NOW - 60),
            (dormant_acct.key, "fiveHour", NOW - 900, 95.0, NOW - 60),
        ]
    )
    card = build_card(dormant_acct, h, NOW)
    assert card.samples == ((),)
    assert "▸" not in window_line(card, 0, 80, "full", NOW).plain
    res = pulse.compute([ProviderState("claude", "Claude Code", [dormant_acct])], h, NOW)
    assert res.insights is not None and "claude" not in res.insights.blackouts

    dropped_win = Window("fiveHour", "5 hour", 5.0, None)
    dropped_acct = replace(dormant_acct, windows=(dropped_win,))
    h.bulk(
        [
            (dropped_acct.key, "fiveHour", NOW - 1200, 60.0, NOW + 3600),
            (dropped_acct.key, "fiveHour", NOW - 600, 92.0, NOW + 3600),
        ]
    )
    assert build_card(dropped_acct, h, NOW).samples == ((),)

    # 2. Trailing elapsed silence decays ewma_rate, and stale accounts suppress ▸ on cards; 99.6% clamps to 99%.
    burst = [(NOW - 4500, 10.0, NOW + 7200), (NOW - 2700, 40.0, NOW + 7200)]
    decayed = insights.ewma_rate(burst, NOW)
    assert decayed is not None and decayed < 15.0  # decayed well below the original 60%/h burst
    stale_acct = Account(
        "claude",
        "2",
        "Stale",
        "id-s2",
        status="ok",
        observed_at=NOW - 1200,
        windows=(Window("fiveHour", "5 hour", 40.0, NOW + 7200),),
    )
    h.bulk(
        [
            (stale_acct.key, "fiveHour", NOW - 1500, 10.0, NOW + 7200),
            (stale_acct.key, "fiveHour", NOW - 1200, 40.0, NOW + 7200),
        ]
    )
    stale_card = build_card(stale_acct, h, NOW)
    assert "▸" not in window_line(stale_card, 0, 80, "full", NOW).plain
    assert percent(99.6).plain == " 99%"
    assert percent(100.0).plain == "100%"

    # 3. _stabilize_reading and AgyProvider._stabilize_model_windows expire after 300s across 60s polls.
    def _iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    r_future = _iso(NOW + 5 * 86400)
    r_earlier = _iso(NOW + 4 * 86400)
    cur = {
        "ts": NOW,
        "groups": [
            {
                "display_name": "Gemini",
                "buckets": [
                    {"bucket_id": "gemini-weekly", "remaining_fraction": 0.8, "reset_time": r_future}
                ],
            }
        ],
    }
    for step in range(1, 7):  # 6 polls * 60s = 360s (> 300s cap)
        incoming = {
            "ts": NOW + step * 60,
            "groups": [
                {
                    "display_name": "Gemini",
                    "buckets": [
                        {"bucket_id": "gemini-weekly", "remaining_fraction": 0.5, "reset_time": r_earlier}
                    ],
                }
            ],
        }
        cur = _stabilize_reading(cur, incoming)
        if step <= 5:
            assert cur["groups"][0]["buckets"][0]["reset_time"] == r_future
        else:
            assert cur["groups"][0]["buckets"][0]["reset_time"] == r_earlier
            assert "_stabilized_since" not in cur["groups"][0]["buckets"][0]

    agy_prov = AgyProvider()
    w_prev = [Window("gemini-models", "Gemini · 5 hour", 29.8, NOW + 7200, "gemini")]
    w_lag = [Window("gemini-models", "Gemini · 5 hour", 28.9, NOW + 7200, "gemini")]
    clamped = agy_prov._stabilize_model_windows("1", NOW, w_prev, w_lag, NOW + 60)
    assert clamped[0].used == 29.8
    expired = agy_prov._stabilize_model_windows("1", NOW + 300, clamped, w_lag, NOW + 360)
    assert expired[0].used == 28.9

    # 4. Weekly 1.5%/h integer ticks (every 40m) keep burnout ETA at minute 35; <30s manual refresh steps count.
    w_reset = NOW + 4 * 86400
    w_win = Window("sevenDay", "Weekly", 12.0, w_reset)
    w_acct = Account(
        "claude", "1", "Ultra", "id-w1", active=True, status="ok", observed_at=NOW, windows=(w_win,)
    )
    # Ticks at t = -115m (10%), -75m (11%), -35m (12%), then flat 12% through t = 0 (35m since last tick)
    tick_series = [
        (NOW - (23 - i) * 300, 10.0 if (23 - i) * 5 > 75 else 11.0 if (23 - i) * 5 > 35 else 12.0, w_reset)
        for i in range(24)
    ]
    w_est = estimate(w_acct, w_win, tick_series, NOW)
    assert w_est.minutes is not None and w_est.minutes > 24 * 60

    short_reset = NOW + 4 * 3600
    short_win = Window("fiveHour", "5 hour", 15.0, short_reset)
    short_acct = Account(
        "claude", "1", "Pro", "id-s1", active=True, status="ok", observed_at=NOW, windows=(short_win,)
    )
    manual_step_series = [
        (NOW - 1200, 10.0, short_reset),
        (NOW - 600, 12.0, short_reset),
        (NOW - 585, 15.0, short_reset),  # manual refresh 15s after poll caught +3%
        (NOW - 300, 15.0, short_reset),
        (NOW, 15.0, short_reset),
    ]
    assert estimate(short_acct, short_win, manual_step_series, NOW).minutes is not None


def test_ultra_zero_five_hour_with_countdown_or_expired_epoch_is_ignored(tmp_path):
    from rota.domain import insights, pulse
    from rota.domain.models import empty_ultra_window

    h = History(tmp_path)
    active_hot = Account(
        "claude",
        "1",
        "Ultra 1",
        "u1",
        active=True,
        status="ok",
        observed_at=NOW,
        plan="Ultra",
        windows=(
            Window("fiveHour", "5 hour", 0.0, NOW + 3600),
            Window("sevenDay", "Weekly", 94.0, NOW + 86400),
            Window("scoped:Fable", "Fable", 12.0, NOW + 86400),
        ),
    )
    cand_ticking = Account(
        "claude",
        "2",
        "Ultra 2",
        "u2",
        status="ok",
        observed_at=NOW,
        plan="Ultra",
        windows=(
            Window("fiveHour", "5 hour", 0.0, NOW + 3600),
            Window("sevenDay", "Weekly", 25.0, NOW + 86400),
            Window("scoped:Fable", "Fable", 5.0, NOW + 86400),
        ),
    )
    cand_expired = Account(
        "claude",
        "3",
        "Ultra 3",
        "u3",
        status="ok",
        observed_at=NOW,
        plan="Ultra",
        windows=(
            Window("fiveHour", "5 hour", 0.0, NOW - 60),
            Window("sevenDay", "Weekly", 10.0, NOW + 86400),
            Window("scoped:Fable", "Fable", 3.0, NOW + 86400),
        ),
    )

    assert empty_ultra_window(active_hot, active_hot.windows[0])
    assert empty_ultra_window(cand_ticking, cand_ticking.windows[0])
    assert empty_ultra_window(cand_expired, cand_expired.windows[0])

    # Guard rails: used > 0, used is None, or sole fiveHour window stay False.
    nonzero = replace(
        cand_ticking, windows=(Window("fiveHour", "5 hour", 0.5, NOW + 3600), *cand_ticking.windows[1:])
    )
    unknown = replace(
        cand_ticking, windows=(Window("fiveHour", "5 hour", None, NOW + 3600), *cand_ticking.windows[1:])
    )
    sole = replace(cand_ticking, windows=(Window("fiveHour", "5 hour", 0.0, NOW + 3600),))
    assert not empty_ultra_window(nonzero, nonzero.windows[0])
    assert not empty_ultra_window(unknown, unknown.windows[0])
    assert not empty_ultra_window(sole, sole.windows[0])

    # Rotation: expired 0% fiveHour placeholder does not disqualify #3, and unknown/sole still fail closed.
    s = ProviderState("claude", "Claude Code", [active_hot, cand_ticking, cand_expired])
    assert decide(s, Policy(), NOW).target == "3"
    assert decide(ProviderState("claude", "Claude Code", [active_hot, unknown]), Policy(), NOW).target is None
    assert decide(ProviderState("claude", "Claude Code", [active_hot, sole]), Policy(), NOW).target is None

    # Insights: short_window skips 0% Ultra placeholders; blackout marks them uncapped; prewarm ignores them.
    for acct in (active_hot, cand_ticking, cand_expired):
        assert insights.short_window(acct) is None
    capped_pro = Account(
        "claude",
        "4",
        "Pro",
        "p4",
        active=True,
        status="ok",
        observed_at=NOW,
        plan="Pro",
        windows=(
            Window("fiveHour", "5 hour", 90.0, NOW + 3600),
            Window("sevenDay", "Weekly", 40.0, NOW + 86400),
        ),
    )
    mixed = ProviderState("claude", "Claude Code", [capped_pro, cand_ticking, cand_expired])
    bo = insights.blackout(mixed, 30.0, NOW)
    assert bo is not None and bo.uncapped == ("2", "3") and bo.gap_s == 0.0
    assert insights.prewarm(mixed, 30.0, NOW) is None

    # Pulse: 0% Ultra fiveHour countdowns are excluded from resets while real windows remain.
    res = pulse.compute([s], h, NOW)
    reset_labels = [label for _, label in res.resets]
    assert all("5 hour" not in label for label in reset_labels)
    assert "Claude Code #2 Weekly" in reset_labels and "Claude Code #3 Fable" in reset_labels


def test_history_samples_map_batches_in_one_query(tmp_path):
    h = History(tmp_path)
    a1 = account("1", 40)
    a2 = account("2", 60)
    h.bulk(
        [
            (a1.key, "fiveHour", NOW - 9000, 5.0, NOW + 3600),  # outside default 7200s window
            (a1.key, "fiveHour", NOW - 600, 20.0, NOW + 3600),
            (a1.key, "fiveHour", NOW - 300, 40.0, NOW + 3600),
            (a2.key, "sevenDay", NOW - 1200, 55.0, NOW + 86400),
            (a2.key, "sevenDay", NOW - 100, 60.0, NOW + 86400),
        ]
    )
    queries: list[str] = []
    h._db.set_trace_callback(queries.append)
    try:
        batched = h.samples_map(NOW)
    finally:
        h._db.set_trace_callback(None)

    select_queries = [q for q in queries if q.lstrip().upper().startswith("SELECT")]
    assert len(select_queries) == 1
    assert batched[(a1.key, "fiveHour")] == h.samples(a1.key, "fiveHour", NOW)
    assert batched[(a2.key, "sevenDay")] == h.samples(a2.key, "sevenDay", NOW)
    assert len(h.samples_map(NOW, window_s=10_000)[(a1.key, "fiveHour")]) == 3


def test_ledger_preloaded_scan_sql_aggregation_and_pulse_tokens(tmp_path):
    import json
    from datetime import datetime, timezone

    from rota.domain import pulse
    from rota.records.ledger import Ledger, Totals

    now = time.time()
    stamp = datetime.fromtimestamp(now - 300, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    claude_dir = tmp_path / "claude" / "proj"
    claude_dir.mkdir(parents=True)
    for idx in range(3):
        entry = {
            "type": "assistant",
            "timestamp": stamp,
            "requestId": f"r_{idx}",
            "message": {
                "id": f"m_{idx}",
                "model": "claude-opus-5-5",
                "usage": {
                    "input_tokens": 1_000,
                    "cache_read_input_tokens": 5_000,
                    "cache_creation_input_tokens": 200,
                    "output_tokens": 300,
                },
            },
        }
        (claude_dir / f"s{idx}.jsonl").write_text(json.dumps(entry) + "\n")

    h = History(tmp_path / "state")
    ledger = Ledger(h, roots={"claude": tmp_path / "claude"})
    assert ledger.scan(now) == 3

    # Second scan over unchanged files must perform zero per-file ledger_files SELECT queries.
    queries: list[str] = []
    h._db.set_trace_callback(queries.append)
    try:
        assert ledger.scan(now) == 0
    finally:
        h._db.set_trace_callback(None)
    per_file_selects = [q for q in queries if "ledger_files" in q and "WHERE" in q.upper()]
    assert per_file_selects == []

    # Direct _scan_file without preloaded row still works cleanly.
    p0 = claude_dir / "s0.jsonl"
    assert ledger._scan_file("claude", p0, p0.stat().st_size, now) == 0

    # SQLite GROUP BY sums 3 source files in the same hour and preserves events count == 3.
    summary = ledger.summary(now, 7)
    assert summary.events == 3
    tok = summary.tokens["claude"]
    assert tok == Totals(
        input=3_000.0, cache_read=15_000.0, cache_write_5m=600.0, cache_write_1h=0.0, output=900.0
    )
    weights = ledger.rhythm_weights(now, 30)
    assert sum(weights) == pytest.approx(summary.cost["claude"])

    # Pulse exposes month-to-date provider token Totals and defaults to {}.
    assert pulse.Pulse().tokens == {}
    p = pulse.compute([ProviderState("claude", "Claude Code", [account(active=True)])], h, now, ledger=ledger)
    assert p.tokens["claude"] == tok


def test_procs_stale_all_scans_proc_once_and_cli_version_defers_heavy_imports(monkeypatch):
    import subprocess
    import sys

    from rota.system import procs

    assert hasattr(procs._boot_time, "cache_info")
    assert hasattr(procs._ticks, "cache_info")

    scan_calls = 0

    class FakeEntry:
        def __init__(self, name: str):
            self.name = name

    class FakeScanDir:
        def __init__(self, entries):
            self._entries = entries

        def __iter__(self):
            return iter(self._entries)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_scandir(path):
        nonlocal scan_calls
        assert path == "/proc"
        scan_calls += 1
        return FakeScanDir([FakeEntry("101"), FakeEntry("202"), FakeEntry("self")])

    monkeypatch.setattr(procs, "_boot_time", lambda: 1_000.0)
    monkeypatch.setattr(procs.os, "scandir", fake_scandir)
    monkeypatch.setattr(
        procs,
        "_cmdline",
        lambda pid: ["codex", "resume"] if pid == 101 else ["agy", "chat"] if pid == 202 else [],
    )
    stat_map = {
        101: "101 (codex) S 1 101 101 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 10000 1 2",
        202: "202 (agy) S 1 202 202 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 20000 1 2",
    }

    orig_read_text = procs.Path.read_text

    def fake_read_text(self, *a, **kw):
        for pid, text in stat_map.items():
            if str(self) == f"/proc/{pid}/stat":
                return text
        return orig_read_text(self, *a, **kw)

    monkeypatch.setattr(procs.Path, "read_text", fake_read_text)
    monkeypatch.setattr(procs, "daemon_pid", lambda: None)

    # Claude-only or expired switches do not touch /proc at all.
    assert procs.stale_all({"claude": 1_500.0, "codex": 0.0}, now=2_000.0) == {}
    assert scan_calls == 0

    # Eligible codex + agy switches share a single os.scandir("/proc") pass.
    found = procs.stale_all({"codex": 1_500.0, "agy": 1_500.0, "claude": 1_500.0}, now=2_000.0)
    assert scan_calls == 1
    assert set(found) == {"codex", "agy"}
    assert found["codex"].procs[0].pid == 101 and found["agy"].procs[0].pid == 202

    # `rota --version` exits before importing rich or provider backends.
    probe = (
        "import sys; from rota.cli import main\n"
        "try:\n"
        "    main(['--version'])\n"
        "except SystemExit:\n"
        "    pass\n"
        "assert 'rich' not in sys.modules, list(sys.modules)\n"
        "assert 'rota.providers' not in sys.modules, list(sys.modules)\n"
        "assert 'rota.engine' not in sys.modules, list(sys.modules)\n"
    )
    proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_codex_edu_plan_benefits_and_credit_stats(tmp_path):
    import json
    import os

    from rota.domain import pulse
    from rota.domain.plans import codex_plan
    from rota.providers.builtin import benefits_from_usage
    from rota.providers.codex.switcher import codex_org_label
    from rota.records.history import History
    from rota.records.ledger import Ledger

    assert codex_plan("edu") == "Edu"
    assert codex_plan("education") == "Edu"
    assert codex_plan("promax") == "Pro $500"
    assert codex_plan("prolite") == "Pro $100"
    assert codex_plan("pro_500") == "Pro $500"
    assert codex_org_label("education") == "Codex Edu"
    assert codex_org_label("promax") == "Codex Pro+"

    bens = benefits_from_usage(
        {
            "credits": {
                "hasCredits": True,
                "approxLocalMessages": 140,
                "approxCloudMessages": 35,
            },
            "creditAllowance": {
                "used": 120,
                "limit": 500,
                "remaining": 380,
                "resetsAt": "2027-02-01T00:00:00Z",
            },
        }
    )
    by_label = {b.label: b.value for b in bens}
    assert "≈ 140 local msgs, ≈ 35 cloud msgs" in by_label["Credits"]
    assert by_label["Included credits"].startswith("120 / 500 (380 left) · resets ")

    # `creditAllowance.limitReached` surfaces Credit status even without `credits.limitReached`,
    # and `remaining` is derived when omitted.
    bens_cap = benefits_from_usage({"creditAllowance": {"used": 500, "limit": 500, "limitReached": True}})
    by_cap = {b.label: b.value for b in bens_cap}
    assert by_cap["Included credits"] == "500 / 500 (0 left)"
    assert by_cap["Credit status"] == "limit reached"

    # Seed realistic Codex session rollouts across two accounts and verify median session sizing.
    codex_root = tmp_path / "codex_sessions"
    codex_root.mkdir()

    def write_rollout(name: str, account_id: str, model: str, ts: str, inp: int, cached: int, out: int):
        p = codex_root / f"{name}.jsonl"
        lines = [
            json.dumps({"type": "session_meta", "payload": {"creator_account_id": account_id}}),
            json.dumps({"type": "turn_context", "payload": {"model": model}}),
            json.dumps(
                {
                    "timestamp": ts,
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {
                                "input_tokens": inp + cached,
                                "cached_input_tokens": cached,
                                "output_tokens": out,
                            }
                        },
                    },
                }
            ),
        ]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.utime(p, (NOW, NOW))

    # NOW is 2027-01-15 UTC; seed 3 current-month sol sessions (2 normal + 1 huge outlier) on acct-1
    write_rollout("s1", "acct-pro-1", "gpt-6.1-sol", "2027-01-12T10:00:00Z", 200_000, 2_000_000, 40_000)
    write_rollout("s2", "acct-pro-1", "gpt-6.1-sol", "2027-01-13T10:00:00Z", 200_000, 2_000_000, 40_000)
    write_rollout(
        "s3_outlier", "acct-pro-1", "gpt-6.1-sol", "2027-01-14T10:00:00Z", 5_000_000, 10_000_000, 500_000
    )
    # Seed 1 previous-month astra session within 30d on acct-edu-3 (0 sessions in Jan)
    write_rollout(
        "s4_prev_mo", "acct-edu-3", "gpt-6-astra", "2026-12-28T10:00:00Z", 300_000, 2_000_000, 60_000
    )

    history = History(tmp_path / "h.sqlite3")
    ledger = Ledger(history, roots={"codex": codex_root})
    p_data = pulse.compute([], history, NOW, ledger=ledger)
    stats = p_data.codex_credits
    assert stats is not None
    # acct-pro-1 has 3 distinct rollout sessions in Jan; acct-edu-3 has 0 in Jan
    assert stats.account_mtd["acct-pro-1"][0] == 3
    assert stats.account_mtd["acct-pro-1"][1] > 10.0
    assert "acct-edu-3" not in stats.account_mtd
    # Median of (1.2, 1.2, 17.0) USD for gpt-6.1-sol is 1.2 USD (~30 cr), unaffected by the 17 USD outlier!
    medians = {m: (usd, n) for m, usd, n in stats.model_medians}
    assert medians["gpt-6.1-sol"][1] == 3
    assert abs(medians["gpt-6.1-sol"][0] - 1.2) < 0.05
    assert medians["gpt-6-astra"][1] == 1

    # Simulate an upgraded DB where completed non-'gpt' files have offset == size and last_account IS NULL:
    # `ledger.scan(NOW)` backfills `ledger_files.last_account` from `session_meta`.
    with history.connect() as db:
        db.execute("UPDATE ledger_files SET last_account = NULL")
    ledger.scan(NOW)
    rebuilt = ledger.codex_credit_stats(NOW, NOW - 14 * 86400)
    assert rebuilt.account_mtd["acct-pro-1"][0] == 3


def test_codex_credit_cap_cycle_inference_and_overage_tracking(tmp_path):
    import json
    import os
    from datetime import datetime, timezone

    from rota.domain import credits as codex_credits
    from rota.domain.models import Account, Benefit, ProviderState, Window
    from rota.records import credits as credit_prefs
    from rota.records.history import History
    from rota.records.ledger import Ledger

    # 2027-02-16 12:00 UTC (tests February short-month clamping too)
    now = datetime(2027, 2, 16, 12, 0, tzinfo=timezone.utc).timestamp()

    uni_edu = Account(
        provider="codex",
        slot="3",
        label="student1@uni.ac.kr",
        identity="student1@uni.ac.kr|org-uni|False",
        status="ok",
        observed_at=now,
        plan="Edu",
        account_id="acct-uni-3",
        windows=(
            Window("fiveHour", "5 hour", 20.0, now + 3600),
            Window("weekly", "Weekly", 10.0, now + 86400),
        ),
        benefits=(
            Benefit("Credits", "available · balance not disclosed"),
            Benefit("Subscription start", "2026-06-01T00:00:00+00:00", "meta"),
        ),
    )
    # 1) Contract starts on day 1 -> matches OpenAI's 1st-of-month 00:00 UTC default
    cyc1 = codex_credits.infer_credit_cycle(uni_edu, now)
    assert cyc1.reset_day == 1
    assert "matches contract" in cyc1.source
    assert cyc1.cycle_start == datetime(2027, 2, 1, 0, 0, tzinfo=timezone.utc).timestamp()
    assert cyc1.resets_at == datetime(2027, 3, 1, 0, 0, tzinfo=timezone.utc).timestamp()

    # 2) Contract on day 15 surfaces billing_day=15 while keeping 1st UTC default unless observed/overridden
    corp_acct = Account(
        provider="codex",
        slot="2",
        label="dev@corp.example",
        identity="dev@corp.example|org-corp|False",
        status="ok",
        observed_at=now,
        plan="Enterprise",
        account_id="acct-corp-2",
        benefits=(Benefit("Subscription start", "2026-05-15T00:00:00+00:00", "meta"),),
    )
    cyc_corp = codex_credits.infer_credit_cycle(corp_acct, now)
    assert cyc_corp.reset_day == 1 and cyc_corp.billing_day == 15
    assert "contract day 15" in cyc_corp.source

    # 3) Short-month clamping: reset_day=31 in Feb 2027 clamps to 2027-02-28 00:00 UTC
    cyc_31 = codex_credits.infer_credit_cycle(
        uni_edu, now, cap=codex_credits.CreditCapConfig(limit=7000.0, reset_day=31)
    )
    assert cyc_31.resets_at == datetime(2027, 2, 28, 0, 0, tzinfo=timezone.utc).timestamp()

    # 4) Observed `limit reached -> clear` transition learns reset_day=16 UTC automatically
    history = History(tmp_path / "state")
    reached_acct = Account(
        provider="codex",
        slot="2",
        label="dev@corp.example",
        identity="dev@corp.example|org-corp|False",
        status="ok",
        observed_at=now - 3600,
        benefits=(Benefit("Credit status", "limit reached"),),
    )
    credit_prefs.observe_codex_reset_state(history, [reached_acct], now - 3600)
    credit_prefs.observe_codex_reset_state(history, [corp_acct], now)
    _caps, obs = credit_prefs.load_codex_credit_prefs(history)
    assert obs[codex_credits.identity_digest(corp_acct.identity)] == 16

    # 5) Exact overage credit tracking + /status duplicate dedup + Fast 2x multiplier
    codex_root = tmp_path / "codex_sessions"
    codex_root.mkdir()
    rollout = codex_root / "uni_feb.jsonl"
    # gpt-6.1-sol: $2/M in, $0.2/M cache_read, $10/M out -> 200k in + 2M cached + 40k out = $0.4 + $0.4 + $0.4 = $1.20 = 30 cr
    lines = [
        json.dumps({"type": "session_meta", "payload": {"creator_account_id": "acct-uni-3"}}),
        json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-sol", "service_tier": None}}),
        # Turn 1: primary 45% (< 100%) -> 0 credits billed!
        json.dumps(
            {
                "timestamp": "2027-02-10T10:00:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"total_tokens": 1000},
                        "last_token_usage": {
                            "input_tokens": 2_200_000,
                            "cached_input_tokens": 2_000_000,
                            "output_tokens": 40_000,
                        },
                    },
                    "rate_limits": {"primary": {"used_percent": 45.0}, "secondary": {"used_percent": 12.0}},
                },
            }
        ),
        # Turn 2: primary 100% -> 30 credits ($1.20) billed!
        json.dumps(
            {
                "timestamp": "2027-02-10T10:05:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"total_tokens": 2000},
                        "last_token_usage": {
                            "input_tokens": 2_200_000,
                            "cached_input_tokens": 2_000_000,
                            "output_tokens": 40_000,
                        },
                    },
                    "rate_limits": {"primary": {"used_percent": 100.0}, "secondary": {"used_percent": 15.0}},
                },
            }
        ),
        # Duplicate /status snapshot with identical total_tokens=2000 -> must be ignored!
        json.dumps(
            {
                "timestamp": "2027-02-10T10:05:10Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"total_tokens": 2000},
                        "last_token_usage": {
                            "input_tokens": 2_200_000,
                            "cached_input_tokens": 2_000_000,
                            "output_tokens": 40_000,
                        },
                    },
                    "rate_limits": {"primary": {"used_percent": 100.0}, "secondary": {"used_percent": 15.0}},
                },
            }
        ),
        # Turn 3: Fast mode (`service_tier="fast"`) at 100% -> 2x multiplier = 60 credits ($2.40)!
        json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-sol", "service_tier": "fast"}}),
        json.dumps(
            {
                "timestamp": "2027-02-10T10:10:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"total_tokens": 3000},
                        "last_token_usage": {
                            "input_tokens": 2_200_000,
                            "cached_input_tokens": 2_000_000,
                            "output_tokens": 40_000,
                        },
                    },
                    "rate_limits": {"primary": {"used_percent": 100.0}, "secondary": {"used_percent": 18.0}},
                },
            }
        ),
    ]
    rollout.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(rollout, (now, now))

    ledger = Ledger(history, roots={"codex": codex_root})
    ledger.scan(now)
    # Overage USD = $1.20 (Turn 2) + $2.40 (Turn 3 Fast 2x) = $3.60 -> 90 credits! Turn 1 ($1.20) is 0 cr!
    ov_usd = ledger.codex_overage_usd("acct-uni-3", cyc1.cycle_start)
    assert abs(ov_usd - 3.60) < 1e-6

    # Save a 7,000 cr cap + 110 cr manual offset for current cycle -> 90 + 110 = 200 / 7000 (6800 left)
    credit_prefs.save_cap(
        history,
        uni_edu,
        codex_credits.CreditCapConfig(
            limit=7000.0, reset_day=None, offset=110.0, offset_cycle=int(cyc1.cycle_start)
        ),
    )
    enriched = credit_prefs.enrich_codex_state(
        ProviderState("codex", "OpenAI Codex", [uni_edu]), history, ledger, now
    )
    bens = {b.label: b.value for b in enriched.accounts[0].benefits}
    assert bens["Included credits"].startswith("200 / 7000 · @ ")

    # Next month (March 2027): manual offset from Feb automatically expires to 0!
    march_now = datetime(2027, 3, 5, 12, 0, tzinfo=timezone.utc).timestamp()
    enriched_mar = credit_prefs.enrich_codex_state(
        ProviderState("codex", "OpenAI Codex", [uni_edu]), history, ledger, march_now
    )
    bens_mar = {b.label: b.value for b in enriched_mar.accounts[0].benefits}
    assert bens_mar["Included credits"].startswith("0 / 7000 · @ ")


def test_codex_overage_backfill_active_fast_rollout_and_embedded_cr(tmp_path):
    """Upgrading an open Fast-mode rollout (`offset < st_size`, `last_tier IS NULL`) must not double-count
    post-`offset` turns, must preserve `2.0x` Fast pricing, tolerate embedded `\\r`, and ignore bad-ts `last_key`."""
    import json
    import os
    from datetime import datetime, timezone

    from rota.records.history import History
    from rota.records.ledger import Ledger

    now = datetime(2027, 2, 16, 12, 0, tzinfo=timezone.utc).timestamp()
    cycle_start = datetime(2027, 2, 1, 0, 0, tzinfo=timezone.utc).timestamp()
    codex_root = tmp_path / "codex_upg"
    codex_root.mkdir()
    rollout = codex_root / "open_fast.jsonl"

    # Each valid overage turn: gpt-6.1-sol base = $1.20; with service_tier="fast" (2.0x) = $2.40.
    usage_block = {
        "input_tokens": 2_200_000,
        "cached_input_tokens": 2_000_000,
        "output_tokens": 40_000,
    }
    prefix_bytes = (
        (
            json.dumps({"type": "session_meta", "payload": {"creator_account_id": "acct-fast-1"}}) + "\n"
        ).encode()
        + b'{"type":"event_msg","payload":{"type":"note","text":"carriage\rreturn"}}\n'
        + (
            json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-sol", "service_tier": "fast"}})
            + "\n"
        ).encode()
        + (
            json.dumps(
                {
                    "timestamp": "2027-02-12T08:00:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"total_tokens": 5000},
                            "last_token_usage": usage_block,
                        },
                        "rate_limits": {
                            "primary": {"used_percent": 100.0},
                            "secondary": {"used_percent": 10.0},
                        },
                    },
                }
            )
            + "\n"
        ).encode()
    )
    suffix_bytes = (
        # Malformed timestamp with total_tokens=9000 must NOT poison `last_key` for the valid event below!
        (
            json.dumps(
                {
                    "timestamp": "not-a-timestamp",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"total_tokens": 9000},
                            "last_token_usage": usage_block,
                        },
                        "rate_limits": {"primary": {"used_percent": 100.0}},
                    },
                }
            )
            + "\n"
        ).encode()
        + (
            json.dumps(
                {
                    "timestamp": "2027-02-12T08:10:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"total_tokens": 9000},
                            "last_token_usage": usage_block,
                        },
                        "rate_limits": {
                            "primary": {"used_percent": 100.0},
                            "secondary": {"used_percent": 12.0},
                        },
                    },
                }
            )
            + "\n"
        ).encode()
    )
    rollout.write_bytes(prefix_bytes + suffix_bytes)
    os.utime(rollout, (now, now))

    # Simulate pre-Phase-5 database state where `prefix_bytes` was already indexed and `last_tier` was absent.
    history = History(tmp_path / "state")
    with history.connect() as db:
        db.executescript(
            """
            CREATE TABLE ledger_files (
                path TEXT PRIMARY KEY, offset INTEGER, size INTEGER,
                last_key TEXT, last_model TEXT, last_account TEXT
            );
            CREATE TABLE token_usage (
                provider TEXT, model TEXT, hour INTEGER, source TEXT DEFAULT '',
                input REAL, cache_read REAL, cache_write_5m REAL, cache_write_1h REAL, output REAL,
                PRIMARY KEY (provider, model, hour, source)
            );
            CREATE TABLE IF NOT EXISTS prefs (key TEXT PRIMARY KEY, value TEXT);
            INSERT OR REPLACE INTO prefs VALUES ('codex_model_repair_v1', '1');
            """
        )
        db.execute(
            "INSERT INTO ledger_files VALUES (?, ?, ?, ?, ?, ?)",
            (
                str(rollout),
                len(prefix_bytes),
                len(prefix_bytes),
                "2027-02-12T08:00:00Z",
                "gpt-6.1-sol",
                "acct-fast-1",
            ),
        )
        db.execute(
            "INSERT INTO token_usage VALUES ('codex', 'gpt-6.1-sol', ?, ?, 200000, 2000000, 0, 0, 40000)",
            (int(datetime(2027, 2, 12, 8, 0, tzinfo=timezone.utc).timestamp() // 3600), str(rollout)),
        )

    ledger = Ledger(history, roots={"codex": codex_root})
    ledger.scan(now)
    # Prefix Fast overage ($2.40) + Suffix Fast overage ($2.40) = $4.80 exact (not $7.20 double-count, not $3.60 1x).
    assert abs(ledger.codex_overage_usd("acct-fast-1", cycle_start) - 4.80) < 1e-6


def test_codex_cycle_rollover_sleep_guard_and_verified_live_auth(tmp_path):
    """Expired `Allow reset` rolls forward into the current month, 34h laptop sleep does not learn a false
    reset day, steady-state polls do zero DB writes, and active Codex slots read verified live `auth.json`."""
    import base64
    import json
    from datetime import datetime, timezone

    from rota.domain import credits as codex_credits
    from rota.domain.models import Account, Benefit
    from rota.providers.codex.switcher import read_verified_codex_auth
    from rota.records import credits as credit_prefs
    from rota.records.history import History

    # 1) Stale `Allow reset` right after Feb 1 rollover rolls forward to Feb 1 -> Mar 1
    now_feb = datetime(2027, 2, 1, 2, 0, tzinfo=timezone.utc).timestamp()
    stale_allow = Account(
        provider="codex",
        slot="1",
        label="stale@corp.example",
        identity="stale@corp.example|org-1|False",
        status="ok",
        observed_at=now_feb - 7200,
        benefits=(Benefit("Allow reset", "2027-02-01T00:00:00Z", "meta"),),
    )
    cyc = codex_credits.infer_credit_cycle(stale_allow, now_feb)
    assert cyc.cycle_start == datetime(2027, 2, 1, 0, 0, tzinfo=timezone.utc).timestamp()
    assert cyc.resets_at == datetime(2027, 3, 1, 0, 0, tzinfo=timezone.utc).timestamp()

    # 2) Laptop sleep across 2 UTC dates (Jan 31 15:00 UTC -> Feb 2 01:00 UTC = 34h) does NOT learn day 2!
    history = History(tmp_path / "state")
    jan31 = datetime(2027, 1, 31, 15, 0, tzinfo=timezone.utc).timestamp()
    feb02 = datetime(2027, 2, 2, 1, 0, tzinfo=timezone.utc).timestamp()
    acct_reached = Account(
        provider="codex",
        slot="3",
        label="student1@uni.ac.kr",
        identity="student1@uni.ac.kr|org-uni|False",
        status="ok",
        observed_at=jan31,
        benefits=(Benefit("Credit status", "limit reached"),),
    )
    acct_awake = Account(
        provider="codex",
        slot="3",
        label="student1@uni.ac.kr",
        identity="student1@uni.ac.kr|org-uni|False",
        status="ok",
        observed_at=feb02,
        benefits=(),
    )
    credit_prefs.observe_codex_reset_state(history, [acct_reached], jan31)
    credit_prefs.observe_codex_reset_state(history, [acct_awake], feb02)
    _caps, obs = credit_prefs.load_codex_credit_prefs(history)
    assert codex_credits.identity_digest(acct_awake.identity) not in obs

    # Steady-state `reached=False` polls perform zero SQLite writes (`PRAGMA data_version` / row unchanged)
    with history.connect() as db:
        before_val = db.execute(
            "SELECT value FROM prefs WHERE key=?", (codex_credits.limit_state_key(acct_awake.identity),)
        ).fetchone()[0]
    acct_later = Account(
        provider="codex",
        slot="3",
        label="student1@uni.ac.kr",
        identity="student1@uni.ac.kr|org-uni|False",
        status="ok",
        observed_at=feb02 + 600,
        benefits=(),
    )
    credit_prefs.observe_codex_reset_state(history, [acct_later], feb02 + 600)
    with history.connect() as db:
        after_val = db.execute(
            "SELECT value FROM prefs WHERE key=?", (codex_credits.limit_state_key(acct_awake.identity),)
        ).fetchone()[0]
    assert before_val == after_val

    # 3) `read_verified_codex_auth` prefers live `auth.json` for active slot & rejects mismatched identity
    def _jwt(payload: dict) -> str:
        b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        return f"e30.{b64}.sig"

    live_doc = {"tokens": {"id_token": _jwt({"email": "active@uni.ac.kr", "marker": "live"})}}
    stale_backup = {"tokens": {"id_token": _jwt({"email": "active@uni.ac.kr", "marker": "backup"})}}
    wrong_backup = {"tokens": {"id_token": _jwt({"email": "other@uni.ac.kr", "marker": "wrong"})}}

    class FakeCodexBackend:
        auth_file = tmp_path / "auth.json"

        def _read_json(self, _path):
            return live_doc

        def _read_account_auth(self, number):
            return stale_backup if number == "3" else wrong_backup

        def _identity_from_auth(self, auth):
            tok = auth["tokens"]["id_token"].split(".")[1]
            data = json.loads(base64.urlsafe_b64decode(tok + "=" * (-len(tok) % 4)))
            return data.get("email", ""), "org-uni"

        def _match_account_number(self, accounts, email, account_id):
            for num, row in accounts.items():
                if row.get("email") == email and row.get("accountId") == account_id:
                    return num
            return None

    fb = FakeCodexBackend()
    meta3 = {"email": "active@uni.ac.kr", "accountId": "org-uni"}
    assert read_verified_codex_auth(fb, "3", meta3, is_active=True) == live_doc
    assert read_verified_codex_auth(fb, "3", meta3, is_active=False) == stale_backup
    assert read_verified_codex_auth(fb, "2", meta3, is_active=False) == {}


def test_every_lazy_import_resolves():
    """Function-level imports only fail when the code path runs; check them all statically."""
    import ast
    import importlib
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "src"
    for path in (root / "rota").rglob("*.py"):
        package = ".".join(path.relative_to(root).parent.parts)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.level:
                base = package.rsplit(".", node.level - 1)[0] if node.level > 1 else package
                name = base + ("." + node.module if node.module else "")
            elif (node.module or "").startswith("rota"):
                name = node.module
            else:
                continue
            module = importlib.import_module(name)
            for alias in node.names:
                assert hasattr(module, alias.name) or importlib.util.find_spec(f"{name}.{alias.name}"), (
                    f"{path}: from {name} import {alias.name}"
                )


def test_explain_keeps_lifecycle_error_text():
    """Lifecycle errors from the moved provider packages still reach the board with their message."""
    from rota.engine.monitor import explain
    from rota.providers.agy.store import StoreError
    from rota.providers.errors import ClaudeSwitchError, ValidationError
    from rota.system.keychain import KeychainError

    assert explain(ClaudeSwitchError("slot  2\nis busy")) == "ClaudeSwitchError: slot 2 is busy"
    assert explain(ValidationError("bad tier")) == "ValidationError: bad tier"
    assert explain(StoreError("unsupported AGY account registry schema")) == (
        "StoreError: unsupported AGY account registry schema"
    )
    assert explain(KeychainError("locked")) == "KeychainError: locked"
    assert explain(ValueError("token=secret")) == "ValueError"


def test_public_plugin_imports_stay_light():
    """docs/providers.md: `rota.providers.Provider` and `rota.models.*` import without loading a backend."""
    import subprocess
    import sys

    probe = (
        "import sys\n"
        "from rota.providers import Provider\n"
        "from rota.domain.contract import Provider as Real\n"
        "assert Provider is Real\n"
        "import rota.domain.models as real_models\n"
        "import rota.models as models\n"
        "assert all(getattr(models, n) is getattr(real_models, n) for n in models.__all__)\n"
        "from rota.models import Account, Benefit, ProviderState, SwitchResult, Window, number, timestamp\n"
        "assert not [m for m in sys.modules if m.startswith(('rota.providers.', 'rota.engine'))], "
        "sorted(m for m in sys.modules if m.startswith('rota'))\n"
    )
    proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
