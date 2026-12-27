"""Board layout: provider panels, the Plan (columns, density, masonry) and the mixin that applies it."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace

from rich.text import Text
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Static

from ..domain.rotation import decide
from .cards import AccountCard, card_height, hidden_usage, panel_footer, panel_height, shown
from .pulse_view import PulsePanel
from .running_view import RunningPanel
from .text import provider_color
from .theme import (
    BELOW_PULSE_WIDTH,
    COMFORT_INNER,
    DENSITIES,
    LINE,
    MIN_INNER,
    MUTED,
    PANEL,
    PANEL_MAX,
    PULSE_MIN,
    WARN,
)


class Note(Static):
    DEFAULT_CSS = f"Note {{ height: 1; padding: 0 1; color: {MUTED}; }}"


class ProviderPanel(Vertical):
    DEFAULT_CSS = f"""
    ProviderPanel {{ height: auto; background: {PANEL}; border: round {LINE};
                    border-title-style: bold; border-subtitle-color: {MUTED}; }}
    """

    def __init__(self, provider_id, title):
        super().__init__(id=f"panel-{provider_id}")
        self.provider_id = provider_id
        self.density = "compact"
        self.color = provider_color(provider_id)
        self.styles.border_title_color = self.color
        self.border_title = f" {title} "
        self.frame(True)

    def frame(self, full: bool):
        """The round frame, or on a tiny board just its top rule carrying the title (one row, no side columns)."""
        if full:
            self.styles.border = ("round", self.color)
        else:
            self.styles.border = ("none", self.color)
            self.styles.border_top = ("round", self.color)


@dataclass(frozen=True)
class Plan:
    cols: int
    density: str  # base density every panel can at least use
    board: int  # board region height
    below: int  # height of the row under the cards: Running now, and Pulse beside it (0 = hidden)
    columns: tuple[tuple[str, ...], ...] = ()  # provider ids stacked per column (masonry)
    heights: tuple[tuple[str, int], ...] = ()  # panel height at the base density
    inner: int = 40  # usable text width inside a panel
    stack: int = 0  # tallest column = height every column is stretched to
    pulse: int = 0  # width of the Pulse column (0 = none)
    colw: int = 0  # fixed panel column width when a Pulse column takes the surplus (0 = share equally)
    chrome: int = 4  # rows taken by top line, toolbar, status line and footer (2 when toolbar+footer hide)
    fits: bool = True  # every account is on the board without scrolling
    frame: bool = True  # round frame around each panel; False keeps only the title rule on top
    pulse_below: bool = False  # Pulse sits under the cards, beside Running now, instead of in its own column


def below_row(spare: int, width: int, pulse: int, running: bool = True) -> tuple[bool, int]:
    """(Pulse there, rows available) for the space left under the cards. Without a Running now panel (no process
    list on this system) Pulse has the row to itself."""
    if spare < 5:
        return False, 0
    pulse_fits = not pulse and spare >= 9 and (width >= BELOW_PULSE_WIDTH or not running)
    return pulse_fits, spare if running or pulse_fits else 0


def stack_panels(order, heights, cols):
    """Masonry assignment: tallest panel first into the currently shortest column; original order kept inside."""
    columns = [[] for _ in range(cols)]
    sums = [0] * cols
    for pid in sorted(order, key=lambda p: -heights[p]):
        i = min(range(cols), key=lambda j: (sums[j], j))
        columns[i].append(pid)
        sums[i] += heights[pid]
    for col in columns:
        col.sort(key=order.index)
    columns = [tuple(c) for c in columns if c]
    columns.sort(key=lambda c: order.index(c[0]))
    return tuple(columns)


class BoardLayoutMixin:
    """MonitorApp layout: plan the board for the terminal size, (re)mount panels and cards, style them."""

    # ── layout ──
    def visible_states(self):
        """Provider states as the board shows them: filtered by provider, AGY windows trimmed by pool."""
        return [
            replace(s, accounts=[shown(a, self.policy.pool) for a in s.accounts])
            for s in self.states
            if self.filter in {"all", s.provider}
        ]

    def make_plan(self, width, height, states) -> Plan:
        """Pick columns + base density: everything must fit, then richest density, then least empty space.
        When nothing fits with the full chrome, the toolbar and footer give their two rows to the board (the
        keys keep working); only when even a micro board scrolls is the shortest layout chosen."""
        if self.pulse_view:
            chrome = 4 if height >= 10 else 2
            avail = max(3, height - chrome)
            return Plan(
                1,
                "compact",
                avail,
                0,
                (),
                (),
                max(20, width - 4),
                avail,
                max(20, width),
                0,
                chrome,
                True,
                True,
            )
        attempts = (
            (4, True),
            (2, True),
            (2, False),
        )  # full chrome → toolbar/footer hidden → frameless panels
        plans = [self.plan_with(width, height, states, chrome=c, frame=f) for c, f in attempts]
        return next((p for p in plans if p.fits), min(plans, key=lambda p: p.stack - p.board))

    def plan_with(self, width, height, states, chrome: int, frame: bool = True) -> Plan:
        avail = max(0, height - chrome)
        if not states:
            return Plan(1, "dense", avail, 0, chrome=chrome, frame=frame)
        order = [s.provider for s in states]
        sides = 4 if frame else 2  # border + padding on each side, or padding only
        max_cols = max(1, min(len(states), (width + 1) // (MIN_INNER["micro"] + sides + 1)))
        candidates = []
        for cols in range(1, max_cols + 1):
            variants = [((width - (cols - 1)) // cols - sides, 0, 0)]
            surplus = width - cols * (PANEL_MAX + 1)
            if surplus >= PULSE_MIN:  # panels capped at PANEL_MAX, the rest becomes the Pulse column
                variants.append((PANEL_MAX - sides, surplus, PANEL_MAX))
            elif cols >= 2:
                for tight_cap in (60, 58):
                    surplus_tight = width - cols * (tight_cap + 1)
                    if surplus_tight >= PULSE_MIN:
                        variants.append((tight_cap - sides, surplus_tight, tight_cap))
                        break
            for inner, pulse_width, col_cap in variants:
                for density in DENSITIES:
                    if inner < MIN_INNER[density] and density != "micro":
                        continue
                    heights = {s.provider: panel_height(s, density, inner, frame) for s in states}
                    columns = stack_panels(order, heights, cols)
                    total = max(sum(heights[p] for p in col) for col in columns)
                    waste = sum(total - sum(heights[p] for p in col) for col in columns)
                    # a micro card that had to wrap its windows onto a second line reads worse than one column
                    wrapped = density == "micro" and any(
                        card_height(a, density, inner) > 1 for s in states for a in s.accounts
                    )
                    candidates.append(
                        (
                            total <= avail,
                            waste / max(1, total * len(columns)),
                            density,
                            heights,
                            columns,
                            total,
                            inner,
                            pulse_width,
                            wrapped,
                            col_cap,
                        )
                    )
                    if total <= avail:
                        break
        fitting = [c for c in candidates if c[0]]
        if any(c[2] != "micro" for c in fitting):
            fitting = [c for c in fitting if c[2] != "micro"]  # micro is the floor, never a tidier choice
        if fitting:
            # Avoid layouts that leave more than a third of the board empty when a tidier one exists. Among
            # cards whose rows lose nothing, put providers side by side, then show Pulse somewhere; Pulse goes
            # under the cards when there is room for all of it, else into its own column.
            def pulse_shown(c):
                return bool(c[7]) or below_row(avail - c[5], width, 0, self.shows_running)[0]

            tidy = [c for c in fitting if c[1] <= (0.34 if pulse_shown(c) and len(c[4]) >= 2 else 0.2)]
            tidy = tidy or fitting
            chosen = min(
                tidy,
                key=lambda c: (
                    0 if c[2] in {"full", "roomy", "compact"} else DENSITIES.index(c[2]),
                    c[8],
                    c[6] < COMFORT_INNER,
                    c[2] not in {"full", "roomy"},
                    -len(c[4]),
                    not pulse_shown(c),
                    bool(c[7]) == (avail - c[5] >= 14),
                    DENSITIES.index(c[2]),
                    c[1],
                ),
            )
        else:  # nothing fits: the shortest board scrolls the least
            chosen = min(candidates, key=lambda c: (c[5], DENSITIES.index(c[2])))
        fits, _, density, heights, columns, total, inner, pulse_width, _wrapped, col_cap = chosen
        cols = len(columns)
        spare = avail - min(total, avail)
        pulse_below, room = below_row(spare, width, pulse_width, self.shows_running)
        below = self.below_height(width, room, pulse_below) if room else 0
        return Plan(
            cols,
            density,
            total if below else avail,
            below,
            columns,
            tuple(heights.items()),
            inner,
            total,
            pulse_width,
            col_cap if pulse_width else 0,
            chrome,
            bool(fits),
            frame,
            pulse_below,
        )

    def below_height(self, width: int, room: int, pulse: bool) -> int:
        """Rows the area under the cards needs: its content, never more than there is."""
        running = self.shows_running
        half = (width - 1) // 2 if pulse and running else width
        rows = len(self.query_one(RunningPanel).lines(half - 4, room - 2)) if running else 0
        if pulse:
            inner = (width - 1 - half if running else width) - 4  # an odd cell goes to the right one
            rows = max(rows, PulsePanel.rows_needed(self.pulse, inner, room - 2) if self.pulse else 7)
        return min(room, rows + 2)

    def arrange(self):
        width, height = self.size
        if width <= 0 or height <= 0:
            return
        states = self.visible_states()
        plan = self.make_plan(width - 2, height, states)
        self.plan, self.density = plan, plan.density
        for selector in ("#toolbar", "Footer"):
            for widget in self.query(selector):
                widget.display = plan.chrome == 4
        key = (
            self.pulse_view,
            plan.columns,
            bool(plan.pulse),
            self.filter,
            tuple(d.account.key for cards in self.data.values() for d in cards),
        )
        if key == self.layout_key and (self.pulse_view or self.sync_cards()):
            self.apply_styles(plan, states)
            return
        if key != self.layout_key:
            self.layout_key = key
            self._layout_gen += 1
            # Rebuilds are serialised (snapshot paint and live refresh can race) and a superseded one is skipped
            # instead of being cancelled half-way through mounting.
            self.run_worker(self.relayout(plan, states, self._layout_gen), group="layout")
            return
        self.apply_styles(plan, states)

    def sync_cards(self) -> bool:
        """Point existing cards at the fresh CardData (same accounts) so a refresh redraws without remounting."""
        fresh = {
            d.account.key: d
            for provider, cards in self.data.items()
            if self.filter in {"all", provider}
            for d in cards
        }
        if set(fresh) != set(self.cards):
            return False
        for key, card in self.cards.items():
            card.data = fresh[key]
            card.peers = self.data[card.data.account.provider]
            card._render_cache = None
            card.refresh()
        return True

    async def relayout(self, plan: Plan, states, generation: int = 0):
        """Rebuild the column/panel/card widgets for a new column assignment or new data."""
        from textual.widget import MountError

        async with self._layout_lock:
            if generation and generation != self._layout_gen:
                return
            for attempt in range(3):
                try:
                    await self._relayout(plan, states)
                    return
                except MountError:  # a container vanished under us (screen still attaching, resize mid-mount)
                    await asyncio.sleep(0.05 * (attempt + 1))

    async def _relayout(self, plan: Plan, states):
        board = self.query_one("#board", Horizontal)
        await board.remove_children()
        self.cards, self.panels = {}, {}
        by_id = {s.provider: s for s in states}
        columns = [
            Vertical(classes="column" + (" -last" if i == len(plan.columns) - 1 and not plan.pulse else ""))
            for i in range(len(plan.columns))
        ]
        for column in columns:
            column.styles.width = plan.colw if plan.pulse else "1fr"
        await board.mount(*columns)
        self.pulse_panel = None
        if plan.pulse:
            pulse_column = Vertical(classes="column -last")
            pulse_column.styles.width = "1fr"
            await board.mount(pulse_column)
            self.pulse_panel = PulsePanel()
            await pulse_column.mount(self.pulse_panel)
        for column, ids in zip(columns, plan.columns):
            panels = [ProviderPanel(pid, by_id[pid].title) for pid in ids]
            for panel in panels:
                self.panels[panel.provider_id] = panel
            await column.mount(*panels)
            for panel in panels:
                state = by_id[panel.provider_id]
                if state.error:
                    await panel.mount(Note(Text(state.error, style=WARN)))
                elif panel.provider_id not in self.data:
                    await panel.mount(Note("Loading…"))
                elif not state.accounts:
                    await panel.mount(Note("No accounts · press n to add one"))
                else:
                    peers = self.data[panel.provider_id]
                    cards = [AccountCard(d, peers) for d in peers]
                    for card in cards:
                        self.cards[card.data.account.key] = card
                    await panel.mount(*cards)
        self.apply_styles(plan, states)

    def _cached_last_switch(self, provider: str) -> float | None:
        if provider in self._last_switches:
            return self._last_switches[provider]
        val = self.monitor.history.last_switch(provider)
        self._last_switches[provider] = val
        return val

    def apply_styles(self, plan: Plan, states):
        width = self.size.width
        board = self.query_one("#board", Horizontal)
        board.styles.height = plan.board
        now = time.time()
        col_widgets = list(board.query(".column"))
        card_cols = col_widgets[:-1] if plan.pulse and col_widgets else col_widgets
        for col_w in card_cols:
            col_w.styles.width = plan.colw if plan.pulse else "1fr"
        if self.pulse_panel is not None:
            self.pulse_panel.styles.height = plan.board if self.pulse_view else plan.stack
            self.pulse_panel.refresh()
        by_id = {s.provider: s for s in states}
        base_heights = dict(plan.heights)
        for ids in plan.columns:
            heights = {pid: base_heights.get(pid, 3) for pid in ids}
            densities = {pid: plan.density for pid in ids}
            # Upgrade panels to richer densities while the column still fits the stack height.
            for pid in ids:
                state = by_id.get(pid)
                if state is None:
                    continue
                for candidate in DENSITIES:
                    if candidate == plan.density:
                        break
                    candidate_height = panel_height(state, candidate, plan.inner, plan.frame)
                    if plan.inner >= MIN_INNER[candidate] and (
                        candidate_height - heights[pid] <= plan.stack - sum(heights.values())
                    ):
                        heights[pid], densities[pid] = candidate_height, candidate
                        break
            # Small gaps are absorbed by stretching the column's last panel; a large gap is left as a
            # ragged masonry edge rather than a tall empty box.
            spare = plan.stack - sum(heights.values())
            if spare > 3:
                spare = 0
            for i, pid in enumerate(ids):
                panel, state = self.panels.get(pid), by_id.get(pid)
                if panel is None or state is None:
                    continue
                density = densities[pid]
                panel.density = density
                full = next((s.accounts for s in self.states if s.provider == pid), [])
                hidden = hidden_usage(full, self.policy.pool)
                panel.border_title = f" {state.title} " + (f"· {hidden} (p) " if hidden else "")
                panel.frame(plan.frame)
                stretch = spare if i == len(ids) - 1 else 0
                panel.styles.height = heights[pid] + stretch
                decision = decide(state, self.policy, now, self._cached_last_switch(pid))
                footer = panel_footer(
                    [self._full_data[a.key] for a in full if a.key in self._full_data],
                    decision,
                    now,
                    plan.inner - 4,  # the border's own padding and the spaces added below
                    reason=density not in {"dense", "micro"} or plan.cols == 1,
                )
                panel.border_subtitle = Text(" ") + footer + Text(" ") if footer.plain else ""
                if density == "micro":
                    panel.border_subtitle = ""
                cards = [c for c in self.cards.values() if c.data.account.provider == pid]
                gaps = len(cards) - 1
                extra, remainder = (stretch // gaps, stretch % gaps) if gaps > 0 else (0, 0)
                for j, card in enumerate(cards):
                    card.styles.height = card_height(card.data.account, density, plan.inner)
                    base_gap = 1 if density in {"full", "roomy"} else 0
                    gap = (base_gap + min(1, extra + (1 if j < remainder else 0))) if j < gaps else 0
                    card.styles.margin = (0, 0, gap, 0)
                    card.refresh()
        self.update_selection()
        below = self.query_one("#below", Horizontal)
        below.display = plan.below > 0 and not self.pulse_view
        below.styles.height = plan.below
        # Unused rows stay under the last panel, not between the cards and it.
        below.styles.margin = (0, 1, max(0, self.size.height - plan.chrome - plan.board - plan.below), 1)
        self.query_one("#running").display = self.shows_running
        self.query_one("#pulse-below").display = plan.pulse_below
        for button in self.query("#toolbar Button"):
            if button.id == "all" or button.id.startswith("filter-"):
                button.set_class(
                    not self.pulse_view
                    and button.id == ("all" if self.filter == "all" else f"filter-{self.filter}"),
                    "-on",
                )
        narrow = width < 100
        self.query_one("#all", Button).label = "All"
        for provider in self.monitor.providers.values():
            short = {"claude": "Claude", "codex": "Codex", "agy": "AGY"}.get(provider.id, provider.title[:6])
            self.query_one(f"#filter-{provider.id}", Button).label = short if narrow else provider.title
        pulse_btn = self.query_one("#pulse", Button)
        pulse_btn.label = "Pulse"
        pulse_btn.set_class(bool(self.pulse_view or plan.pulse or plan.pulse_below), "-on")
        auto = self.query_one("#auto", Button)
        auto.label = f"auto {'ON' if self.auto else 'OFF'}"
        auto.set_class(self.auto, "-live")
        pool_btn = self.query_one("#pool", Button)
        pool_btn.display = self.filter in {"all", "agy"}
        pool_btn.label = f"{'pool' if narrow else 'AGY pool'} {self.policy.pool.upper()}"
        self.update_top()
        self.update_below()
        self.update_status()
