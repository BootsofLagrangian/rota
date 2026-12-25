"""Who calls whom, drawn as a graph: Claude, GPT and Gemini as nodes, calls as arrows with their count.

The top seat goes to whoever calls the others most; the other two sit below. What a node calls within its
own family (subagents mostly) stands beside it by model: `↻ haiku-5-5 31`. An arrow has its caller's colour:
bright while such a call is running, dim when it is only history."""

from __future__ import annotations

import math

from rich.color import Color
from rich.text import Text

from .text import fit, provider_color, short_model
from .theme import FG, MUTED, PANEL

MIN_WIDTH, MIN_HEIGHT = 46, 5
MAX_ROWS = 9
BETWEEN = 18  # cells that stay free between the two lower nodes
GAP = 4.0  # braille dots between the two lines of a pair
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
    on the other side of the node: `31 haiku-5-5 ↻`."""
    models = [(m, n) for family, m, n in own if family == node]
    for shown in range(min(most, len(models)), -1, -1):
        rest = sum(n for _, n in models[shown:])
        parts = [f"{short_model(m)} {n}" for m, n in models[:shown]]
        if rest:
            parts.append(f"+{rest}" if shown else str(rest))
        text = " · ".join(parts) + " ↻ " if before else " ↻ " + " · ".join(parts)
        if len(text) <= room:
            return text if parts else ""
    return ""


def _weight(n: int, rows: int) -> float:
    """Thickness of a line in braille dots: 1 for a single call, the most that the height allows from 100 calls."""
    most = max(2.0, (rows - 2) * 0.75)
    return 1 + (most - 1) * min(1.0, math.log10(max(1, n)) / 2)


def _across(weight: float) -> list[float]:
    """Where to put the strands of a line that thick, measured from its middle."""
    strands = max(1, round(weight * 2) - 1)
    return [(i - (strands - 1) / 2) / 2 for i in range(strands)]


def _level(canvas, start: int, end: int, y: int, forth: int, back: int, colors) -> None:
    """Two nodes on one row: `◀ 4 ⠒⠒⠒⠶⠶⠶ 14 ▶`. Each number stands at the arrowhead it belongs to, and so does the
    half of the line that has its caller's colour."""
    head = f"◀ {back} " if back else ""
    tail = f" {forth} ▶" if forth else ""
    canvas.put(start, y, head, f"bold {colors[1]}")
    canvas.put(end - len(tail), y, tail, f"bold {colors[0]}")
    first, last = 2 * (start + len(head)), 2 * (end - len(tail))
    middle = (first + last) // 2 if forth and back else last if back else first
    for x in range(first, last):
        n, color = (back, colors[1]) if x < middle else (forth, colors[0])
        thick = min(4, round(_weight(n, 7)))
        for dot in range(thick):
            canvas.dot(x, 4 * y + (4 - thick) // 2 + dot, color)


def _slanted(canvas, top, low, down: int, up: int, colors, left: bool) -> None:
    """The top node and one below it: one line per direction, as thick as its count says, so that two lines mean
    calls both ways. `▼` and `▲` sit right at the node that is called, with nothing drawn around them."""
    rows = low[1] - top[1] + 1
    both = bool(down and up)
    x0 = (top[0] + len(top[2]) / 2 + (-1 if left else 1) * (2 if both else 1)) * 2
    x1 = (low[0] + len(low[2]) / 2) * 2
    y0, y1 = 4.0 * top[1] + 4, 4.0 * low[1]
    length = math.hypot(x1 - x0, y1 - y0) or 1.0
    # Across the line, outwards: away from the other lower node.
    nx, ny = (y1 - y0) / length, (x0 - x1) / length
    if left:
        nx, ny = -nx, -ny
    heads = []
    for count, side, color, forward in ((down, 1, colors[0], True), (up, -1, colors[1], False)):
        if not count:
            continue
        weight = _weight(count, rows) * (0.7 if both else 1)
        away = side * (GAP + weight) / 2 if both else 0.0
        ax, ay, bx, by = x0 + nx * away, y0 + ny * away, x1 + nx * away, y1 + ny * away

        def column(row: int, ax=ax, ay=ay, bx=bx, by=by) -> float:
            """Where the line crosses that row, in cells."""
            return (ax + (bx - ax) * min(1.15, max(-0.15, (4 * row + 2 - ay) / ((by - ay) or 1)))) / 2

        tip = low[1] - 1 if forward else top[1] + 1
        head = column(tip)
        if forward:
            head = min(low[0] + len(low[2]) - 1, max(low[0], head))
        else:  # the arrowheads from both sides stay apart under the top node
            centre, end = top[0] + len(top[2]) / 2, top[0] + len(top[2]) - 1
            head = max(top[0], min(head, centre - 2)) if left else max(min(head, end), centre + 1)
        head = int(head)
        heads.append((head, tip, "▼" if forward else "▲", f"bold {color}"))
        from_right = forward == left  # the side on which the line arrives at its arrowhead
        for offset in _across(weight):
            for i in range(-int(length * 0.3), int(length * 2.3) + 1):
                t = i / (length * 2)
                x, y = ax + (bx - ax) * t + nx * offset, ay + (by - ay) * t + ny * offset
                cell, row = round(x) // 2, round(y) // 4
                if not top[1] < row < low[1] or (
                    row == tip and not (cell > head + 1 if from_right else cell < head - 1)
                ):
                    continue  # never into the rows of the names, nor next to or past the arrowhead
                canvas.dot(x, y, color)
        # Opposite counts one row apart, each on its own side of the pair: none covers a part of another.
        row = top[1] + (rows - 1) // 2 + (1 if both and not forward else 0)
        text, x = f" {count} ", column(row)
        if not both:
            x -= len(text) / 2
        elif forward == left:  # to the left of its line
            x -= len(text) - 1
        canvas.put(round(x), row, text, f"bold {FG}")
    for x, row, arrow, style in heads:
        canvas.put(x - 1, row, f" {arrow} ", style)


def _one_line(calls, own, width: int) -> Text:
    row = Text()
    row.append(TITLE, style=MUTED)
    edges = [(n, a, b, "") for a, b, n in calls] + [(n, a, a, m) for a, m, n in own]
    for i, (n, a, b, model) in enumerate(sorted(edges, key=lambda e: (-e[0], *e[1:]))):
        row.append(" · " if i else "  ", style=MUTED)
        row.append(NODES[a][2:], style=provider_color(a))
        row.append(" ↻ " if model else " → ", style=MUTED)
        row.append(short_model(model) if model else NODES[b][2:], style=provider_color(b))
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
    canvas = _Canvas(width, rows)
    canvas.put(0, 0, TITLE, f"bold {FG}")
    at, beside = {}, {}  # {node: (left cell, row, name)}, {node: its own calls}
    # The lower two keep their own calls on the outside, and enough distance for the lines between them.
    room = width - 2 - sum(len(NODES[node]) for node in below) - BETWEEN
    for node in below[1:]:  # the right one leaves the left one what it needs, up to half
        need = len(_own_calls(own, below[0], room, 1, before=True))
        beside[node] = _own_calls(own, node, room - min(need, room // 2), 1)
        room -= len(beside[node])
        at[node] = (width - 1 - len(NODES[node]) - len(beside[node]), rows - 1, NODES[node])
    for node in below[:1]:
        beside[node] = _own_calls(own, node, room, 1, before=True)
        at[node] = (1 + len(beside[node]), rows - 1, NODES[node])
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
    if len(below) == 2:
        a, b = below
        forth, back = count.get((a, b), 0), count.get((b, a), 0)
        if forth or back:
            start = at[a][0] + len(NODES[a]) + 1
            _level(canvas, start, at[b][0] - 1, rows - 1, forth, back, (color(a, b), color(b, a)))
    for node in below:
        down, up = count.get((top, node), 0), count.get((node, top), 0)
        colors = (color(top, node), color(node, top))
        _slanted(canvas, at[top], at[node], down, up, colors, left=node == below[0])
    return canvas.lines()
