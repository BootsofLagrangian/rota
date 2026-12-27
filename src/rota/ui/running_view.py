"""The Running now panel: the agents at work, drawn as a call tree, and who calls whom over the week.

The cards say how full each account is and Pulse what the month was worth; this is the only place that shows the
sessions themselves. Sessions that are open but idle are counted, not listed."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.geometry import Region
from textual.strip import Strip
from textual.widget import Widget

from ..domain.running import Node, Running, arrived
from .call_graph import MAX_ROWS, MIN_HEIGHT, Motion, graph_lines, graph_room, mix
from .cards import join_lines
from .pulse_view import _wrap_alert
from .text import fit, money, provider_color
from .theme import FG, LINE, MUTED, OK, PANEL, SOFT, WARN

GRAPH_MAX = 150  # cells across
SCORE_ROWS = 9  # rows from which the large number stands in the graph
NAME_W = 14  # cells for the name of a device
LABEL, TITLE_CALLS = "calls in 7 days", "calls · 7 days"  # under the large number, or behind it in the title
# Movement. A wave runs along every line now and then, and all the time while such a call runs.
FPS, FLOW_DOTS_S = 8, 30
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


def score_lines(running: Running, shown: int | None = None, glow: float = 0.0) -> list[Text]:
    """All calls of the week in large digits. `shown` is the number on its way up, `glow` (1 to 0) how fresh the
    last call is."""
    final = f"{running.made:,}"
    number = final if shown is None else _in_place(shown, final)
    glyphs = [DIGITS[c] if c != " " else (" " * len(DIGITS[f][0]),) * 3 for c, f in zip(number, final)]
    style = f"bold {mix(FG, OK, glow)}"
    out = [Text().append(" ".join(glyph[row] for glyph in glyphs), style) for row in range(3)]
    width = max(out[0].cell_len, len(LABEL))
    return [fit(line, width) for line in (*out, Text().append(LABEL, SOFT))]


def day_lines(running: Running) -> list[Text]:
    """Today, and what it is up against."""
    t, out = running.tally, []
    if t.today:
        out.append(Text().append(f"+{t.today:,} today", f"bold {OK}"))
    if t.today > t.best > 0:
        out.append(Text().append("BEST DAY THIS WEEK", f"bold {RECORD}"))
    elif t.best:
        out.append(Text().append(f"best day {t.best:,} · {datetime.fromtimestamp(t.best_day):%m/%d}", MUTED))
    width = max((line.cell_len for line in out), default=0)
    return [fit(line, width) for line in out]


@dataclass(frozen=True)
class Spot:
    """Where the graph stands in the panel."""

    x: int
    y: int
    width: int
    height: int
    title: str = "Calls"


def _picture(
    running: Running, spot: Spot, motion: Motion | None = None, shown: int | None = None, glow: float = 0.0
) -> list[Text]:
    """The graph, with the week's calls and those of today between its lines where they leave room."""
    what = (
        running.calls,
        running.own,
        running.live,
        spot.width,
        spot.height,
        running.tally.recent,
        spot.title,
    )
    rows = list(graph_lines(*what, motion=motion))
    if len(rows) < SCORE_ROWS:
        return rows

    def put(block: list[Text], left: bool) -> bool:
        place = graph_room(*what, (block[0].cell_len, len(block)), left)
        for y, line in enumerate(block, place[1] if place else 0):
            if place:
                rows[y] = rows[y][: place[0]] + line + rows[y][place[0] + line.cell_len :]
        return place is not None

    # Without room for the number it stands in the title. The best day gives way first.
    if put(score_lines(running, shown, glow), True) and (days := day_lines(running)):
        put(days, False) or put(days[:1], False)
    return rows


def _who(open_agents, spent_by: dict[str, float], width: int) -> list[Text]:
    """By CLI how many agents work and what was spent, then how many are only open: one row, or two. Without room for
    all of it, who works comes first, and the money of all together after it."""
    counts = {provider: (working, open_) for provider, working, open_ in open_agents}
    order = sorted({*counts, *spent_by}, key=lambda p: (-spent_by.get(p, 0), -counts.get(p, (0, 0))[0], p))
    total = sum(spent_by.values())

    def entry(row: Text, provider: str, amount: float) -> None:
        color, (working, open_) = provider_color(provider), counts.get(provider, (0, 0))
        row.append("  " if row.plain else "")
        row.append("● " if working else "○ ", color).append(_name(provider), f"bold {color}")
        if working or open_:
            row.append(f" {working or open_}", SOFT)
        if amount:
            row.append(f" {money(amount)}", MUTED)

    work = Text()
    for provider in order:
        if counts.get(provider, (0, 0))[0] or spent_by.get(provider):
            entry(work, provider, spent_by.get(provider, 0))
    if work.cell_len > width:
        work = Text()
        for provider in sorted(order, key=lambda p: -counts.get(p, (0, 0))[0]):
            if counts.get(provider, (0, 0))[0]:
                entry(work, provider, 0)
        if total:
            spent = Text("  " if work.plain else "○ ", MUTED).append(f"{money(total)} spent", MUTED)
            if work.cell_len + spent.cell_len <= width or not work.plain:
                work += spent
    idle = Text()
    for provider in order:
        working, open_ = counts.get(provider, (0, 0))
        if quiet := open_ - working:
            idle.append(" · " if idle.plain else "○ idle  ", MUTED).append(
                f"{_name(provider)} {quiet}", MUTED
            )
    rows = [row for row in (work, idle) if row.plain]
    if len(rows) == 2 and work.cell_len + 4 + idle.cell_len <= width:
        rows = [fit(work, width - idle.cell_len) + idle]
    return rows


def summary_lines(running: Running, width: int) -> list[Text]:
    """Who works: one row or two, or one for each device."""
    if not running.parts:
        rows = _who(running.open, dict(running.spent), width)
        return [fit(row, width) for row in rows] or [Text("No agent is running", style=MUTED)]
    names = [fit(Text(part.name), min(NAME_W, cell_len(part.name))).plain for part in running.parts]
    out, name_w = [], max(cell_len(name) for name in names)
    made_w = max(len(f"{part.made:,}") for part in running.parts)
    for name, part in zip(names, running.parts):
        head = Text().append(f"{name:<{name_w}}  ", SOFT).append(f"{part.made:>{made_w},}", f"bold {FG}")
        head.append(" calls  ", MUTED)
        rows = _who(part.open, dict(part.spent), width - head.cell_len)
        row = rows[0] if rows else Text().append(part.note or "quiet", WARN if part.note else MUTED)
        out.append(fit(head + row, width))
    return out


def _length(row: Text) -> int:
    return cell_len(row.plain.rstrip())


def _words(rows: list[Text]) -> list[str]:
    return " ".join(row.plain for row in rows).split()


def _fold(running: Running, rows: list[Text], height: int) -> list[Text]:
    """The rows of the devices in fewer rows: the last one stands for those that have none."""
    if len(rows) <= height:
        return rows
    rest = running.parts[height - 1 :]
    text = f"+{len(rest)} devices" if height > 1 else f"{len(rest)} devices"
    row = Text().append(f"{text}  ", SOFT).append(f"{sum(part.made for part in rest):,}", f"bold {FG}")
    working = sum(at_work for part in rest for _, at_work, _ in part.open)
    row.append(f" calls  {working} working" if working else " calls", MUTED)
    return [*rows[: height - 1], fit(row, rows[0].cell_len)]


def running_parts(running: Running | None, width: int, height: int) -> tuple[list[Text], Spot | None]:
    """Who works, in a row or two, and under it the graph of calls in all the space there is; and where the graph
    stands, when it is there and can move. Without a graph the space is for a tree of the agents."""
    if running is None:
        return [Text("Collecting…", style=MUTED)], None
    top = summary_lines(running, width)

    def agents(rows: int) -> list[Text]:
        """Who works, and under it as much of the tree as there is space for."""
        rest, tree, below = rows - len(top), replace(running, idle=()), []
        if running.roots:
            whole = _work_lines(tree, width, 1000)
            if len(whole) <= rest:
                below = whole
            elif rest > 1:
                below = _work_lines(tree, width, rest)
        return [*top, *below][:rows]

    if running.parts:
        top = _fold(running, top, height)
    if not (running.calls or running.own):
        return agents(height)[:height], None
    spare = height - len(top)
    if spare < 1:
        return top[:height], None
    gap = spare > MIN_HEIGHT
    across = min(width, GRAPH_MAX)
    spot = Spot((width - across) // 2, len(top) + gap, across, min(spare - gap, MAX_ROWS), "Calls")
    picture = _picture(running, spot)
    total, blank = f"{running.made:,} {TITLE_CALLS}", Text("")
    today = Text(f"+{running.tally.today:,} today", f"bold {OK}") if running.tally.today else None
    titles = [f"{x} · {today.plain}" for x in (total, total.removesuffix(" · 7 days"))] if today else []

    def titled(title: str) -> tuple[Spot, list[Text]]:
        s = replace(spot, title=title)
        return s, _picture(running, s)

    if len(picture) == 1:  # a line says it all, if it can
        lines = [titled(title)[1] for title in (*titles, total)]
        return [*agents(height - 1), *next((x for x in lines if "…" not in x[0].plain), lines[0])], None
    if not any(LABEL in row.plain for row in picture):  # no room for the number between the lines
        for title in (total, total.removesuffix(" · 7 days")):
            named = titled(title)
            if len(named[1]) > 1:
                break
        else:
            return [*agents(height - 1), *titled((*titles, total)[0])[1]], None
        spot, picture = named
    if today is None or any(" today" in row.plain for row in picture):
        return [*top, *([blank] * gap), *(Text(" " * spot.x) + row for row in picture)], spot
    # Today's calls go where nothing gives way to them; in the row of a device they would seem to be those of it.
    room = width - today.cell_len - 2
    own = picture[0].plain[len(spot.title) :].split()  # the top node and its calls
    closer = [] if running.parts else summary_lines(running, room)
    if closer and len(closer) == len(top) and _words(closer) == _words(top):
        top = [fit(closer[0], room) + Text("  ") + today, *closer[1:]]
    elif closer and len(top) > 1 and _length(top[-1]) <= room:
        top[-1] = fit(top[-1][: len(top[-1].plain.rstrip())], room) + Text("  ") + today
    else:
        longer, rows = titled(f"{spot.title} · {today.plain}")
        if rows[0].plain[len(longer.title) :].split() == own:
            spot, picture = longer, rows
        elif gap:
            blank = fit(Text(""), width - today.cell_len) + today
        else:  # the names of models give way, but never the calls at the top node
            shorter, rows = titled(longer.title.replace(" · 7 days", ""))
            if len(rows) > 1:
                spot, picture = shorter, rows
    return [*top, *([blank] * gap), *(Text(" " * spot.x) + row for row in picture)], spot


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
        tuple(
            replace(
                part,
                open=tuple(o for o in part.open if o[0] == provider),
                spent=tuple(x for x in part.spent if x[0] == provider),
                made=dict(part.made_by).get(provider, 0),
            )
            for part in running.parts
        ),
        tuple(x for x in running.spent if x[0] == provider),
    )


def footnote(running: Running | None, graph: bool) -> str:
    """The panel's lower border: calls that no line of the graph shows, and what the amounts mean."""
    if running is None:
        return ""
    unknown = sum(n for _, n in running.unknown) if graph else 0
    parts = [f"{unknown} more call{'s' * (unknown != 1)}, caller unknown"] if unknown else []
    if running.spent:
        parts.append("$ in the last 15 min")
    return f" {' · '.join(parts)} " if parts else ""


@lru_cache(maxsize=1024)
def _style(*styles: str) -> Style:
    return Style.combine([Style.parse(style) for style in styles if style] + [Style(bgcolor=PANEL)])


@lru_cache(maxsize=30_000)
def _style_at(x: int, y: int, *styles: str) -> Style:
    """A style that also says which character this is: a mouse selection asks for it. Kept, because a frame uses
    the same few colours in the same places as those before it."""
    return _style(*styles) + Style(meta={"offset": (x, y)})


def _strip(line: Text, width: int, y: int, x: int = 0) -> Strip:
    """A piece of row `y` of the panel, filled up to `width`; `x` characters of the row are to its left. That is not
    the number of cells: a character can be two cells wide."""
    out, plain, base, spans = [], line.plain, str(line.style), line.spans

    def add(start: int, end: int, *styles: str) -> None:
        if end > start:
            out.append(Segment(plain[start:end], _style_at(x + start, y, base, *styles)))

    if all(a.end <= b.start for a, b in zip(spans, spans[1:])):  # pieces put one after the other: every frame
        at = 0
        for start, end, style in spans:
            add(at, start)
            add(start, end, str(style))
            at = end
        add(at, len(plain))
    else:
        edges = sorted({0, len(plain), *(e for span in spans for e in span[:2] if 0 <= e <= len(plain))})
        for start, end in zip(edges, edges[1:]):
            add(start, end, *(str(span.style) for span in spans if span.start <= start < span.end))
    if (rest := width - line.cell_len) > 0:
        out.append(Segment(" " * rest, _style_at(x + len(plain), y, "")))
    return Strip(out, max(width, line.cell_len))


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
        self._came: dict[tuple[str, str], int] = {}  # line → the calls that came last,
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
        self._graph: Spot | None = None  # where in them the graph stands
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
            self._known = {key for key, _ in running.tally.fresh}  # one that leaves is too old to come back
        if new:
            self._new = {k: v for k, v in self._new.items() if now - v[1] < GLOW_S}
            self._new.update({pair: (n, now) for pair, n in new.items()})
            self._came, self._since = new, now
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
        if (
            new
        ):  # on its way up by the calls that just came: fast first, then slower. A device that comes adds its
            left = max(0.0, 1 - (now - self._since) / CLIMB_S)  # whole week, which is not news
            came = sum(n for pair, n in self._came.items() if seen(pair))
            number -= round(min(came, number) * left**3)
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
        if changed:
            x, across = (self._graph.x, self._graph.width) if self._graph else (0, self._drawn_for[0])
            self.refresh(*(Region(x, y, across, 1) for y in changed))

    def _moment(self, frame) -> list[Strip]:
        """The rows at rest, with the graph as it is in this frame."""
        rows, width = list(self._still), self._drawn_for[0]
        if frame is None:
            return rows
        (motion, number, glow), (running, _) = frame, self._drawn

        graph, final = self._graph, f"{running.made:,}"
        if graph.title.startswith(final):
            graph = replace(graph, title=graph.title.replace(final, _in_place(number, final), 1))
        for y, line in enumerate(_picture(running, graph, motion, number, glow), graph.y):
            left, right = rows[y].crop(0, graph.x), rows[y].crop(graph.x + graph.width, width)
            moving = _strip(line, graph.width, y, len(left.text))
            rows[y] = Strip.join([left, moving, right])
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

    def _laid_out(self, width: int, height: int) -> tuple[list[Text], Spot | None]:
        """The panel at rest, and where the graph stands in it."""
        rows, running = self._rows(width, height), only(self.app.agents, self.app.filter)
        if running is not None and self.app.running_mode != "graph":
            running = replace(running, calls=(), own=())
        lines, graph = running_parts(running, width, height - len(rows))
        return rows + lines, graph and replace(graph, y=graph.y + len(rows))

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
            lines, self._graph = self._laid_out(width, height)
            rows = [*lines[:height], *[Text("")] * (height - len(lines))]
            self._still = [_strip(line, width, y) for y, line in enumerate(rows)]
            self._rows_now = self._moment(self._frame())
        if y >= len(self._rows_now):
            return Strip.blank(self._drawn_for[0], _style(""))
        return self._rows_now[y]
