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


def _in_place(number: int, final: str) -> str:
    """A number on its way to `final`, as wide as that: nothing beside it moves when a digit is added."""
    return f"{number:,}".rjust(len(final))


def score_lines(running: Running, width: int, shown: int | None = None, glow: float = 0.0) -> list[Text]:
    """All calls of the week in large digits, and beside them today and the best day. `shown` is the number on its
    way up, `glow` (1 to 0) how fresh the last call is."""
    t = running.tally
    final = f"{running.made:,}"
    number = final if shown is None else _in_place(shown, final)
    glyphs = [DIGITS[c] if c != " " else (" " * len(DIGITS[f][0]),) * 3 for c, f in zip(number, final)]
    style = f"bold {mix(FG, OK, glow)}"
    out = [Text().append(" ".join(glyph[row] for glyph in glyphs) + "  ", style) for row in range(3)]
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
        room = max(len(picture), len(tree) + 1 + len(number))
        if number and len(picture) > 1 and room <= height:  # at the foot of the tree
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
        drawn = len(
            _picture(running, Spot(0, 0, width, MIN_HEIGHT, title))
        )  # one row when a line says it all
        tree = _work_lines(running, width, height - drawn)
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
def _style(*styles: str) -> Style:
    return Style.combine([Style.parse(style) for style in styles if style] + [Style(bgcolor=PANEL)])


def _strip(line: Text, width: int) -> Strip:
    """A row of the panel, filled up to `width`."""
    out, plain, base, spans = [], line.plain, str(line.style), line.spans
    if all(a.end <= b.start for a, b in zip(spans, spans[1:])):  # pieces put one after the other: every frame
        at = 0
        for start, end, style in spans:
            if start > at:
                out.append(Segment(plain[at:start], _style(base)))
            out.append(Segment(plain[start:end], _style(base, str(style))))
            at = end
        out.append(Segment(plain[at:], _style(base)))
    else:
        edges = sorted({0, len(plain), *(x for span in spans for x in span[:2] if 0 <= x <= len(plain))})
        for start, end in zip(edges, edges[1:]):
            over = [str(span.style) for span in spans if span.start <= start < span.end]
            out.append(Segment(plain[start:end], _style(base, *over)))
    out.append(Segment(" " * (width - line.cell_len), _style("")))
    return Strip([piece for piece in out if piece.text], max(width, line.cell_len))


class RunningPanel(Widget):
    DEFAULT_CSS = f"""
    RunningPanel {{ padding: 0 1; background: {PANEL}; border: round {LINE};
                    border-title-color: {FG}; border-title-style: bold; border-subtitle-color: {MUTED}; }}
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.border_title = " Running now "
        self._known: set[str] | None = (
            None  # ids of the calls that were announced; None before the first look
        )
        self._before: Running | None = None  # the counts before the last calls came,
        self._since = float("-inf")  # and when that was
        self._new: dict[tuple[str, str], tuple[int, float]] = {}  # line → (calls that came, when)
        self._beat = float("-inf")  # when the last wave set out
        self._frames = None
        self._still: list[Strip] | None = None  # the rows at rest; None when they have to be drawn again
        self._drawn_for: tuple[int, int] = (0, 0)
        self._drawn: tuple[Running | None, str] = (
            None,
            "all",
        )  # the counts in them, and the filter they passed
        self._graph: Spot | None = None  # where in them the graph and the number stand
        self._number: Spot | None = None
        self._rows_now: list[Strip] = []  # the rows of this moment

    def on_mount(self):
        self._frames = self.set_interval(1 / FPS, self.step, pause=True)
        self.set_interval(1, self.wake)

    # ── movement ──
    @property
    def moves(self) -> bool:
        """Whether there is a graph in sight, and the user wants motion at all (TEXTUAL_ANIMATIONS=none)."""
        return (
            self._graph is not None
            and self.app.animation_level != "none"
            and self.is_attached
            and self.screen.is_active
            and self.is_on_screen
            and self.text_selection is None
        )

    def follow(self, running: Running | None) -> None:
        """New counts: let the number climb and light up the lines that got a call."""
        new, now = arrived(self._known, running) if self._known is not None else {}, time.monotonic()
        if running is not None:
            self._known = {*(self._known or ()), *(key for key, _ in running.tally.fresh)}
        if new:
            self._new = {k: v for k, v in self._new.items() if now - v[1] < GLOW_S}
            self._new.update({pair: (n, now) for pair, n in new.items()})
            self._before, self._since = self.app.agents_before, now
        self.wake()

    def wake(self) -> None:
        """Let the clock run when there is something to show. Looked at once a second, so that the movement is
        back soon after a dialog, another view or a selection."""
        now = time.monotonic()
        if self._frames is None or not self.moves:
            return
        if now - self._beat >= BEAT_S:
            self._beat = now
        if self._frame() is not None:
            self._frames.resume()

    def _frame(self) -> tuple[Motion, int, float] | None:
        """The movement, the number and its glow at this moment; None at rest."""
        now, (running, shown) = time.monotonic(), self._drawn  # not the app's: those may be ahead of the rows
        if running is None or not self.moves:
            return None

        def seen(pair) -> bool:
            return shown == "all" or shown in pair

        new = {
            pair: (n, 1 - (now - at) / GLOW_S)
            for pair, (n, at) in self._new.items()
            if now - at < GLOW_S and seen(pair)
        }
        beat = (now - self._beat) * BEAT_DOTS_S if running.calls and now - self._beat < BEAT_LASTS_S else None
        live = frozenset(pair for pair in running.live if pair[0] != pair[1] and seen(pair))
        if not new and beat is None and not live:
            return None
        number = running.made
        if new and self._before is not None:  # on its way from the old number: fast first, then slower
            left = max(0.0, 1 - (now - self._since) / CLIMB_S)
            number -= round(max(0, number - only(self._before, shown).made) * left**3)
        return (
            Motion(now * FLOW_DOTS_S, live, new, beat),
            number,
            max((v for _, v in new.values()), default=0.0),
        )

    def step(self) -> None:
        """One frame: repaint the rows that changed. At rest the clock stops."""
        frame = self._frame()
        if frame is None:
            self._frames.pause()
        if self._still is None or self._drawn_for != self._room:
            return  # about to be drawn anyway
        before, self._rows_now = self._rows_now, self._moment(frame)
        changed = [y for y, (a, b) in enumerate(zip(before, self._rows_now)) if a != b]
        spots = [spot for spot in (self._graph, self._number) if spot is not None]
        if changed:
            self.refresh(
                *(Region(s.x, y, s.width, 1) for s in spots for y in changed if s.y <= y < s.y + s.height)
            )

    def _moment(self, frame) -> list[Strip]:
        """The rows at rest, with the graph and the number as they are in this frame."""
        rows, width = list(self._still), self._drawn_for[0]
        if frame is None:
            return rows
        (motion, number, glow), (running, _) = frame, self._drawn

        def put(lines: list[Text], spot: Spot) -> None:
            for y, line in enumerate(lines, spot.y):
                left, right = rows[y].crop(0, spot.x), rows[y].crop(spot.x + spot.width, width)
                # The offsets say to a mouse selection which character it is on. That is not the cell: a directory
                # name can have characters two cells wide.
                moving = _strip(line, spot.width).apply_offsets(len(left.text), y)
                rows[y] = Strip.join([left, moving, right])

        graph = self._graph
        final = f"{running.made:,}"
        if graph.title != TITLE:
            graph = replace(graph, title=graph.title.replace(final, _in_place(number, final), 1))
        put(_picture(running, graph, motion), graph)
        if self._number is not None and glow:
            put(score_lines(running, self._number.width, number, glow), self._number)
        return rows

    # ── the panel ──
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

    def _laid_out(self, width: int, height: int) -> tuple[list[Text], Spot | None, Spot | None]:
        """The panel at rest, and where the graph and the number stand in it."""
        rows, running = self._rows(width, height), only(self.app.agents, self.app.filter)
        if running is not None and self.app.running_mode != "graph":
            running = replace(running, calls=(), own=())
        lines, *spots = running_parts(running, width, height - len(rows))
        graph, number = (spot and replace(spot, y=spot.y + len(rows)) for spot in spots)
        return rows + lines, graph, number

    def render(self):
        """The panel at rest: for a selection of its text. What is on the screen comes from `render_line`."""
        return join_lines(self.lines(*self._room))

    def _titles(self) -> None:
        running = only(self.app.agents, self.app.filter)
        at_work = (
            f"· {running.working} of {running.total} working "
            if running is not None and running.total
            else ""
        )
        title, foot = f" Running now {at_work}", footnote(running, self.app.running_mode == "graph")
        if title != self.border_title:
            self.border_title = title
        if foot != self.border_subtitle:
            self.border_subtitle = foot

    def refresh(self, *regions, **kwargs):
        if not regions and self.is_attached:
            self._still = None
            self._titles()
        return super().refresh(*regions, **kwargs)

    def render_line(self, y: int) -> Strip:
        """Rest and movement are drawn here together, from the state of this moment, so that they always agree."""
        if self.text_selection is not None:
            return super().render_line(y)
        if self._still is None or self._drawn_for != self._room:
            self._drawn_for = width, height = self._room
            self._drawn = only(self.app.agents, self.app.filter), self.app.filter
            lines, self._graph, self._number = self._laid_out(width, height)
            rows = [*lines[:height], *[Text("")] * (height - len(lines))]
            self._still = [_strip(line, width).apply_offsets(0, y) for y, line in enumerate(rows)]
            self._rows_now = self._moment(self._frame())
        if y >= len(self._rows_now):
            return Strip.blank(self._drawn_for[0], _style(""))
        return self._rows_now[y]
