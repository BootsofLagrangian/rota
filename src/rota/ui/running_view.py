"""The Running now panel: the agents at work, drawn as a call tree, and who calls whom over the week.

The cards say how full each account is and Pulse what the month was worth; this is the only place that shows the
sessions themselves. Sessions that are open but idle are counted, not listed."""

from __future__ import annotations

from collections import defaultdict

from rich.text import Text
from textual.widget import Widget

from ..domain.running import Node, Running
from .cards import join_lines
from .pulse_view import _wrap_alert
from .text import fit, money, provider_color
from .theme import FG, LINE, MUTED, PANEL, SOFT, WARN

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
        last = len(n.calls) + bool(n.subagents) - 1
        for i, child in enumerate(n.calls):
            draw(child, stem + ("└─▶ " if i == last else "├─▶ "), stem + ("    " if i == last else "│   "))
        if n.subagents:
            row = Text(stem + "└─▶ ", style=MUTED)
            row.append(f"● {n.subagents} subagent{'s' if n.subagents > 1 else ''}", style=color)
            add(row, n.subagents_usd)

    for root in roots:
        draw(root, "", "")
    return out


def call_lines(calls, width: int, height: int) -> list[Text]:
    """Who called whom in the last seven days: one edge per pair with its count, or one line when rows are short."""
    if not calls or height < 1:
        return []
    by_caller = defaultdict(list)
    for caller, callee, n in calls:
        by_caller[caller].append((n, callee))
    groups = sorted(by_caller.items(), key=lambda g: -sum(n for n, _ in g[1]))
    if len(calls) + 1 > height:
        row = Text("Calls · 7 days  ", style=MUTED)
        for i, (n, caller, callee) in enumerate(sorted(((n, a, b) for a, b, n in calls), reverse=True)):
            row.append(" · " if i else "", style=MUTED)
            row.append(_name(caller), style=provider_color(caller))
            row.append(" → ", style=MUTED)
            row.append(_name(callee), style=provider_color(callee))
            row.append(f" {n}", style=FG)
        return [fit(row, width)]
    lines = [Text("Calls · 7 days", style=f"bold {FG}")]
    digits = max(len(str(n)) for _, _, n in calls)
    pad = max(len(_name(c)) for c in by_caller)
    for caller, edges in groups:
        edges.sort(reverse=True)
        for i, (n, callee) in enumerate(edges):
            row = fit(Text(_name(caller) if i == 0 else "", style=provider_color(caller)), pad)
            fork = "─" if len(edges) == 1 else "┬" if i == 0 else "└" if i == len(edges) - 1 else "├"
            row.append(f" {'─' if i == 0 else ' '}{fork}─ ", style=MUTED)
            row.append(f"{n:>{digits}}", style=FG)
            row.append(" ─▶ ", style=MUTED)
            row.append(_name(callee), style=provider_color(callee))
            lines.append(fit(row, width))
    return lines


def running_lines(running: Running | None, width: int, height: int) -> list[Text]:
    if running is None:
        return [Text("Collecting…", style=MUTED)]
    idle = []
    if running.idle:
        idle = [Text("○ idle  " + " · ".join(f"{_name(p)} {n}" for p, n in running.idle), style=MUTED)]
    tree = tree_lines(running.roots, width)
    if not tree and not idle:
        tree = [Text("No agent is running", style=MUTED)]
    # The tree matters most, then the idle count, then the calls: their one-line form, or edges if rows allow.
    room = height - len(idle)
    if len(tree) > room:
        tree = tree[: max(0, room - 1)] + [Text(f"+{len(tree) - max(0, room - 1)} more", style=MUTED)]
    lines = [fit(line, width) for line in (*tree, *idle)][:height]
    left = height - len(lines)
    calls = call_lines(running.calls, width, left - 1 if left - 1 > len(running.calls) else min(left, 1))
    if len(calls) > 1:
        lines.append(Text(""))
    return lines + calls


def only(running: Running | None, provider: str) -> Running | None:
    """The part a provider filter leaves: trees and calls that involve it."""
    if running is None or provider == "all":
        return running
    return Running(
        tuple(r for r in running.roots if provider in r.providers()),
        tuple(i for i in running.idle if i[0] == provider),
        tuple(c for c in running.calls if provider in c[:2]),
        tuple(o for o in running.open if o[0] == provider),
    )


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
        return rows + running_lines(only(app.agents, app.filter), width, height - len(rows))

    def render(self):
        running = only(self.app.agents, self.app.filter)
        if running is not None and running.total:
            self.border_title = f" Running now · {running.working} of {running.total} working "
            self.border_subtitle = " $ in the last 15 min " if any(r.total for r in running.roots) else ""
        else:
            self.border_title, self.border_subtitle = " Running now ", ""
        return join_lines(
            self.lines(max(20, self.content_size.width or 40), max(1, self.content_size.height))
        )
