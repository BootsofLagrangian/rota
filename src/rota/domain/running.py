"""The call tree of the agents running now: who started whom, and what each spent in the last minutes."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field

SPEND_WINDOW_S = 15 * 60
CALLS_WINDOW_S = 7 * 86400
SETTLED_S = 2.0  # a process this young may still be a fork about to become something else


@dataclass(frozen=True)
class Node:
    provider: str
    place: str
    busy: bool
    usd: float = 0.0  # own requests in the last 15 minutes, at API prices
    subagents: int = 0  # subagents inside the session with requests in the last 15 minutes
    subagents_usd: float = 0.0
    calls: tuple[Node, ...] = ()

    @property
    def total(self) -> float:
        return self.usd + self.subagents_usd + sum(n.total for n in self.calls)

    def providers(self) -> set[str]:
        return {self.provider}.union(*(n.providers() for n in self.calls))


@dataclass(frozen=True)
class Running:
    roots: tuple[Node, ...] = ()  # trees with something going on, the busiest first
    idle: tuple[tuple[str, int], ...] = ()  # (provider, open but idle sessions)
    calls: tuple[tuple[str, str, int], ...] = field(default=())  # (caller, callee, times) in the last 7 days
    working: int = 0
    total: int = 0


def session_of(provider: str, source: str) -> tuple[str, bool]:
    """(session, is a subagent of it) for the transcript a request was read from."""
    if provider == "claude":
        head, sub, _ = source.partition("/subagents/")
        return head.rsplit("/", 1)[-1].removesuffix(".jsonl"), bool(sub)
    if provider == "agy":
        return source.rsplit("/", 1)[-1].removesuffix(".db"), False
    return source, False


def new_calls(agents, now: float) -> list[tuple[str, float, str, str]]:
    """(key, time, caller, callee) of every running agent that another agent started."""
    by_pid = {a.pid: a for a in agents}
    return [
        (a.key, a.started, by_pid[a.parent].provider, a.provider)
        for a in agents
        if a.parent in by_pid and now - a.started >= SETTLED_S
    ]


def build(agents, spend, calls=()) -> Running:
    """`spend` rows are (provider, source, usd) of the last 15 minutes. Sessions that are open but idle are only
    counted; a tree stays as long as anything in it works or spent something."""
    own: dict[tuple[str, str], float] = defaultdict(float)
    subs: dict[tuple[str, str], list[float]] = defaultdict(list)
    for provider, source, usd in spend:
        session, is_sub = session_of(provider, source)
        if is_sub:
            subs[provider, session].append(usd)
        else:
            own[provider, session] += usd
    pids = {a.pid for a in agents}
    below = defaultdict(list)
    for a in agents:
        below[a.parent if a.parent in pids else None].append(a)

    def node(a) -> Node:
        main, rest = a.sessions[:1], a.sessions[1:]  # Codex: the other open rollouts are its subagents
        usd = sum(own.get((a.provider, s), 0.0) for s in main)
        inside = [u for s in main for u in subs.get((a.provider, s), ())]
        inside += [own[a.provider, s] for s in rest if (a.provider, s) in own]
        spent = bool(usd or inside)
        # A CLI that does not say whether it works: it does if it spent, or if another agent waits for it.
        busy = a.busy if a.busy is not None else spent or a.parent in pids
        calls = tuple(node(c) for c in below[a.pid])
        return Node(a.provider, a.place, busy, usd, len(inside), sum(inside), calls)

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
        tuple(calls),
        sum(n.busy for n in everyone),
        len(everyone),
    )
