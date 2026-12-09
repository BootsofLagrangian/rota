"""Decision insights computed from local data only: quota history, request-level token logs and plan prices.

Each function returns None when the data is too thin to say anything; the UI shows only what fired.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime

from .models import (
    Account,
    ProviderState,
    empty_ultra_window,
    is_short_key,
    is_weekly_key,
)


def same_reset(a, b, tolerance: float = 120.0) -> bool:
    """CCSwap derives `resets_at` from a remaining-seconds field, so the stamp jitters by a second or two between
    polls; a window is the same window when its reset moved less than two minutes (both None counts too)."""
    if a is None or b is None:
        return a is b
    return abs(a - b) <= tolerance


def ordered_windows(account: Account, pool: str = "gemini"):
    """Account windows without empty Ultra placeholders, scoped to the active AGY pool so unrelated pools
    (e.g. `gemini-models` 5h and `3p-weekly`) are never mixed."""
    windows = [w for w in account.windows if not empty_ultra_window(account, w)]
    if account.provider != "agy":
        return windows
    if pool in {"gemini", "3p"}:
        return [w for w in windows if w.pool == pool]
    gemini = [w for w in windows if w.pool == "gemini"]
    return gemini if gemini else windows


def short_window(account: Account, pool: str = "gemini"):
    return next((w for w in ordered_windows(account, pool) if is_short_key(w.key)), None)


def weekly_window(account: Account, pool: str = "gemini"):
    return next((w for w in ordered_windows(account, pool) if is_weekly_key(w.key)), None)


def window_length(account: Account, window):
    """Seconds in the quota window when it can be inferred from the key (or from a sibling sharing the reset)."""
    if is_short_key(window.key):
        return 5 * 3600
    if is_weekly_key(window.key):
        return 7 * 86400
    for other in account.windows:
        if (
            other.key != window.key
            and not empty_ultra_window(account, other)
            and window.resets_at
            and same_reset(other.resets_at, window.resets_at)
        ):
            length = window_length(account, other) if not other.key.startswith("scoped:") else None
            if length:
                return length
    return None


def pace(account: Account, window, now: float):
    """Fraction of the window elapsed: where usage would sit if spent evenly. None when unknown."""
    length = window_length(account, window)
    if not length or window.resets_at is None or window.resets_at <= now:
        return None
    return min(1.0, max(0.0, 1 - (window.resets_at - now) / length))


REPLICA_JITTER_PT = 2.0


def cycle_samples(
    samples,
    current_reset: float | None = None,
    current_used: float | None = None,
    now: float | None = None,
) -> list[tuple[float, float]]:
    """Slice samples to the active cycle and clamp <=2 pt replica jitter so usage stays monotonic."""
    if current_used is not None and current_reset is None and current_used <= 0:
        return []
    if now is not None and current_reset is not None and current_reset <= now:
        return []
    out: list[tuple[float, float]] = []
    peak = 0.0
    prev_reset: float | None = None
    for item in samples:
        at, used = item[0], item[1]
        reset = item[2] if len(item) >= 3 else None
        if now is not None and reset is not None and reset <= now:
            out = []
            peak = 0.0
            prev_reset = None
            continue
        if current_reset is not None and reset is not None and not same_reset(reset, current_reset):
            out = []
            peak = 0.0
            prev_reset = None
            continue
        if prev_reset is not None and reset is not None and not same_reset(prev_reset, reset):
            out = []
            peak = used
        elif out and peak - used > REPLICA_JITTER_PT:
            out = []
            peak = used
        else:
            peak = max(peak, used) if out else used
        out.append((at, peak))
        if reset is not None:
            prev_reset = reset
    if current_used is not None and out and peak - current_used > REPLICA_JITTER_PT:
        return []
    return out


def ewma_rate(
    samples,
    now: float,
    span: float = 7200,
    tau: float = 1800.0,
    idle_s: float = 3600.0,
):
    """Non-negative smoothed growth in %/h over the current reset cycle (30-minute time constant)."""
    windowed = [s for s in samples if 0 <= now - s[0] <= span]
    recent = cycle_samples(windowed)
    if len(recent) < 2 or recent[-1][0] - recent[0][0] < 300:
        return None
    first_at_peak = next(t for t, u in recent if u >= recent[-1][1])
    if recent[-1][0] - first_at_peak >= idle_s:
        return 0.0
    weighted = total = 0.0
    anchor_t, anchor_u = recent[0]
    for t1, u1 in recent[1:]:
        if t1 - anchor_t < 30:
            continue
        rate = max(0.0, (u1 - anchor_u) / ((t1 - anchor_t) / 3600))
        weight = tau * (math.exp(-(now - t1) / tau) - math.exp(-(now - anchor_t) / tau))
        weighted += weight * rate
        total += weight
        anchor_t, anchor_u = t1, u1
    if not total:
        return None
    if now - anchor_t >= 30:
        total += tau * (1.0 - math.exp(-(now - anchor_t) / tau))
    return max(0.0, weighted / total)


def growth(rows, since: float) -> dict[tuple[str, str], float]:
    """Sum of net usage growth per (account, window) since `since`, ignoring resets, gaps, and replica bounce."""
    out: dict[tuple[str, str], float] = {}
    previous = None  # (account, window, observed, high_water, reset)
    for account, window, observed, used, reset in rows:
        if observed < since:
            if (
                previous
                and previous[:2] == (account, window)
                and same_reset(previous[4], reset)
                and previous[3] - used <= REPLICA_JITTER_PT
            ):
                previous = (account, window, observed, max(previous[3], used), reset)
            else:
                previous = (account, window, observed, used, reset)
            continue
        if (
            previous
            and previous[:2] == (account, window)
            and same_reset(previous[4], reset)
            and observed - previous[2] <= 3600
            and previous[3] - used <= REPLICA_JITTER_PT
        ):
            high = max(previous[3], used)
            delta = high - previous[3]
            if 0 < delta <= 100:
                out[(account, window)] = out.get((account, window), 0.0) + delta
            previous = (account, window, observed, high, reset)
        else:
            previous = (account, window, observed, used, reset)
    return out


# ── 1. binding cap: how many full 5-hour bursts the weekly window still allows ───────────────────────
@dataclass(frozen=True)
class Binding:
    binding: str  # "weekly" | "5h"
    weekly_per_burst: float  # weekly points consumed by one full 5h window
    bursts_left: float  # full 5h bursts before the weekly window locks
    per_day: float | None  # bursts available per day until the weekly reset
    short_headroom: float  # 5h points left right now


def binding(account: Account, growth_map, now: float, pool: str = "gemini") -> Binding | None:
    short, weekly = short_window(account, pool), weekly_window(account, pool)
    if (
        short is None
        or weekly is None
        or short.pool != weekly.pool
        or short.used is None
        or weekly.used is None
    ):
        return None
    g_short = growth_map.get((account.key, short.key), 0.0)
    g_week = growth_map.get((account.key, weekly.key), 0.0)
    if g_short < 20 or g_week <= 0:
        return None  # need at least a fifth of a 5h window observed to estimate the ratio
    per_burst = 100 * g_week / g_short
    bursts_left = max(0.0, 100 - weekly.used) / per_burst if per_burst > 0 else math.inf
    days = (weekly.resets_at - now) / 86400 if weekly.resets_at and weekly.resets_at > now else None
    per_day = bursts_left / days if days and days > 0 else None
    return Binding(
        "weekly" if bursts_left < 1.0 else "5h",
        per_burst,
        bursts_left,
        per_day,
        max(0.0, 100 - short.used),
    )


# ── 2. chained runway / blackout gap for one provider ──────────────────────────────────────────────
@dataclass(frozen=True)
class Blackout:
    runway_s: float  # how long chained rotation lasts at the current rate
    first_reset_s: float | None  # seconds until the earliest 5h reset among usable accounts
    gap_s: float  # seconds with every account locked (0 = none)
    rate: float  # %/h used for the simulation
    uncapped: tuple[str, ...] = ()  # slots with weekly headroom and no 5-hour window at all (Claude Ultra)


def blackout(state: ProviderState, rate: float | None, now: float, pool: str = "gemini") -> Blackout | None:
    if not rate or rate <= 0:
        return None
    usable = [
        a
        for a in state.accounts
        if not a.api_key
        and not a.disabled
        and a.switchable
        and (short_window(a, pool) or weekly_window(a, pool))
    ]
    if not usable:
        return None
    runway = 0.0
    resets = []
    uncapped = []
    for a in usable:
        short, weekly = short_window(a, pool), weekly_window(a, pool)
        if weekly is not None and weekly.used is not None and weekly.used >= 99:
            continue  # weekly lock-out: not part of the chain
        if short is None:
            uncapped.append(a.slot)  # no 5-hour limit: this account alone bridges any gap
            continue
        if short.used is None:
            continue
        runway += max(0.0, 100 - short.used) / rate * 3600
        if short.resets_at and short.resets_at > now:
            resets.append(short.resets_at - now)
    first = min(resets) if resets else None
    gap = max(0.0, first - runway) if first is not None and not uncapped else 0.0
    return Blackout(runway, first, gap, rate, tuple(uncapped))


# ── 3. pre-warm a dormant standby account ──────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Prewarm:
    slot: str
    label: str
    active_exhaust_s: float


def prewarm(state: ProviderState, rate: float | None, now: float, pool: str = "gemini") -> Prewarm | None:
    if not rate or rate <= 0:
        return None
    active = next((a for a in state.accounts if a.active), None)
    short = short_window(active, pool) if active else None
    if short is None or short.used is None:
        return None
    exhaust = max(0.0, 100 - short.used) / rate * 3600
    if exhaust > 5 * 3600:
        return None
    for a in state.accounts:
        if a.active or a.api_key or a.disabled or not a.switchable:
            continue
        w = short_window(a, pool)
        if w is not None and (w.used or 0) == 0 and w.resets_at is None:  # 5h clock has not started
            return Prewarm(a.slot, a.label, exhaust)
    return None


# ── 4. leverage: dollars of API work per quota point, cache hit health ──────────────────────────────
@dataclass(frozen=True)
class Leverage:
    provider: str
    cost_30m: float
    quota_delta_30m: float | None
    per_point: float | None  # USD of API-equivalent per quota percentage point
    hit_30m: float | None  # cache-read share of context, last 30 min
    hit_60m: float | None  # same, previous 30–60 min
    cold: bool  # hit rate collapsed vs the baseline


def leverage(provider: str, requests, prices, quota_delta_30m: float | None, now: float) -> Leverage | None:
    recent = [r for r in requests if r[0] == provider and r[2] >= now - 1800]
    older = [r for r in requests if r[0] == provider and now - 3600 <= r[2] < now - 1800]
    if len(recent) < 3:
        return None

    def hit(rows):
        context = sum(r[3] + r[4] + r[5] for r in rows)
        return (sum(r[4] for r in rows) / context) if context else None

    cost = sum(prices.cost(r[1], r[3], r[6], r[4], r[5], 0.0) for r in recent)
    h30, h60 = hit(recent), hit(older) if len(older) >= 3 else None
    per_point = cost / quota_delta_30m if quota_delta_30m and quota_delta_30m > 0.5 else None
    cold = h30 is not None and h60 is not None and h60 - h30 >= 0.25
    return Leverage(provider, cost, quota_delta_30m, per_point, h30, h60, cold)


# ── 5. active session: context size, cache TTL countdown, what /compact would save ─────────────────
@dataclass(frozen=True)
class Session:
    provider: str
    model: str
    context_tokens: float
    last_call_s: float
    ttl_left_s: float  # time until the prompt cache for that context expires
    compact_saving: float  # fraction of per-turn input a fresh/compacted context would remove


def session(
    provider: str, requests, now: float, ttl_s: float = 300.0, floor_tokens: float = 30_000
) -> Session | None:
    rows = [r for r in requests if r[0] == provider and r[2] >= now - 6 * 3600]
    if not rows:
        return None
    last = rows[-1]
    context = last[3] + last[4] + last[5]
    if context <= 0:
        return None
    age = now - last[2]
    return Session(
        provider, last[1], context, age, max(0.0, ttl_s - age), max(0.0, (context - floor_tokens) / context)
    )


# ── 6. stop-work: an agent spinning its wheels late in the window / late at night ─────────────────
@dataclass(frozen=True)
class StopWork:
    ratio: float  # context tokens read per output token, last 30 min
    requests_30m: int
    reason: str
    recover_at: float | None  # when the active 5h window resets if you stop now
    provider: str = ""  # whose active 5h window is nearly spent ("" for the late-night reason)
    slot: str = ""
    used: float | None = None  # that window's used %


def stop_work(
    requests, states: list[ProviderState], today_cost: float, now: float, pool: str = "gemini"
) -> StopWork | None:
    recent = [r for r in requests if r[2] >= now - 1800]
    if len(recent) < 12:
        return None
    output = sum(r[6] for r in recent)
    context = sum(r[3] + r[4] for r in recent)
    ratio = context / output if output else math.inf
    hour = datetime.fromtimestamp(now).hour
    late = hour >= 23 or hour < 6
    hot = max(
        (
            (short_window(a, pool).used or 0, s.provider, a.slot)
            for s in states
            for a in s.accounts
            if a.active and short_window(a, pool)
        ),
        default=None,
    )
    if hot is not None and hot[0] < 85:
        hot = None
    if ratio < 150 or not (late or hot):
        return None
    reason = "late-night loop" if late else "5h window nearly spent"
    resets = [
        short_window(a, pool).resets_at
        for s in states
        for a in s.accounts
        if a.active and short_window(a, pool) and short_window(a, pool).resets_at
    ]
    return StopWork(
        ratio,
        len(recent),
        reason,
        min(resets) if resets else None,
        provider=hot[1] if hot else "",
        slot=hot[2] if hot else "",
        used=hot[0] if hot else None,
    )


# ── 7. cross-engine failover: send work to the coolest provider for a while ───────────────────────
@dataclass(frozen=True)
class Failover:
    hot: str
    cool: str
    hot_dev: float  # points above pace
    cool_dev: float
    minutes: float | None  # how long the hot provider needs to fall back to pace at its current rate


def failover(deviations: dict[str, float], rates: dict[str, float | None]) -> Failover | None:
    """`deviations`: provider → (used − pace) of its binding window in points; positive = ahead of pace."""
    if len(deviations) < 2:
        return None
    hot, cool = max(deviations, key=deviations.get), min(deviations, key=deviations.get)
    if deviations[hot] < 10 or deviations[cool] > 0 or hot == cool:
        return None
    rate = rates.get(hot)
    minutes = deviations[hot] / rate * 60 if rate and rate > 0 else None
    return Failover(hot, cool, deviations[hot], deviations[cool], minutes)


# ── 8. rhythm-adjusted pace: where usage would sit given *your* weekly rhythm ──────────────────────
def rhythm_pace(weights: list[float], start: float, end: float, now: float) -> float | None:
    """Fraction of the window's expected work already elapsed, weighting each hour by the user's own
    hour-of-week spending distribution (168 buckets, Monday 00h first). None without enough history."""
    if not weights or sum(weights) <= 0 or end <= start or now <= start:
        return None
    if now >= end:
        return 1.0

    def integrate(a: float, b: float) -> float:
        total, t = 0.0, a
        while t < b:
            local = datetime.fromtimestamp(t)
            bucket = local.weekday() * 24 + local.hour
            next_hour = (math.floor(t / 3600) + 1) * 3600
            step = min(b, next_hour) - t
            total += weights[bucket] * step / 3600
            t = min(b, next_hour)
        return total

    whole = integrate(start, end)
    return integrate(start, now) / whole if whole > 0 else None


# ── 9. requests still billed to a previous login after a switch ────────────────────────────────────
@dataclass(frozen=True)
class Misbilled:
    provider: str
    active_slot: str
    billed: tuple[tuple[str, int, float], ...]  # (slot label or raw id, requests, last ts) per other login
    since: float
    since_switch: bool  # True when `since` is the last switch made from this board


def misbilled(state: ProviderState, by_account, since: float, since_switch: bool) -> Misbilled | None:
    """Requests whose recorded login is not the active account: Codex CLIs started before a switch keep the
    old token in memory, so their work is billed to the previous account until they are restarted."""
    active = next((a for a in state.accounts if a.active), None)
    if active is None or not active.account_id:
        return None
    labels = {a.account_id: f"#{a.slot} {a.label}" for a in state.accounts if a.account_id}
    billed = [
        (labels.get(account, account[:8] + "…"), int(count), float(last))
        for account, count, last in by_account
        if account and account != active.account_id
    ]
    if not billed:
        return None
    return Misbilled(state.provider, active.slot, tuple(billed), since, since_switch)


def compute(
    states: list[ProviderState],
    history,
    ledger,
    prices,
    pulse_today_cost: float,
    now: float,
    pool: str = "gemini",
) -> Insights:
    """All insights for the board; every piece degrades to None/empty on thin data."""
    out = Insights()
    week_rows = history.recent(now - 7 * 86400)
    growth_map = growth(week_rows, now - 7 * 86400)
    rates: dict[str, float | None] = {}
    deviations: dict[str, float] = {}
    quota_30m: dict[str, float | None] = {}
    for state in states:
        for a in state.accounts:
            b = binding(a, growth_map, now, pool)
            if b is not None:
                out.bindings[a.key] = b
        active = next((a for a in state.accounts if a.active), None)
        short = short_window(active, pool) if active else None
        week = weekly_window(active, pool) if active else None
        short_rate = None
        rate = None
        if active and short:
            samples = (
                []
                if short.used is None
                else cycle_samples(
                    history.samples(active.key, short.key, now), short.resets_at, short.used, now
                )
            )
            short_rate = rate = ewma_rate(samples, now, idle_s=1800.0) if active.fresh(now) else None
            earlier = [used for at, used in samples if at <= now - 1800]
            quota_30m[state.provider] = (
                max(0.0, short.used - earlier[-1]) if earlier and short.used is not None else None
            )
            frac = pace(active, short, now)
            wfrac = pace(active, week, now) if week else None
            devs = [
                u - f * 100
                for u, f in ((short.used, frac), (week.used if week else None, wfrac))
                if u is not None and f is not None
            ]
            if devs:
                deviations[state.provider] = max(devs)
        elif active and week:
            samples = (
                []
                if week.used is None
                else cycle_samples(history.samples(active.key, week.key, now), week.resets_at, week.used, now)
            )
            rate = ewma_rate(samples, now, idle_s=3600.0) if active.fresh(now) else None
            earlier = [used for at, used in samples if at <= now - 1800]
            quota_30m[state.provider] = (
                max(0.0, week.used - earlier[-1]) if earlier and week.used is not None else None
            )
            wfrac = pace(active, week, now)
            if week.used is not None and wfrac is not None:
                deviations[state.provider] = week.used - wfrac * 100
        rates[state.provider] = rate
        bo = blackout(state, short_rate, now, pool)
        if bo is not None:
            out.blackouts[state.provider] = bo
        pw = prewarm(state, short_rate, now, pool)
        if pw is not None:
            out.prewarms[state.provider] = pw
    if ledger is not None:
        try:
            requests = ledger.requests_since(now - 6 * 3600)
            out.rhythm = ledger.rhythm_weights(now, 30)
        except Exception:
            requests = []
        for state in states:
            lev = leverage(state.provider, requests, prices, quota_30m.get(state.provider), now)
            if lev is not None:
                out.leverages[state.provider] = lev
            ttl_s = (
                3600.0
                if state.provider == "claude"
                and hasattr(ledger, "has_1h_cache")
                and ledger.has_1h_cache("claude", now - 3600)
                else 300.0
            )
            ses = session(state.provider, requests, now, ttl_s=ttl_s)
            if ses is not None:
                out.sessions[state.provider] = ses
        out.stop = stop_work(requests, states, pulse_today_cost, now, pool=pool)
        for state in states:
            switched = history.last_switch(state.provider)
            since_switch = bool(switched) and switched >= now - 6 * 3600
            # Without a board switch, only inspect the last 30 minutes so external logins (ccswap / codex login)
            # do not look "misbilled" for 6 hours because of work done before switching.
            since = switched if since_switch else now - 1800
            try:
                rows = ledger.requests_by_account(state.provider, since)
            except Exception:
                continue
            mb = misbilled(state, rows, since, since_switch)
            if mb is not None:
                out.misbilled[state.provider] = mb
    out.failover = failover(deviations, rates)
    return out


@dataclass
class Insights:
    bindings: dict[str, Binding] = field(default_factory=dict)  # account key → Binding
    blackouts: dict[str, Blackout] = field(default_factory=dict)  # provider → Blackout
    prewarms: dict[str, Prewarm] = field(default_factory=dict)
    leverages: dict[str, Leverage] = field(default_factory=dict)
    sessions: dict[str, Session] = field(default_factory=dict)
    stop: StopWork | None = None
    failover: Failover | None = None
    misbilled: dict[str, Misbilled] = field(default_factory=dict)  # provider → requests billed elsewhere
    rhythm: list[float] = field(default_factory=list)  # 168 hour-of-week weights (USD)
