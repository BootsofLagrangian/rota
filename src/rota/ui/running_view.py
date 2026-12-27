"""The Running now panel: the agents at work, drawn as a call tree, and who calls whom over the week.

The cards say how full each account is and Pulse what the month was worth; this is the only place that shows the
sessions themselves. Sessions that are open but idle are counted, not listed."""

from __future__ import annotations

from dataclasses import replace

from rich.text import Text
from textual.widget import Widget

from ..domain.running import Node, Running
from .call_graph import MIN_HEIGHT, MIN_WIDTH, graph_lines
from .cards import join_lines
from .pulse_view import _wrap_alert
from .text import fit, money, provider_color
from .theme import FG, LINE, MUTED, PANEL, SOFT, WARN

SIDE_BY_SIDE = 100  # from this width the graph stands beside the tree
GRAPH_MAX, GRAPH_ROWS = 66, 11
NAMES = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}


def _name(provider: str) -> str:
    return NAMES.get(provider, provider)


def attention(misbilled: dict, stale: dict, width: int) -> list[Text]:
    """Codex sessions still running on the login used before a switch: only a restart moves them. The other CLIs
    pick up the new login by themselves. Billing records outlive the sessions behind them, so without a running
    session there is nothing to act on (account details keep the record)."""
    old = stale.get("codex")
    if old is None:
        return []
    row = Text(NAMES["codex"], style=provider_color("codex"))
    mb = misbilled.get("codex")
    if mb is not None:
        total = sum(n for _, n, _ in mb.billed)
        slots = ", ".join(label.split(" ")[0] for label, _, _ in mb.billed)
        row.append(f" {total} requests from old sessions billed to {slots}", style=WARN)
    else:
        n = len(old.procs)
        row.append(f" {n} session{'s' if n > 1 else ''} opened before the switch", style=WARN)
    row.append(" → restart them", style=SOFT)
    return _wrap_alert(row, width)


def _alike(calls: tuple[Node, ...]) -> tuple[list[list[Node]], list[Node]]:
    """Three or more plain calls to the same CLI share one row (`Codex ×8`); the rest keep their own."""
    plain: dict[str, list[Node]] = {}
    for c in calls:
        if not c.calls and not c.subagents:
            plain.setdefault(c.provider, []).append(c)
    many = [group for group in plain.values() if len(group) >= 3]
    return many, [c for c in calls if not any(c is x for group in many for x in group)]


def tree_lines(roots: tuple[Node, ...], width: int) -> list[Text]:
    """One row per agent, joined by edges from caller to callee, with its own spending on the right."""
    out: list[Text] = []

    def add(left: Text, usd: float) -> None:
        amount = Text(money(usd) if usd else "", style=SOFT)
        out.append(fit(left, width - 8) + fit(amount, 8, "right"))

    def draw(n: Node, edge: str, stem: str) -> None:
        color = provider_color(n.provider)
        row = Text(edge, style=MUTED)
        row.append("● " if n.busy else "○ ", style=color)
        row.append(_name(n.provider), style=f"bold {color}")
        row.append(f"  {n.place}", style=SOFT)
        if n.threads > 1:
            row.append(f"  {n.threads} threads", style=MUTED)
        add(row, n.usd)
        many, single = _alike(n.calls)
        last = len(many) + len(single) + bool(n.subagents) - 1
        for i, group in enumerate(many):
            shade = provider_color(group[0].provider)
            working = sum(c.busy for c in group)
            row = Text(stem + ("└─▶ " if i == last else "├─▶ "), style=MUTED)
            row.append("● " if working else "○ ", style=shade)
            row.append(f"{_name(group[0].provider)} ×{len(group)}", style=f"bold {shade}")
            row.append(f"  {working} working" if working else "  idle", style=SOFT)
            add(row, sum(c.usd for c in group))
        for i, child in enumerate(single, len(many)):
            draw(child, stem + ("└─▶ " if i == last else "├─▶ "), stem + ("    " if i == last else "│   "))
        if n.subagents:
            row = Text(stem + "└─▶ ", style=MUTED)
            row.append(f"● {n.subagents} subagent{'s' if n.subagents > 1 else ''}", style=color)
            add(row, n.subagents_usd)

    for root in roots:
        draw(root, "", "")
    return out


def running_lines(running: Running | None, width: int, height: int) -> list[Text]:
    """The tree and, beside it on a wide panel or else under it, the graph of calls."""
    if running is None:
        return [Text("Collecting…", style=MUTED)]
    if not (running.calls or running.own):
        return _work_lines(running, width, height)
    if width >= SIDE_BY_SIDE:
        right = min(GRAPH_MAX, width * 55 // 100)
        left = width - right - 3
        tree = _work_lines(running, left, height)
        graph = graph_lines(running.calls, running.own, running.live, right, min(height, GRAPH_ROWS))
        blank = Text("")
        return [
            fit(tree[i] if i < len(tree) else blank, left)
            + Text(" │ ", style=LINE)
            + (graph[i] if i < len(graph) else blank)
            for i in range(max(len(tree), len(graph)))
        ]
    tree = _work_lines(running, width, height)
    spare = height - len(tree) - 1
    if spare >= MIN_HEIGHT:
        return [
            *tree,
            Text(""),
            *graph_lines(running.calls, running.own, running.live, width, min(spare, GRAPH_ROWS)),
        ]
    if height >= 2 * MIN_HEIGHT and width >= MIN_WIDTH:  # too little for both in full: the tree gives way
        graph = graph_lines(running.calls, running.own, running.live, width, MIN_HEIGHT)
        return [*_work_lines(running, width, height - len(graph)), *graph]
    if spare >= 0:
        return [*tree, *graph_lines(running.calls, running.own, running.live, width, 1)]
    return tree


def _work_lines(running: Running, width: int, height: int) -> list[Text]:
    """The trees at work, then how many sessions are open but idle."""
    idle = []
    if running.idle:
        idle = [Text("○ idle  " + " · ".join(f"{_name(p)} {n}" for p, n in running.idle), style=MUTED)]
    tree = tree_lines(running.roots, width)
    if not tree and not idle:
        tree = [Text("No agent is running", style=MUTED)]
    room = height - len(idle)
    if len(tree) > room:
        tree = tree[: max(0, room - 1)] + [Text(f"+{len(tree) - max(0, room - 1)} more", style=MUTED)]
    return [fit(line, width) for line in (*tree, *idle)][:height]


def only(running: Running | None, provider: str) -> Running | None:
    """The part a provider filter leaves: trees and calls that involve it."""
    if running is None or provider == "all":
        return running
    return Running(
        tuple(r for r in running.roots if provider in r.providers()),
        tuple(i for i in running.idle if i[0] == provider),
        tuple(c for c in running.calls if provider in c[:2]),
        tuple(c for c in running.own if c[0] == provider),
        running.live,
        tuple(o for o in running.open if o[0] == provider),
        tuple(u for u in running.unknown if u[0] == provider),
    )


def footnote(running: Running | None, graph: bool) -> str:
    """The panel's lower border: calls that no line of the graph shows, and what the amounts mean."""
    if running is None:
        return ""
    unknown = sum(n for _, n in running.unknown) if graph else 0
    parts = [f"{unknown} more call{'s' * (unknown != 1)}, caller unknown"] if unknown else []
    if any(r.total for r in running.roots):
        parts.append("$ in the last 15 min")
    return f" {' · '.join(parts)} " if parts else ""


class RunningPanel(Widget):
    DEFAULT_CSS = f"""
    RunningPanel {{ padding: 0 1; background: {PANEL}; border: round {LINE};
                    border-title-color: {FG}; border-title-style: bold; border-subtitle-color: {MUTED}; }}
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.border_title = " Running now "

    def lines(self, width: int, height: int) -> list[Text]:
        app = self.app
        providers = [s.provider for s in app.visible_states()]
        ins = app.pulse.insights if app.pulse is not None else None
        misbilled = ins.misbilled if ins is not None else {}
        rows = attention(
            {p: misbilled[p] for p in providers if misbilled.get(p) is not None},
            {p: app.stale[p] for p in providers if app.stale.get(p) is not None},
            width,
        )[: max(0, height - 1)]
        running = only(app.agents, app.filter)
        if running is not None and app.running_mode != "graph":
            running = replace(running, calls=(), own=())
        return rows + running_lines(running, width, height - len(rows))

    def render(self):
        running = only(self.app.agents, self.app.filter)
        if running is not None and running.total:
            self.border_title = f" Running now · {running.working} of {running.total} working "
        else:
            self.border_title = " Running now "
        self.border_subtitle = footnote(running, self.app.running_mode == "graph")
        return join_lines(
            self.lines(max(20, self.content_size.width or 40), max(1, self.content_size.height))
        )
