"""Who calls whom, drawn as a graph: models are nodes, calls are arrows with their count.

Claude's models sit on top, Codex's at the lower left and Antigravity's at the lower right, so the picture keeps
its shape while the numbers change. `↻ 3` beside a node counts calls to the same model. An arrow has its caller's
colour: bright while such a call is running, dim when it is only history."""

from __future__ import annotations

import math
from collections import Counter

from rich.color import Color
from rich.text import Text

from .text import fit, provider_color, short_model
from .theme import FG, MUTED, PANEL

MIN_WIDTH, MIN_HEIGHT = 46, 5
TOP_NODES, SIDE_NODES = 3, 2  # Claude's row, and each lower corner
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


def _label(node, own: int) -> str:
    return f"● {short_model(node[1])}" + (f" ↻ {own}" if own else "")


def _pick(calls, without) -> dict[str, list]:
    """The busiest models of each CLI, as many as its corner holds."""
    weight: Counter = Counter()
    for a, b, n in calls:
        weight[a] += n
        weight[b] += n
    ranked = sorted((n for n in weight if n not in without), key=lambda node: (-weight[node], node))
    picked = {}
    for provider, limit in (("claude", TOP_NODES), ("codex", SIDE_NODES), ("agy", SIDE_NODES)):
        picked[provider] = [node for node in ranked if node[0] == provider][:limit]
    top = picked["claude"]
    if len(top) == 3:  # the busiest in the middle, next to both others
        picked["claude"] = [top[1], top[0], top[2]]
    return picked


def _place(picked, own, width: int, height: int) -> dict:
    """{node: (left cell, row, label)}."""
    at = {}
    labels = [_label(n, own.get(n, 0)) for n in picked["claude"]]
    while len(labels) > 1 and sum(map(len, labels)) + 11 * (len(labels) - 1) > width:
        labels.pop()  # too narrow for all of them
    if labels:
        gap = min(16, (width - sum(map(len, labels))) // max(1, len(labels) - 1)) if len(labels) > 1 else 0
        x = (width - sum(map(len, labels)) - gap * (len(labels) - 1)) // 2
        middle = (width - len(labels[0])) // 2
        if len(labels) == 2 and middle + len(labels[0]) + 11 + len(labels[1]) <= width:
            x, gap = middle, min(gap, width - middle - len(labels[0]) - len(labels[1]))  # the busiest centred
        for node, label in zip(picked["claude"], labels):
            at[node] = (x, 0, label)
            x += len(label) + gap
    deep = max(len(picked["codex"]), len(picked["agy"])) > 1 and (height >= 7 or not labels and height >= 3)
    for provider in ("codex", "agy"):
        nodes = picked[provider]
        rows = [height - 3, height - 1] if deep else [height - 1]
        for node, row in zip(nodes, rows):
            label = _label(node, own.get(node, 0))
            at[node] = (1 if provider == "codex" else width - len(label) - 1, row, label)
    return at


def _along(canvas, left, right, forth: int, back: int, colors) -> None:
    """Two nodes on one row: `◀ 4 ───── 14 ▶`, each number beside the arrowhead it belongs to."""
    start, end = left[0] + len(left[2]) + 1, right[0] - 1
    head = f"◀ {back} " if back else ""
    tail = f" {forth} ▶" if forth else ""
    line = "─" * max(0, end - start - len(head) - len(tail))
    canvas.put(start, left[1], head, f"bold {colors[1]}")
    canvas.put(start + len(head), left[1], line, colors[0] if forth else colors[1])
    canvas.put(start + len(head) + len(line), left[1], tail, f"bold {colors[0]}")


def _stacked(canvas, upper, lower, down: int, up: int, colors) -> None:
    """Two models of one corner, one row apart."""
    x = min(upper[0], lower[0]) + 2 if upper[0] == lower[0] else max(upper[0], lower[0]) + 2
    if down:
        canvas.put(x, upper[1] + 1, f"▼ {down}", f"bold {colors[0]}")
        x += len(f"▼ {down}") + 2
    if up:
        canvas.put(x, upper[1] + 1, f"▲ {up}", f"bold {colors[1]}")


def _slanted(canvas, top, low, down: int, up: int, colors, heavy: float) -> None:
    """A Claude model above and another CLI's model below; opposite directions run side by side."""
    left = low[0] < top[0]
    x0 = (top[0] + min(len(top[2]), 12) / 2 + (-3 if left else 3)) * 2
    y0 = 4.0 * top[1] + 5
    x1 = (low[0] + len(low[2]) / 2 + (2 if left else -2)) * 2
    y1 = 4.0 * low[1] - 2
    length = math.hypot(x1 - x0, y1 - y0) or 1.0
    nx, ny = (y1 - y0) / length, (x0 - x1) / length  # across the line, towards the outside on the right
    if left:
        nx, ny = -nx, -ny
    both = 2.6 if down and up else 0.0
    for count, side, color, forward in ((down, both, colors[0], True), (up, -both, colors[1], False)):
        if not count:
            continue
        ax, ay, bx, by = x0 + nx * side, y0 + ny * side, x1 + nx * side, y1 + ny * side
        for offset in (0.0, 0.9) if count >= heavy else (0.0,):
            for i in range(int(length * 2) + 1):
                t = i / (length * 2)
                y = ay + (by - ay) * t + ny * offset
                if 4 * (top[1] + 1) <= round(y) < 4 * low[1]:  # never into the rows of the names
                    canvas.dot(ax + (bx - ax) * t + nx * offset, y, color)
        tip = (bx, by) if forward else (ax, ay)
        arrow = ("↙" if left else "↘") if forward else ("↗" if left else "↖")
        canvas.put(int(tip[0] // 2), int(tip[1] // 4), arrow, f"bold {color}")
        text = f" {count} "
        t = 0.5 if not both else 0.42 if side > 0 else 0.58
        cx, cy = ax + (bx - ax) * t, ay + (by - ay) * t
        canvas.put(round(cx / 2 - len(text) / 2), int(cy // 4), text, f"bold {FG}")


def graph_lines(calls, live, width: int, height: int) -> list[Text]:
    """`calls` are (caller, callee, times) with (CLI, model) nodes; `live` the pairs running now. Falls back to
    one line where a graph does not fit."""
    if not calls or height < 1:
        return []
    if width < MIN_WIDTH or height < MIN_HEIGHT:
        row = Text(f"{TITLE}  ", style=MUTED)
        for i, (a, b, n) in enumerate(sorted(calls, key=lambda c: (-c[2], c[0], c[1]))):
            row.append(" · " if i else "", style=MUTED)
            row.append(short_model(a[1]), style=provider_color(a[0]))
            row.append(" → " if a != b else " ↻", style=MUTED)
            row.append(short_model(b[1]) if a != b else "", style=provider_color(b[0]))
            row.append(f" {n}", style=FG)
        return [fit(row, width)]
    own = {a: n for a, b, n in calls if a == b}
    count = {(a, b): n for a, b, n in calls if a != b}
    without: set = set()
    while True:  # leave out models that would stand there without an arrow
        picked = _pick(calls, without)
        rows = _rows(picked, height - 1)
        at = _place(picked, own, width, rows)
        pairs = [(a, b) for a, b in count if a in at and b in at and _drawable(at, a, b)]
        alone = {n for n in at if n not in own and not any(n in pair for pair in pairs)}
        if not alone:
            break
        without |= alone
    canvas = _Canvas(width, rows)
    heavy = max([*count.values(), 1]) / 3
    drawn = sum(n for node, n in own.items() if node in at) + sum(count[pair] for pair in pairs)
    for first, second in {tuple(sorted(pair, key=lambda n: (at[n][1], at[n][0]))) for pair in pairs}:
        forth, back = count.get((first, second), 0), count.get((second, first), 0)
        colors = [
            provider_color(x[0]) if (x, y) in live else _dim(provider_color(x[0]))
            for x, y in ((first, second), (second, first))
        ]
        p, q = at[first], at[second]
        if p[1] == q[1]:
            _along(canvas, p, q, forth, back, colors)
        elif first[0] == second[0]:
            _stacked(canvas, p, q, forth, back, colors)
        else:
            _slanted(canvas, p, q, forth, back, colors, heavy)
    for node, (x, y, label) in at.items():
        color = provider_color(node[0])
        canvas.put(x, y, label, f"bold {color}")
        if own.get(node):
            tail = f" ↻ {own[node]}"
            canvas.put(x + len(label) - len(tail), y, tail, color if (node, node) in live else _dim(color))
    title = Text(TITLE, style=f"bold {FG}")
    rest = sum(n for *_, n in calls) - drawn
    if rest:
        title.append(f"  +{rest} between other models", style=MUTED)
    return [fit(title, width), *canvas.lines()]


def _rows(picked, room: int) -> int:
    """Only the rows that the shape needs."""
    corners = [picked["codex"], picked["agy"]]
    if not any(corners):
        return 1
    if not picked["claude"]:
        return min(room, 3) if any(len(c) > 1 for c in corners) else 1
    return min(room, 9)


def _drawable(at, a, b) -> bool:
    """Neighbours in Claude's row, models of one corner, and otherwise the upper model of each corner: an arrow to
    a model below another one would seem to point at the wrong one."""
    if a[0] == b[0]:
        row = sorted((n for n in at if n[0] == a[0]), key=lambda n: at[n][:2])
        return a[0] != "claude" or abs(row.index(a) - row.index(b)) == 1
    return all(
        n[0] == "claude" or at[n][1] == min(at[m][1] for m in at if m[0] == n[0]) for n in (a, b)
    ) and ("claude" in (a[0], b[0]) or at[a][1] == at[b][1])
