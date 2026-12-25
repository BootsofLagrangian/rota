"""Who calls whom, drawn as a graph: Claude, GPT and Gemini as nodes, calls as arrows with their count.

The top seat goes to whoever calls the others most; the other two sit below. What a node calls within its
own family (subagents mostly) stands beside it by model: `↻ haiku-5-5 31`. Two nodes that
call each other have a lane per direction, in its caller's colour: bright while such a call is running, dim when
it is only history, a faint trace when there was none."""

from __future__ import annotations

import math

from rich.color import Color
from rich.text import Text

from .text import fit, provider_color, short_model
from .theme import CAP, FG, MUTED, PANEL

MIN_WIDTH, MIN_HEIGHT = 46, 5
MAX_ROWS = 11
TWO_LANES = 7  # rows from which the two lower nodes get a lane per direction
BUSY = 50  # calls from which a line is drawn double
BETWEEN = 18  # cells that stay free between the two lower nodes
SHIFT = 4  # cells that the top node may move for its own calls
NODES = {"claude": "● Claude", "codex": "● GPT", "agy": "● Gemini"}
TITLE = "Calls · 7 days"
DOTS = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))  # braille bit of each (row, column) in a cell


def _dim(color: str) -> str:
    a, b = Color.parse(color).triplet, Color.parse(PANEL).triplet
    return "#" + "".join(f"{round(x * 0.55 + y * 0.45):02x}" for x, y in zip(a, b))


class _Canvas:
    def __init__(self, width: int, height: int):
        self.width, self.height = width, height
        self.dots: dict[tuple[int, int], tuple[int, str]] = {}
        self.text: dict[tuple[int, int], tuple[str, str]] = {}

    def dot(self, x: float, y: float, style: str) -> None:
        x, y = round(x), round(y)
        if 0 <= x < 2 * self.width and 0 <= y < 4 * self.height:
            cell = (x // 2, y // 4)
            self.dots[cell] = (self.dots.get(cell, (0, ""))[0] | DOTS[y % 4][x % 2], style)

    def put(self, x: int, y: int, text: str, style: str) -> None:
        for i, char in enumerate(text):
            if 0 <= x + i < self.width and 0 <= y < self.height:
                self.text[x + i, y] = (char, style)

    def lines(self) -> list[Text]:
        out = []
        for y in range(self.height):
            row = Text()
            for x in range(self.width):
                if (x, y) in self.text:
                    row.append(*self.text[x, y])
                elif (x, y) in self.dots:
                    bits, style = self.dots[x, y]
                    row.append(chr(0x2800 + bits), style)
                else:
                    row.append(" ")
            out.append(row)
        return out


def _own_calls(own, node: str, room: int, most: int, before: bool = False) -> str:
    """`↻ haiku-5-5 31 · opus-5-6 12 · +4`: the family's own models by count, as many as fit. `before` puts them
    on the other side of the node: `31 haiku-5-5 ↻`. Calls whose model is not known only count."""
    models = [(m, n) for family, m, n in own if family == node and m]
    nameless = sum(n for family, m, n in own if family == node and not m)
    for shown in range(min(most, len(models)), -1, -1):
        rest = nameless + sum(n for _, n in models[shown:])
        parts = [f"{short_model(m)} {n}" for m, n in models[:shown]]
        if rest:
            parts.append(f"+{rest}" if shown else str(rest))
        text = " · ".join(parts) + " ↻ " if before else " ↻ " + " · ".join(parts)
        if len(text) <= room:
            return text if parts else ""
    return ""


def _strands(n: int) -> int:
    """How many dots thick a line is: thin, and double once there are BUSY calls. The count says the rest."""
    return 2 if n >= BUSY else 1


def _curve(start, corner, end) -> list[tuple[float, float]]:
    """Points along a line that leaves `start` towards `corner` and arrives at `end` from there."""
    steps = 4 * int(abs(end[0] - start[0]) + abs(end[1] - start[1])) + 1
    out = []
    for i in range(steps + 1):
        t = i / steps
        out.append(
            tuple((1 - t) ** 2 * p + 2 * t * (1 - t) * c + t * t * q for p, c, q in zip(start, corner, end))
        )
    return out


def _dots(points, offset: float = 0.0) -> list[tuple[int, int]]:
    """The dots of a one-dot line along `points`, moved sideways by `offset`, without doubled corners."""
    out: list[tuple[int, int]] = []
    for (x, y), (x2, y2) in zip(points, points[1:]):
        length = math.hypot(x2 - x, y2 - y) or 1.0
        dot = (round(x - (y2 - y) / length * offset), round(y + (x2 - x) / length * offset))
        if out and dot == out[-1]:
            continue
        if len(out) > 1 and abs(dot[0] - out[-2][0]) <= 1 and abs(dot[1] - out[-2][1]) <= 1:
            out.pop()
        out.append(dot)
    return out


class _Lane:
    """One direction between two nodes: its line, its arrowhead and its count. A direction without calls stays
    as a faint trace beside the one that has some, so that a pair always reads as two lanes."""

    def __init__(self, points, count: int, color: str, head: tuple[int, int, str]):
        self.points, self.count, self.color, self.head = points, count, color, head

    def draw(self, canvas) -> None:
        if not self.count:
            for x, y in _dots(self.points)[::3]:
                canvas.dot(x, y, CAP)
            return
        strands = _strands(self.count)
        for i in range(strands):
            for x, y in _dots(self.points, i - (strands - 1) / 2):
                canvas.dot(x, y, self.color)

    def cells(self) -> set[tuple[int, int]]:
        return {(x // 2, y // 4) for x, y in _dots(self.points)}


def _place_count(canvas, lane: _Lane, others: set[tuple[int, int]]) -> bool:
    """Write the count on its own line, as near its middle as the names, arrowheads and other lines allow."""
    text, path = f" {lane.count} ", _dots(lane.points)
    order = sorted(range(len(path)), key=lambda i: abs(i - len(path) // 2))
    for taken in ({*canvas.text, *others}, canvas.text):
        for i in order:
            x, y = path[i][0] // 2 - len(text) // 2, path[i][1] // 4
            cells = [(x + k, y) for k in range(len(text))]
            if x >= 0 and x + len(text) <= canvas.width and not any(c in taken for c in cells):
                canvas.put(x, y, text, f"bold {FG}")
                return True
    return False


def _level(canvas, start: int, end: int, y: int, forth: int, back: int, colors) -> None:
    """Both directions between two nodes on one row, for a graph too low for two lanes: `◀ 4 ⠤⠤⠤⠤⠤ 14 ▶`. Each half
    of the line has its caller's colour."""
    head = f"◀ {back} " if back else ""
    tail = f" {forth} ▶" if forth else ""
    canvas.put(start, y, head, f"bold {colors[1]}")
    canvas.put(end - len(tail), y, tail, f"bold {colors[0]}")
    first, last = 2 * (start + len(head)), 2 * (end - len(tail))
    middle = (first + last) // 2 if forth and back else last if back else first
    for x in range(first, last):
        n, color = (back, colors[1]) if x < middle else (forth, colors[0])
        for dot in range(_strands(n)):
            canvas.dot(x, 4 * y + 2 - dot, color)


def _beside(a, b, y: int, forth: int, back: int, colors) -> list[_Lane]:
    """The lanes between the two lower nodes: one bends over the row of the names, the other under it."""
    left, right = a[0] + len(a[2]), b[0] - 1
    first, last = 2 * left + 2, 2 * right - 4
    over = _curve((first, 4 * y + 3), ((first + last) / 2, 4 * y - 3), (last, 4 * y + 3))
    tip = left - 2
    first, last = 2 * (b[0] + 1), 2 * (tip + 2)
    under = _curve((first, 4 * y + 4), ((first + last) / 2, 4 * y + 10), (last, 4 * y + 4))
    return [
        _Lane(over, forth, colors[0], (right - 1, y, "▶")),
        _Lane(under, back, colors[1], (tip, y + 1, "▲")),
    ]


def _slanted(top, low, down: int, up: int, colors, left: bool) -> list[_Lane]:
    """The lanes between the top node and one below it. Each leaves its caller sideways and arrives straight at
    the node that is called: down on the outside to a `▼` above that node, up on the inside to a `▲` under it."""
    width, tip = len(top[2]), low[1] - 1
    side = -1 if left else 1
    out = 2 * (top[0] - 1) + 1 if left else 2 * (top[0] + width)
    into = low[0] + 1 if left else low[0] + len(low[2]) - 2
    bend = 2 * into + (1 if left else 0)
    outer = _curve((out, 4 * top[1] + 5), (bend, 4 * top[1] + 5), (bend, 4 * tip - 1))
    centre = top[0] + ((width - 1) // 2 - 1 if left else width // 2 + 1)
    out = 2 * (low[0] + len(low[2])) if left else 2 * (low[0] - 1) + 1
    bend = 2 * centre + (0 if left else 1)
    inner = _curve((out - side, 4 * tip + 2), (bend, 4 * tip + 2), (bend, 4 * top[1] + 8))
    return [
        _Lane(outer, down, colors[0], (into, tip, "▼")),
        _Lane(inner, up, colors[1], (centre, top[1] + 1, "▲")),
    ]


def _one_line(calls, own, width: int) -> Text:
    row = Text()
    row.append(TITLE, style=MUTED)
    edges = [(n, a, b, "") for a, b, n in calls] + [(n, a, a, m) for a, m, n in own]
    for i, (n, a, b, model) in enumerate(sorted(edges, key=lambda e: (-e[0], *e[1:]))):
        row.append(" · " if i else "  ", style=MUTED)
        row.append(NODES[a][2:], style=provider_color(a))
        row.append(" ↻" if a == b else " → ", style=MUTED)
        row.append((model and f" {short_model(model)}") if a == b else NODES[b][2:], style=provider_color(b))
        row.append(f" {n}", style=FG)
    return fit(row, width)


def _seats(count, own) -> list[str]:
    """Who takes part, the top seat first: it goes to whoever calls the others most. The rest keep one order."""
    here = {node for pair in count for node in pair} | {family for family, _, _ in own}
    made = {node: sum(n for (a, _), n in count.items() if a == node) for node in here}
    met = {node: sum(n for pair, n in count.items() if node in pair) for node in here}
    inside = {node: sum(n for family, _, n in own if family == node) for node in here}
    seats = sorted(here, key=lambda x: (-made[x], -met[x], -inside[x], x))
    return seats[:1] + sorted(seats[1:], key=list(NODES).index)


def graph_lines(calls, own, live, width: int, height: int) -> list[Text]:
    """`calls` are (caller, callee, times) between families, `own` (family, model called, times) inside one, and
    `live` the (caller, callee) pairs running now. Falls back to one line where a graph does not fit."""
    if not (calls or own) or height < 1:
        return []
    count = {(a, b): n for a, b, n in calls}
    top, *below = _seats(count, own)
    if width < MIN_WIDTH or (below and height < MIN_HEIGHT):
        return [_one_line(calls, own, width)]
    rows = min(height, MAX_ROWS) if below else 1
    across = len(below) == 2 and (count.get((below[0], below[1])) or count.get((below[1], below[0])))
    base = rows - 2 if across and rows >= TWO_LANES else rows - 1  # the row of the lower names
    canvas = _Canvas(width, rows)
    canvas.put(0, 0, TITLE, f"bold {FG}")
    at, beside = {}, {}  # {node: (left cell, row, name)}, {node: its own calls}
    # The lower two keep their own calls on the outside, and enough distance for the lines between them.
    room = width - 2 - sum(len(NODES[node]) for node in below) - BETWEEN
    for node in below[1:]:  # the right one leaves the left one what it needs, up to half
        need = len(_own_calls(own, below[0], room, 1, before=True))
        beside[node] = _own_calls(own, node, room - min(need, room // 2), 1)
        room -= len(beside[node])
        at[node] = (width - 1 - len(NODES[node]) - len(beside[node]), base, NODES[node])
    for node in below[:1]:
        beside[node] = _own_calls(own, node, room, 1, before=True)
        at[node] = (1 + len(beside[node]), base, NODES[node])
    # The top one stands midway between them, a little to the left when its own calls need the room.
    name = NODES[top]
    middle = (width - len(name)) // 2
    if len(below) == 2:
        middle = round(sum(at[node][0] + len(NODES[node]) / 2 for node in below) / 2 - len(name) / 2)
    elif below:  # one node below, at the left: the top one stands well to its right, so that the line slants
        middle = max(middle, at[below[0]][0] + len(NODES[below[0]]) + BETWEEN // 2)
    first = max(len(TITLE) + 2, middle - SHIFT) if below else len(TITLE) + 2
    beside[top] = _own_calls(own, top, width - first - len(name), 3)
    at[top] = (max(first, min(middle, width - len(name) - len(beside[top]))), 0, name)

    def color(caller: str, callee: str) -> str:
        bright = provider_color(caller)
        return bright if (caller, callee) in live else _dim(bright)

    for node, (x, y, name) in at.items():
        canvas.put(x, y, name, f"bold {provider_color(node)}")
        outer = node == next(iter(below), None)
        canvas.put(x - len(beside[node]) if outer else x + len(name), y, beside[node], color(node, node))
    lanes = []
    if across:
        a, b = below
        forth, back, colors = count.get((a, b), 0), count.get((b, a), 0), (color(a, b), color(b, a))
        if base < rows - 1:
            lanes += _beside(at[a], at[b], base, forth, back, colors)
        else:
            _level(canvas, at[a][0] + len(NODES[a]) + 1, at[b][0] - 1, base, forth, back, colors)
    for node in below:
        down, up = count.get((top, node), 0), count.get((node, top), 0)
        if down or up:
            colors = (color(top, node), color(node, top))
            lanes += _slanted(at[top], at[node], down, up, colors, left=node == below[0])
    used = [lane for lane in lanes if lane.count]
    for lane in sorted(lanes, key=lambda lane: lane.count):
        lane.draw(canvas)
    for lane in used:
        x, y, arrow = lane.head
        canvas.put(x - 1, y, f" {arrow} ", f"bold {lane.color}")
    for lane in used:
        others = set().union(*(other.cells() for other in lanes if other is not lane))
        if not _place_count(canvas, lane, others):
            return [_one_line(calls, own, width)]
    return canvas.lines()
