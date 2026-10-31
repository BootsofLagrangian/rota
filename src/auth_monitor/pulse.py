"""Pulse: the small "what did I actually use" statistics shown beside the board on wide terminals.

Everything here is derived from the local 7-day sample history and the plan badge. The dollar figures are
*plan value* (what share of a subscription week has been consumed), never API cost.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from . import insights as insight_rules
from .models import Account, ProviderState

# USD per month (fallback when no PriceBook is supplied; the book's `plans` table is the editable source).
PRICES = {
    ("claude", "Pro"): 20.0,
    ("claude", "Max"): 100.0,
    ("claude", "Ultra"): 200.0,
    ("claude", "Max 5x"): 100.0,  # pre-rename badge names
    ("claude", "Max 20x"): 200.0,
    ("codex", "Plus"): 20.0,
    ("codex", "Pro"): 200.0,
    ("codex", "Team"): 30.0,
    ("agy", "Pro"): 19.99,
    ("agy", "Ultra"): 249.99,
}
WEEKS_PER_MONTH = 4.345
SHORT_WINDOWS = {"fiveHour", "gemini-5h", "3p-5h", "gemini-models"}


@dataclass(frozen=True)
class ValueRow:
    provider: str
    slot: str
    label: str
    plan: str
    used: float | None  # weekly-ish usage %
    plan_value: float | None  # USD per month for this account's subscription
    spent: float | None  # USD of that month's plan value consumed, by the weekly window's usage %


@dataclass
class Pulse:
    hourly: list[float] = field(
        default_factory=lambda: [0.0] * 24
    )  # quota points burned per local hour, 7 days
    daily: list[tuple[str, float]] = field(default_factory=list)  # (weekday, points) oldest → newest, 7 days
    values: list[ValueRow] = field(default_factory=list)
    resets: list[tuple[float, str]] = field(default_factory=list)  # (resets_at, "Claude #3 5 hour")
    samples: int = 0
    api_cost: dict[str, float] = field(default_factory=dict)  # provider → USD at API rates, month to date
    gen_cost: dict[str, float] = field(
        default_factory=dict
    )  # of which generation (input/output/cache writes)
    cache_cost: dict[str, float] = field(default_factory=dict)  # of which cache reads
    daily_split: list[tuple[str, float, float]] = field(
        default_factory=list
    )  # last 7 days (label, gen, cache)
    break_even: float | None = None  # epoch when month-to-date API-equivalent passed the subscriptions' price
    today_cost: float = 0.0
    month_label: str = ""  # e.g. "Oct 1–18"
    month_elapsed: float = 1.0  # fraction of the calendar month that has passed
    daily_cost: list[tuple[str, float]] = field(default_factory=list)
    hourly_cost: list[float] = field(default_factory=lambda: [0.0] * 24)
    by_model: dict[str, float] = field(default_factory=dict)
    price_note: str = ""  # where the rates came from and how fresh they are
    insights: "insight_rules.Insights | None" = None

    @property
    def api_total(self) -> float:
        return sum(self.api_cost.values())

    def paid(self, provider: str) -> float:
        return sum(v.plan_value for v in self.values if v.provider == provider and v.plan_value is not None)

    @property
    def projected(self) -> float:
        """Month-end API-equivalent at the current pace."""
        return self.api_total / self.month_elapsed if self.month_elapsed > 0 else self.api_total

    @property
    def peak_hour(self) -> int | None:
        return max(range(24), key=lambda h: self.hourly[h]) if any(self.hourly) else None

    @property
    def busiest_day(self) -> tuple[str, float] | None:
        return max(self.daily, key=lambda d: d[1]) if any(v for _, v in self.daily) else None

    @property
    def total_points(self) -> float:
        return sum(self.hourly)

    @property
    def spent(self) -> float:
        return sum(v.spent for v in self.values if v.spent is not None)

    @property
    def plan_total(self) -> float:
        return sum(v.plan_value for v in self.values if v.plan_value is not None)


def burn_events(rows, now: float):
    """Positive usage deltas of short (5h-class) windows: (time, points). Resets and gaps start over."""
    previous = None
    for account, window, observed, used, reset in rows:
        key = window.split(":", 1)[-1]
        if key not in SHORT_WINDOWS and not key.endswith("5h"):
            previous = None
            continue
        if (
            previous
            and previous[:2] == (account, window)
            and insight_rules.same_reset(previous[4], reset)
            and observed > previous[2]
        ):
            delta = used - previous[3]
            if 0 < delta <= 100 and observed - previous[2] <= 3600:
                yield observed, delta
        previous = (account, window, observed, used, reset)


def weekly_window(account: Account):
    for w in account.windows:
        if w.key.split(":", 1)[-1] in {"sevenDay", "weekly", "gemini-weekly", "3p-weekly"}:
            return w
    return None


def plan_total_of(states, prices) -> float:
    total = 0.0
    for state in states:
        for a in state.accounts:
            price = (
                prices.plan_price(a.provider, a.plan)
                if prices is not None
                else PRICES.get((a.provider, a.plan))
            )
            total += price or 0.0
    return total


def break_even(series, plan_total: float) -> float | None:
    """Epoch at which cumulative API-equivalent (hourly buckets) first exceeded the month's subscription price."""
    if plan_total <= 0:
        return None
    cumulative = 0.0
    for hour, usd in series:
        if cumulative + usd >= plan_total:
            fraction = (plan_total - cumulative) / usd if usd else 0.0
            return hour * 3600 + fraction * 3600
        cumulative += usd
    return None


def compute(
    states: list[ProviderState], history, now: float, days: int = 7, ledger=None, prices=None
) -> Pulse:
    pulse = Pulse()
    if prices is None and ledger is not None:
        prices = getattr(ledger, "prices", None)
    local_now = datetime.fromtimestamp(now)
    month_start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (
        month_start.replace(year=month_start.year + 1, month=1)
        if month_start.month == 12
        else month_start.replace(month=month_start.month + 1)
    )
    pulse.month_label = f"{local_now:%b} 1–{local_now.day}"
    month_seconds = next_month.timestamp() - month_start.timestamp()
    pulse.month_elapsed = max(1e-6, min(1.0, (now - month_start.timestamp()) / month_seconds))
    if ledger is not None:
        try:
            ledger.scan(now)
            week = ledger.summary(now, days)
            month = ledger.summary(now, days, since=month_start.timestamp())
            pulse.api_cost = dict(month.cost)
            pulse.gen_cost = dict(month.generation)
            pulse.cache_cost = dict(month.cache)
            pulse.by_model = dict(month.by_model)
            pulse.daily_cost = list(week.daily)
            pulse.daily_split = list(week.daily_split)
            pulse.hourly_cost = list(week.hourly)
            pulse.today_cost = week.daily[-1][1] if week.daily else 0.0
            pulse.break_even = break_even(month.series, plan_total_of(states, prices))
            if prices is not None:
                pulse.price_note = prices.describe(month.by_model, now)
        except Exception:
            pass
    try:
        pulse.insights = insight_rules.compute(states, history, ledger, prices, pulse.today_cost, now)
    except Exception:
        pulse.insights = None
    rows = history.recent(now - days * 86400)
    pulse.samples = len(rows)
    today = datetime.fromtimestamp(now).date()
    daily = {}
    for at, delta in burn_events(rows, now):
        stamp = datetime.fromtimestamp(at)
        pulse.hourly[stamp.hour] += delta
        daily[stamp.date()] = daily.get(stamp.date(), 0.0) + delta
    for offset in range(days - 1, -1, -1):
        day = datetime.fromtimestamp(now - offset * 86400).date()
        label = "Today" if day == today else day.strftime("%a")
        pulse.daily.append((label, daily.get(day, 0.0)))
    for state in states:
        for a in state.accounts:
            price = (
                prices.plan_price(a.provider, a.plan)
                if prices is not None
                else PRICES.get((a.provider, a.plan))
            )
            weekly = weekly_window(a)
            used = (
                weekly.used
                if weekly and weekly.used is not None
                else max((w.used for w in a.windows if w.used is not None), default=None)
            )
            spent = price * used / 100 if price is not None and used is not None else None
            pulse.values.append(ValueRow(a.provider, a.slot, a.label, a.plan, used, price, spent))
            for w in a.windows:
                if w.resets_at and w.resets_at > now:
                    pulse.resets.append((w.resets_at, f"{state.title} #{a.slot} {w.label}"))
    pulse.resets.sort()
    return pulse
