"""The Running now panel: the agents at work, drawn as a call tree, and who calls whom over the week.

The cards say how full each account is and Pulse what the month was worth; this is the only place that shows the
sessions themselves. Sessions that are open but idle are counted, not listed."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.app import ComposeResult
from textual.geometry import Region
from textual.strip import Strip
from textual.widget import Widget

from ..domain.running import Node, Running, arrived
from .call_graph import MIN_HEIGHT, MIN_WIDTH, TITLE, Motion, graph_lines, mix
from .cards import join_lines
from .pulse_view import _wrap_alert
from .text import fit, money, provider_color
from .theme import FG, LINE, MUTED, OK, PANEL, SOFT, WARN

SIDE_BY_SIDE = 100  # from this width the graph stands beside the tree
GRAPH_MAX, GRAPH_ROWS = 66, 11
# Movement. A wave runs along every line now and then, and all the time while such a call runs.
FPS, FLOW_DOTS_S = 10, 30
BEAT_S, BEAT_DOTS_S, BEAT_LASTS_S = 10, 55, 3.0
CLIMB_S, GLOW_S = 1.4, 4.0  # how long the number climbs, and how long a line with a new call stays lit
RECORD = "#ffd75e"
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


DIGITS = {  # three rows each
    "0": ("┏━┓", "┃ ┃", "┗━┛"),
    "1": ("╺┓ ", " ┃ ", "╺┻╸"),
    "2": ("╺━┓", "┏━┛", "┗━╸"),
    "3": ("╺━┓", "╺━┫", "╺━┛"),
    "4": ("╻ ╻", "┗━┫", "  ╹"),
    "5": ("┏━╸", "┗━┓", "╺━┛"),
    "6": ("┏━╸", "┣━┓", "┗━┛"),
    "7": ("╺━┓", "  ┃", "  ╹"),
    "8": ("┏━┓", "┣━┫", "┗━┛"),
    "9": ("┏━┓", "┗━┫", "╺━┛"),
    ",": (" ", " ", ","),
}


def score_lines(running: Running, width: int, shown: int | None = None, glow: float = 0.0) -> list[Text]:
    """All calls of the week in large digits, and beside them today and the best day. `shown` is the number on its
    way up, `glow` (1 to 0) how fresh the last call is."""
    t = running.tally
    number = f"{running.made if shown is None else shown:,}"
    style = f"bold {mix(FG, OK, glow)}"
    out = [Text().append(" ".join(DIGITS[c][row] for c in number) + "  ", style) for row in range(3)]
    out[0].append("calls in 7 days", style=SOFT)
    if t.today:
        out[1].append(f"+{t.today:,} today", style=f"bold {OK}")
    if t.today > t.best > 0:
        out[2].append("BEST DAY THIS WEEK", style=f"bold {RECORD}")
    elif t.best:
        out[2].append(f"best day {t.best:,} · {datetime.fromtimestamp(t.best_day):%m/%d}", style=MUTED)
    return out if all(line.cell_len <= width for line in out) else []


@dataclass(frozen=True)
class Spot:
    """Where a moving part of the panel stands."""

    x: int
    y: int
    width: int
    height: int
    title: str = TITLE


def _picture(running: Running, spot: Spot, motion: Motion | None = None) -> list[Text]:
    recent = running.tally.recent
    return graph_lines(
        running.calls, running.own, running.live, spot.width, spot.height, recent, spot.title, motion
    )


def running_parts(
    running: Running | None, width: int, height: int
) -> tuple[list[Text], Spot | None, Spot | None]:
    """The tree and, beside it on a wide panel or else under it, the graph of calls; and where the graph and the
    large number stand in it, when they are there and can move."""
    if running is None:
        return [Text("Collecting…", style=MUTED)], None, None
    if not (running.calls or running.own):
        return _work_lines(running, width, height), None, None
    if width >= SIDE_BY_SIDE:
        right = min(GRAPH_MAX, width * 55 // 100)
        left = width - right - 3
        spot = Spot(left + 3, 0, right, min(height, GRAPH_ROWS))
        picture, tree, score = _picture(running, spot), _work_lines(running, left, height), None
        number = score_lines(running, left)
        room = max(len(picture), len(tree)) if len(picture) > 1 else 0
        if number and len(tree) + 1 + len(number) <= room:  # at the foot, where the tree leaves space
            score = Spot(0, room - len(number), left, len(number))
            tree += [Text("")] * (score.y - len(tree)) + number
        blank = Text("")
        rows = [
            fit(tree[i] if i < len(tree) else blank, left)
            + Text(" │ ", style=LINE)
            + (picture[i] if i < len(picture) else blank)
            for i in range(max(len(tree), len(picture)))
        ]
        return rows, spot if len(picture) > 1 else None, score
    title = f"{running.made:,} calls · 7 days"
    tree = _work_lines(running, width, height)
    spare = height - len(tree) - 1
    if spare >= MIN_HEIGHT:
        tree.append(Text(""))
        spot = Spot(0, len(tree), width, min(spare, GRAPH_ROWS), title)
    elif height >= 2 * MIN_HEIGHT and width >= MIN_WIDTH:  # too little for both in full: the tree gives way
        tree = _work_lines(running, width, height - MIN_HEIGHT)
        spot = Spot(0, len(tree), width, MIN_HEIGHT, title)
    elif spare >= 0:
        spot = Spot(0, len(tree), width, 1)
    else:
        return tree, None, None
    picture = _picture(running, spot)
    return [*tree, *picture], spot if len(picture) > 1 else None, None


def running_lines(running: Running | None, width: int, height: int) -> list[Text]:
    return running_parts(running, width, height)[0]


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
        replace(running.tally, today=0, best=0),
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


@lru_cache(maxsize=1024)
def _style(style: str) -> Style:
    return Style.parse(f"{style} on {PANEL}")


class Moving(Widget):
    """A part of the panel that moves. It lies over the same part at rest, and repaints only what changed."""

    DEFAULT_CSS = f"Moving {{ position: absolute; display: none; background: {PANEL}; }}"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.rows: list[list[Segment]] = []
        self.spot: Spot | None = None

    def paint(self, lines: list[Text], spot: Spot, down: int) -> None:
        """Show `lines`, which are as large as `spot`, `down` rows below it."""
        rows = [self._segments(line, spot.width) for line in lines]
        spot = replace(spot, y=spot.y + down, title="")
        before, self.rows = self.rows, rows
        if spot != self.spot or not self.display:
            self.spot = spot
            self.styles.offset = (spot.x, spot.y)
            self.styles.width, self.styles.height = spot.width, spot.height
            self.display = True
            self.refresh()
        elif changed := [
            Region(0, y, spot.width, 1) for y, row in enumerate(rows) if row != before[y : y + 1][0]
        ]:
            self.refresh(*changed)

    def rest(self) -> None:
        if self.display:
            self.display = False

    @staticmethod
    def _segments(line: Text, width: int) -> list[Segment]:
        out, at, plain = [], 0, line.plain
        for start, end, style in line.spans:  # pieces put one after the other, so they never overlap
            if start > at:
                out.append(Segment(plain[at:start], _style("")))
            out.append(Segment(plain[start:end], _style(str(style))))
            at = end
        rest = plain[at:] + " " * (width - line.cell_len)
        return [*out, Segment(rest, _style(""))] if rest else out

    def render_line(self, y: int) -> Strip:
        return Strip(self.rows[y]) if y < len(self.rows) else Strip.blank(self.size.width, _style(""))


class RunningPanel(Widget):
    DEFAULT_CSS = f"""
    RunningPanel {{ padding: 0 1; background: {PANEL}; border: round {LINE};
                    border-title-color: {FG}; border-title-style: bold; border-subtitle-color: {MUTED}; }}
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.border_title = " Running now "
        self._seen: Running | None = None  # what the number on the panel stands for
        self._from, self._since = 0, 0.0  # the number before the last calls came, and when that was
        self._new: dict[tuple[str, str], tuple[int, float]] = {}  # line → (calls that came, when)
        self._beat = float("-inf")  # when the last wave set out
        self._frames = self._beats = None
        self._standing = (
            None,
            0,
            None,
            None,
        )  # as last drawn: the counts, rows above, places of graph and number

    def compose(self) -> ComposeResult:
        yield Moving(id="waves")
        yield Moving(id="score")

    def on_mount(self):
        self._frames = self.set_interval(1 / FPS, self.step, pause=True)
        self._beats = self.set_interval(BEAT_S, self.beat)

    @property
    def moves(self) -> bool:
        """Whether there is a graph in sight, and the user wants motion at all (TEXTUAL_ANIMATIONS=none)."""
        app = self.app
        return (
            app.animation_level != "none"
            and app.running_mode == "graph"
            and self.display
            and self.is_attached
            and self.screen.is_active
            and app.agents is not None
        )

    def follow(self, running: Running | None) -> None:
        """New counts: let the number climb and light up the lines that got a call."""
        now, new = time.monotonic(), arrived(self._seen, running)
        if new and self.moves:
            self._from, self._since = self._climbed(now), now
            self._new = {k: v for k, v in self._new.items() if now - v[1] < GLOW_S}
            self._new.update({pair: (n, now) for pair, n in new.items()})
        self._seen = running
        if self.moves and (new or running.live) and self._frames is not None:
            self._frames.resume()

    def beat(self) -> None:
        if self.moves:
            self._beat = time.monotonic()
            self._frames.resume()

    def step(self) -> None:
        """One frame. The panel under it stays as it is."""
        waves, score = self.query_one("#waves", Moving), self.query_one("#score", Moving)
        frame = self._frame()
        if not frame:
            waves.rest()
            score.rest()
            self._frames.pause()
            return
        motion, shown, glow = frame
        running, down, graph, number = self._standing
        if graph is None:
            waves.rest()
        else:
            if motion.new and graph.title != TITLE:
                graph = replace(graph, title=graph.title.replace(f"{running.made:,}", f"{shown:,}", 1))
            waves.paint(_picture(running, graph, motion), graph, down)
        if number is None or not glow:
            score.rest()
        else:
            score.paint(score_lines(running, number.width, shown, glow), number, down)

    def _climbed(self, now: float) -> int:
        """The number as it stands on its way from the old count to the new one: fast first, then slower."""
        made = self._seen.made if self._seen is not None else 0
        part = min(1.0, (now - self._since) / CLIMB_S)
        return round(made - max(0, made - self._from) * (1 - part) ** 3) if self._since else made

    def _frame(self) -> tuple[Motion, int, float] | None:
        """The movement, the number and its glow at this moment; None at rest."""
        now = time.monotonic()
        if self._seen is None or not self.moves:
            return None
        new = {pair: (n, 1 - (now - at) / GLOW_S) for pair, (n, at) in self._new.items() if now - at < GLOW_S}
        beat = (now - self._beat) * BEAT_DOTS_S if now - self._beat < BEAT_LASTS_S else None
        live = frozenset(pair for pair in self._seen.live if pair[0] != pair[1])  # the others have no line
        if not new and beat is None and not live:
            return None
        glow = max((left for _, left in new.values()), default=0.0)
        shown = self._climbed(now) if self.app.filter == "all" else only(self._seen, self.app.filter).made
        return Motion(now * FLOW_DOTS_S, live, new, beat), shown, glow

    @property
    def _room(self) -> tuple[int, int]:
        return max(20, self.content_size.width or 40), max(1, self.content_size.height)

    def _rows(self, width: int, height: int) -> list[Text]:
        """What needs attention, above the tree."""
        app = self.app
        providers = [s.provider for s in app.visible_states()]
        ins = app.pulse.insights if app.pulse is not None else None
        misbilled = ins.misbilled if ins is not None else {}
        return attention(
            {p: misbilled[p] for p in providers if misbilled.get(p) is not None},
            {p: app.stale[p] for p in providers if app.stale.get(p) is not None},
            width,
        )[: max(0, height - 1)]

    def lines(self, width: int, height: int) -> list[Text]:
        return self._laid_out(width, height)[0]

    def _laid_out(self, width: int, height: int):
        """The panel at rest, and what a frame needs to know of it."""
        rows, running = self._rows(width, height), only(self.app.agents, self.app.filter)
        if running is not None and self.app.running_mode != "graph":
            running = replace(running, calls=(), own=())
        lines, graph, number = running_parts(running, width, height - len(rows))
        return rows + lines, (running, len(rows), graph, number)

    def render(self):
        running = only(self.app.agents, self.app.filter)
        if running is not None and running.total:
            self.border_title = f" Running now · {running.working} of {running.total} working "
        else:
            self.border_title = " Running now "
        self.border_subtitle = footnote(running, self.app.running_mode == "graph")
        lines, self._standing = self._laid_out(*self._room)
        return join_lines(lines)
