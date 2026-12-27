"""Explicitly synthetic data. Never reads real accounts or starts upstream CLIs."""

import itertools
import time
from dataclasses import replace

from ..domain.models import Account, Benefit, ProviderState, SwitchResult, Window
from ..domain.running import Node, Running, Tally

PLANS = {"claude": ("Ultra", "Pro", "Ultra"), "codex": ("Pro", "Pro", "Plus"), "agy": ("Ultra", "Pro", "")}


class DemoProvider:
    def __init__(self, provider: str, title: str):
        self.id, self.title = provider, title
        self.active = "1"
        self.started = time.time()
        self.removed: set[str] = set()
        self.extra: list[str] = []  # labels added through the board's enrol flow

    def enroll_login(self, workdir):
        return None  # no interactive step in the demo

    def register_current(self):
        return self.enroll_register(None)

    def enroll_register(self, workdir):
        self.extra.append(f"Added {len(self.extra) + 1}")
        return f"DEMO · {self.title}: simulated account registered"

    def collect(self):
        now = time.time()
        accounts = []
        for i, label in enumerate(("Personal", "Studio", "Research", *self.extra), 1):
            used = [92, 34, 61, 12, 5, 48][(i - 1) % 6]
            if self.id == "agy":
                # Claude/GPT buckets sit idle on most demo accounts: the card hides them until they carry usage.
                windows = tuple(
                    Window(
                        k,
                        label,
                        max(0, used - n * 9) if pool == "gemini" else max(0, used - 60 - n),
                        self.started + seconds,
                        pool,
                    )
                    for n, (k, label, seconds, pool) in enumerate(
                        [
                            ("gemini-5h", "Gemini · 5 hour", 7200, "gemini"),
                            ("gemini-weekly", "Gemini · Weekly", 3 * 86400, "gemini"),
                            ("3p-5h", "Claude/GPT · 5 hour", 10800, "3p"),
                            ("3p-weekly", "Claude/GPT · Weekly", 2 * 86400, "3p"),
                        ]
                    )
                )
                benefits = ()
            else:
                windows = (
                    Window("fiveHour", "5 hour", used, self.started + 7200),
                    Window(
                        "sevenDay" if self.id == "claude" else "weekly",
                        "Weekly",
                        max(0, used - 21),
                        self.started + 3 * 86400,  # 4 of 7 days elapsed: pace tick sits near 57%
                    ),
                )
                if self.id == "claude" and i == 3:
                    windows = windows[1:]  # an Ultra response with no reported 5-hour window
                benefits = (
                    (Benefit("Reset coupons", "2 available · demo"), Benefit("Extra usage", "4.20 / 30 USD"))
                    if self.id == "claude"
                    else (Benefit("Credits", "125.5"),)
                )
            accounts.append(
                Account(
                    self.id,
                    str(i),
                    label,
                    f"demo-{self.id}-{i}",
                    active=str(i) == self.active,
                    status="ok",
                    observed_at=now,
                    windows=windows,
                    benefits=benefits,
                    plan=PLANS[self.id][(i - 1) % 3],
                    account_id=f"demo-codex-acct-{i}" if self.id == "codex" else "",
                )
            )
        if self.id == "codex":
            accounts.append(
                Account(
                    self.id,
                    "4",
                    "API workspace",
                    "demo-api",
                    status="api_key",
                    api_key=True,
                    benefits=(Benefit("Auth", "API key · API balance lookup not supported"),),
                )
            )
        if self.id == "agy":
            accounts[-1] = replace(accounts[-1], status="unavailable", observed_at=now - 1800)
        return ProviderState(self.id, self.title, [a for a in accounts if a.slot not in self.removed])

    def remove(self, slot, expected_key):
        account = next((a for a in self.collect().accounts if a.slot == slot), None)
        if account is None or account.key != expected_key:
            raise ValueError("Account list changed")
        self.removed.add(slot)
        if self.active == slot:
            self.active = ""
        return f"DEMO · removed saved account #{slot}"

    def switch(self, slot):
        changed = self.active != slot
        self.active = slot
        return SwitchResult(changed, "DEMO · simulated account switch complete")


def providers():
    return {
        p: DemoProvider(p, title)
        for p, title in (("claude", "Claude Code"), ("codex", "OpenAI Codex"), ("agy", "Antigravity"))
    }


def _next_call(running, turns=itertools.cycle((0, 0, 1, 3, 0, 2, 4))):
    """The demo's panel after one more call: now one line, now another, sometimes several at once."""
    i = next(turns)
    n = 3 if i == 3 else 1
    calls = tuple((a, b, count + n * (k == i)) for k, (a, b, count) in enumerate(running.calls))
    t, pair = running.tally, calls[i][:2]
    fresh = (*t.fresh, *((f"demo-{t.today + k}", pair) for k in range(n)))
    tally = replace(t, today=t.today + n, recent=t.recent | {pair}, fresh=fresh)
    return replace(running, calls=calls, tally=tally)


def seed_history(monitor):
    """Seven days of synthetic samples: a daily work rhythm for the Pulse charts plus the recent increasing
    run the forecast needs. Bulk-inserted so tests stay fast."""
    now = time.time()
    rows = []
    for provider in monitor.providers.values():
        for a in provider.collect().accounts:
            if not a.fresh(now):
                continue
            for w in a.windows:
                if w.used is None or w.resets_at is None:
                    continue
                short = w.key.endswith("5h") or w.key == "fiveHour"
                for step in range(7 * 24 * 4, 8, -1):  # 15-minute samples for a week, up to 2h ago
                    at = now - step * 900
                    hour = time.localtime(at).tm_hour
                    busy = 3.0 if 9 <= hour < 12 or 14 <= hour < 18 else 1.2 if 20 <= hour < 24 else 0.1
                    busy *= 0.4 if time.localtime(at).tm_wday >= 5 else 1.0
                    if short:
                        cycle = int(at // 18000)  # 5-hour cycles
                        within = (at % 18000) / 900
                        used = min(100.0, within * busy * 1.1 * (1 + (hash((a.slot, cycle)) % 7) / 10))
                        reset = (cycle + 1) * 18000.0
                    else:
                        week_start = at - (at % (7 * 86400))
                        used = min(100.0, ((at - week_start) / 86400) * 11 * busy / 2)
                        reset = week_start + 7 * 86400.0
                    rows.append((a.key, w.key, at, round(used, 1), reset))
                # The last 40 minutes: a steady increase on the live reset so the forecast has its samples.
                for offset in range(2400, 0, -300):
                    rows.append((a.key, w.key, now - offset, max(0.0, w.used - offset / 300), w.resets_at))
                if provider.id == "codex" and a.slot == "2" and not short:
                    # The weekly window was cleared two days ago, three days before it was due.
                    monitor.history.note_reset(a.key, w.key, now - 2 * 86400, now + 86400, 86.0)
    monitor.history.bulk(rows)
    ledger_rows = []
    for hour in range(int((now - 7 * 86400) // 3600), int(now // 3600) + 1):
        local = time.localtime(hour * 3600)
        busy = (
            1.0
            if 9 <= local.tm_hour < 12 or 14 <= local.tm_hour < 18
            else 0.4
            if 20 <= local.tm_hour < 24
            else 0.02
        )
        busy *= 0.4 if local.tm_wday >= 5 else 1.0
        # ~ (input, cache read, cache write 5m, cache write 1h, output) tokens per hour
        ledger_rows.append(
            (
                "claude",
                "claude-opus-5-5",
                hour,
                40_000 * busy,
                2_600_000 * busy,
                0,
                180_000 * busy,
                60_000 * busy,
            )
        )
        ledger_rows.append(("codex", "gpt-6-astra", hour, 30_000 * busy, 900_000 * busy, 0, 0, 25_000 * busy))
        ledger_rows.append(("agy", "gemini-4-argon", hour, 25_000 * busy, 80_000 * busy, 0, 0, 4_000 * busy))
    monitor.ledger.seed(ledger_rows)
    requests = []  # a two-hour Claude session, context growing turn by turn with a warm cache
    for minutes_ago in range(110, 0, -2):
        at = now - minutes_ago * 60
        context = 60_000 + (110 - minutes_ago) * 1_000
        requests.append(("claude", "claude-opus-5-5", at, 1_200, context * 0.93, 2_500, 900))
    for minutes_ago in range(40, 0, -5):  # Codex work after the switch, still on the previous login (#2)
        requests.append(
            ("codex", "gpt-6-astra", now - minutes_ago * 60, 3_000, 120_000, 0, 1_500, "demo-codex-acct-2")
        )
    monitor.ledger.seed_requests(requests)
    subs = Node("claude", "web", True, 1.84, 1, 3, 2.61, (Node("codex", "web", True, 0.72),))
    monitor.demo_running = Running(
        (subs, Node("agy", "notes", True, 0.31, calls=(Node("claude", "notes", True, 0.45),))),
        (("codex", 3), ("agy", 2)),
        (
            ("claude", "codex", 14),
            ("agy", "claude", 6),
            ("agy", "codex", 4),
            ("claude", "agy", 3),
            ("codex", "claude", 2),
        ),
        (("claude", "claude-haiku-5-5", 31), ("claude", "claude-opus-5-6", 12)),
        frozenset({("claude", "codex"), ("agy", "claude")}),
        (("agy", 1, 3), ("claude", 2, 2), ("codex", 1, 4)),
        spent=(("claude", 4.9), ("codex", 0.72), ("agy", 0.31)),
        tally=Tally(
            18, 24, now - 2 * 86400, frozenset({("claude", "codex"), ("agy", "claude"), ("claude", "agy")})
        ),
    )
    monitor.demo_call = _next_call
    monitor.history.mark_switch("codex", now - 50 * 60)
