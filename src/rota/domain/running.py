"""The call tree of the agents running now: who started whom, and what each spent in the last minutes."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime

from .models import model_provider

Model = tuple[str, str]  # (family: "claude", "codex" for GPT, "agy" for Gemini; model, "" when not known)
SPEND_WINDOW_S = 15 * 60
CALLS_WINDOW_S = 7 * 86400
DAY_S = 24 * 3600.0
QUARTER_S = 900
FRESH_S = 15 * 60.0  # a call can count as new this long: some are only found a few minutes later
SETTLED_S = 2.0  # a process this young may still be a fork about to become something else


@dataclass(frozen=True)
class Node:
    provider: str
    place: str
    busy: bool
    usd: float = 0.0  # own requests in the last 15 minutes, at API prices
    threads: int = 1  # sessions in this one process with requests in the last 15 minutes (Codex runs several)
    subagents: int = 0  # Claude subagents of the session with requests in the last 15 minutes
    subagents_usd: float = 0.0
    calls: tuple[Node, ...] = ()

    @property
    def total(self) -> float:
        return self.usd + self.subagents_usd + sum(n.total for n in self.calls)

    def providers(self) -> set[str]:
        return {self.provider}.union(*(n.providers() for n in self.calls))


@dataclass(frozen=True)
class Tally:
    """Calls by day, for the number on the panel."""

    today: int = 0
    best: int = 0  # the most on one earlier day of the week
    best_day: float = 0.0  # a time on it
    recent: frozenset[tuple[str, str]] = frozenset()  # (caller, callee) with a call in the last 24 hours
    # (id, (caller, callee) families) of the calls of the last minutes
    fresh: tuple[tuple[str, tuple[str, str]], ...] = ()
    # (quarter of an hour since 1970, calls): what `today` and `best` come from. A day begins on a quarter in every
    # time zone, so that a board can count the calls of another machine by its own days.
    quarters: tuple[tuple[int, int], ...] = ()
    last: tuple[tuple[tuple[str, str], float], ...] = ()  # when each pair had its last call: for `recent`


@dataclass(frozen=True)
class Part:
    """The share of one device."""

    name: str
    open: tuple[tuple[str, int, int], ...] = ()  # (provider, working, open)
    spent: tuple[tuple[str, float], ...] = ()  # (provider, USD in the last 15 minutes)
    made: int = 0  # calls of the last 7 days
    made_by: tuple[tuple[str, int], ...] = ()  # (family, those of them that it made or got)
    note: str = ""  # why its counts are not of this moment


@dataclass(frozen=True)
class Running:
    roots: tuple[Node, ...] = ()  # trees with something going on, the busiest first
    idle: tuple[tuple[str, int], ...] = ()  # (provider, open but idle sessions)
    calls: tuple[tuple[str, str, int], ...] = ()  # (caller, callee, times) between families, last 7 days
    own: tuple[tuple[str, str, int], ...] = ()  # (family, model called or "", times) inside one
    live: frozenset[tuple[str, str]] = frozenset()  # (caller, callee) families of the calls running now
    open: tuple[tuple[str, int, int], ...] = ()  # (provider, working, open)
    unknown: tuple[tuple[str, int], ...] = ()  # (family called, times) where the caller is not known
    tally: Tally = Tally()
    parts: tuple[Part, ...] = ()  # by device, when there is more than this one
    spent: tuple[tuple[str, float], ...] = ()  # (provider, USD of its requests in the last 15 minutes)

    @property
    def made(self) -> int:
        """All calls of the last 7 days."""
        return sum(n for *_, n in (*self.calls, *self.own, *self.unknown))

    @property
    def working(self) -> int:
        return sum(w for _, w, _ in self.open)

    @property
    def total(self) -> int:
        return sum(n for _, _, n in self.open)


def session_of(provider: str, source: str) -> tuple[str, bool]:
    """(session, is a subagent of it) for the transcript a request was read from."""
    if provider == "claude":
        head, sub, _ = source.partition("/subagents/")
        return head.rsplit("/", 1)[-1].removesuffix(".jsonl"), bool(sub)
    if provider == "agy":
        return source.rsplit("/", 1)[-1].removesuffix(".db"), False
    return source, False


def _session(agent) -> str:
    return agent.sessions[-1] if agent.sessions else ""  # Codex: rollout names start with their time


def _called_session(agent) -> str:
    """The session a process was started for. Later ones are subagents inside it."""
    return agent.sessions[0] if agent.sessions else ""


def _known_session(agent) -> str:
    """The session of a process that has only one. Which of several gave a command cannot be seen from outside."""
    return agent.sessions[0] if len(agent.sessions) == 1 else ""


def new_calls(agents, now: float) -> list[tuple[str, float, str, str, str, str]]:
    """(key, time, caller, callee, caller's session, callee's session) of every running agent that another agent
    started."""
    by_pid = {a.pid: a for a in agents}
    return [
        (
            a.key,
            a.started,
            by_pid[a.parent].provider,
            a.provider,
            _known_session(by_pid[a.parent]),
            _called_session(a),
        )
        for a in agents
        if a.parent in by_pid and now - a.started >= SETTLED_S
    ]


class Models:
    """Which model each session, and each Claude subagent, mostly ran on. From (provider, source, model, output
    tokens) rows; `starts` says when each subagent of the week began, so that one from before it does not count."""

    def __init__(self, rows=(), starts: dict[str, float] | None = None):
        best: dict[tuple[str, str], tuple[float, str]] = {}
        for provider, source, model, output in rows:
            if (output or 0) >= best.get((provider, source), (-1.0, ""))[0]:
                best[provider, source] = (output or 0, model)
        self._main: dict[tuple[str, str], str] = {}
        self._subs: dict[str, tuple[str, str]] = {}  # subagent transcript → (its session, model)
        for (provider, source), (_, model) in best.items():
            session, is_sub = session_of(provider, source)
            if is_sub:
                self._subs[source] = (session, model)
            else:
                self._main[provider, session] = model
        self.starts = dict.fromkeys(self._subs, 0.0) if starts is None else starts
        self.subagent_calls = Counter(self.subagent(s) for s in self._subs if s in self.starts)

    def of(self, provider: str, session: str) -> Model:
        model = self._main.get((provider, session), "")
        return model_provider(model) or provider, model  # Antigravity runs Claude and GPT models too

    def subagent(self, source: str) -> tuple[Model, Model] | None:
        if source not in self._subs:
            return None
        session, model = self._subs[source]
        return self.of("claude", session), (model_provider(model) or "claude", model)


def tally(calls, models: Models, now: float) -> Tally:
    """`calls` are (time, caller, callee, their sessions, id) of the week. Claude's subagents come from `models`."""
    pairs = [
        (at, key, (models.of(caller, by)[0] if caller else "", models.of(callee, session)[0]))
        for at, caller, callee, by, session, key in calls
    ]
    for source, at in models.starts.items():
        if (found := models.subagent(source)) is not None:
            pairs.append((at, source, (found[0][0], found[1][0])))
    quarters: Counter = Counter()
    last, fresh = {}, []
    for at, key, pair in pairs:
        quarters[int(at // QUARTER_S)] += 1
        if pair[0] and pair[0] != pair[1]:
            last[pair] = max(at, last.get(pair, at))
        if at >= now - FRESH_S:
            fresh.append((key, pair))
    return by_day(quarters, now, last, tuple(fresh))


def by_day(quarters, now: float, last=(), fresh=()) -> Tally:
    """Today, and the best of the days before it, in the time zone of this machine and within the last 7 days."""
    days: Counter = Counter()
    kept = {
        q: n
        for q, n in quarters.items()
        if now - CALLS_WINDOW_S < (q + 1) * QUARTER_S and q * QUARTER_S <= now
    }
    for q, n in kept.items():
        days[date.fromtimestamp(q * QUARTER_S)] += n
    today = days.pop(date.fromtimestamp(now), 0)
    best, best_day = max(((n, day) for day, n in days.items()), default=(0, None))
    at = datetime.combine(best_day, datetime.min.time()).timestamp() if best_day else 0.0
    last = dict(last)
    recent = frozenset(pair for pair, when in last.items() if when >= now - DAY_S)
    return Tally(today, best, at, recent, fresh, tuple(sorted(kept.items())), tuple(sorted(last.items())))


def made_with(r: Running, family: str) -> int:
    """The calls of the week that this family made or got."""
    between = sum(n for a, b, n in r.calls if family in (a, b))
    return between + sum(n for f, _, n in r.own if f == family) + sum(n for f, n in r.unknown if f == family)


def merge(here: Running, others, now: float) -> Running:
    """This device and the others as one: `others` are (name, its counts or None, a note about their age). A session
    belongs to one device, so the counts add up. What runs is only taken from a device that speaks at this moment."""

    def add(rows) -> tuple:
        total: Counter = Counter()
        for *key, n in rows:
            total[tuple(key)] += n
        return tuple((*key, n) for key, n in total.most_common())

    def part(name: str, r: Running | None, note: str) -> Part:
        if r is None:
            return Part(name, note=note)
        made_by = tuple((family, made_with(r, family)) for family in ("claude", "codex", "agy"))
        return Part(name, () if note else r.open, () if note else r.spent, r.made, made_by, note)

    there = [(name, r) for name, r, _ in others if r is not None]
    now_there = [(name, r) for name, r, note in others if r is not None and not note]
    everyone = [here, *(r for _, r in there)]
    speaking = [here, *(r for _, r in now_there)]
    quarters: Counter = Counter()
    last: dict[tuple[str, str], float] = {}
    for r in everyone:
        quarters.update(dict(r.tally.quarters))
        for pair, when in r.tally.last:
            last[pair] = max(when, last.get(pair, when))
    fresh = [
        *here.tally.fresh,
        *((f"{name}:{key}", pair) for name, r in there for key, pair in r.tally.fresh),
    ]
    opened: Counter = Counter()
    for r in speaking:
        for provider, working, open_ in r.open:
            opened[provider, "working"] += working
            opened[provider, "open"] += open_
    providers = sorted({provider for provider, _ in opened})
    roots = [*here.roots]
    for name, r in now_there:
        roots += [replace(n, place=f"{name}:{n.place}") for n in r.roots]
    return Running(
        tuple(sorted(roots, key=lambda n: (-n.total, not n.busy))),
        add(row for r in speaking for row in r.idle),
        add(row for r in everyone for row in r.calls),
        add(row for r in everyone for row in r.own),
        frozenset().union(*(r.live for r in speaking)),
        tuple((p, opened[p, "working"], opened[p, "open"]) for p in providers),
        add(row for r in everyone for row in r.unknown),
        by_day(quarters, now, last, tuple(fresh)),
        (part("here", here, ""), *(part(*other) for other in others)),
        add(row for r in speaking for row in r.spent),
    )


def arrived(known: set[str], running: Running | None) -> dict[tuple[str, str], int]:
    """(caller, callee) → how many of the last minutes' calls are not `known`. By id, not by the difference of two
    counts: those also change when a call gets a week old, when its model becomes known, or when an old session is
    found late. A caller that is not known is ""."""
    return dict(Counter(pair for key, pair in (running.tally.fresh if running else ()) if key not in known))


def build(agents, spend, calls=(), models: Models | None = None) -> Running:
    """`spend` rows are (provider, source, usd) of the last 15 minutes, `calls` rows (caller, callee, caller's
    session, callee's session) of the last 7 days, the caller "" when it is not known. Sessions that
    are open but idle are only counted; a tree stays
    as long as anything in it works or spent something."""
    models = models or Models()
    edges = Counter(models.subagent_calls)
    unknown: Counter = Counter()
    for caller, callee, caller_session, callee_session in calls:
        if not caller:
            unknown[models.of(callee, callee_session)[0]] += 1
            continue
        edges[models.of(caller, caller_session), models.of(callee, callee_session)] += 1
    between: Counter = Counter()
    within: Counter = Counter()
    for (caller, callee), n in edges.items():
        if caller[0] == callee[0]:
            within[callee] += n
        else:
            between[caller[0], callee[0]] += n
    by_pid = {a.pid: a for a in agents}
    live = {
        (models.of(up.provider, _session(up)), models.of(a.provider, _called_session(a)))
        for a in agents
        if (up := by_pid.get(a.parent)) is not None
    }
    sessions = {s for a in agents if a.provider == "claude" for s in a.sessions}
    live |= {models.subagent(s) for p, s, _ in spend if p == "claude" and session_of(p, s)[0] in sessions}
    own: dict[tuple[str, str], float] = defaultdict(float)
    subs: dict[tuple[str, str], list[float]] = defaultdict(list)
    for provider, source, usd in spend:
        session, is_sub = session_of(provider, source)
        if is_sub:
            subs[provider, session].append(usd)
        else:
            own[provider, session] += usd
    spent: Counter = Counter()
    for provider, _, usd in spend:
        spent[provider] += usd
    pids = {a.pid for a in agents}
    below = defaultdict(list)
    for a in agents:
        below[a.parent if a.parent in pids else None].append(a)

    def node(a) -> Node:
        threads = [own[a.provider, s] for s in a.sessions if (a.provider, s) in own]
        usd = sum(threads)
        inside = [u for s in a.sessions for u in subs.get((a.provider, s), ())]
        spent = bool(usd or inside)
        # A CLI that does not say whether it works: it does if it spent, or if another agent waits for it.
        busy = a.busy if a.busy is not None else spent or a.parent in pids
        calls = tuple(node(c) for c in below[a.pid])
        return Node(a.provider, a.place, busy, usd, max(1, len(threads)), len(inside), sum(inside), calls)

    def alive(n: Node) -> bool:
        return n.busy or n.total > 0 or any(alive(c) for c in n.calls)

    def size(n: Node) -> list[Node]:
        return [n, *(x for c in n.calls for x in size(c))]

    trees = [node(a) for a in below[None]]
    shown = sorted((t for t in trees if alive(t)), key=lambda t: (-t.total, not t.busy))
    idle = Counter(n.provider for t in trees if not alive(t) for n in size(t))
    everyone = [n for t in trees for n in size(t)]
    return Running(
        tuple(shown),
        tuple(idle.most_common()),
        tuple((a, b, n) for (a, b), n in between.most_common()),
        tuple((family, model, n) for (family, model), n in within.most_common()),
        frozenset((pair[0][0], pair[1][0]) for pair in live if pair),
        tuple(
            (p, sum(n.busy for n in everyone if n.provider == p), sum(n.provider == p for n in everyone))
            for p in sorted({n.provider for n in everyone})
        ),
        tuple(unknown.most_common()),
        spent=tuple(spent.most_common()),
    )
