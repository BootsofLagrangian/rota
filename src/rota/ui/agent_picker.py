"""The small question before an agent starts: which vendor, model and reasoning level, and anything to add?

Tab goes ahead with the defaults at any time, so the usual case is one key. The model lists load in the
background while the screen is already usable.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Input, Static

from ..engine.agents import Choice, Model, Vendor, default_agent
from .terminal_input import install
from .theme import BG, COLORS, FG, MUTED, SOFT, WARN

ROWS = 8  # models shown at once
DEFAULT = Model("", "Default (as set in the CLI)")


class AgentPicker(App[Choice | None]):
    """Returns the choice, or None for "no agent now"."""

    CSS = """
    Screen { height: auto; max-height: 24; background: transparent; }
    #body { height: auto; padding: 0 1; }
    #message { display: none; height: 3; }
    #message.open { display: block; }
    """
    ENABLE_COMMAND_PALETTE = False
    AUTO_FOCUS = None  # else the hidden message box takes every key
    BINDINGS = [
        Binding("tab", "defaults", priority=True, show=False),
        Binding("enter", "go", show=False),
        Binding("escape,q,ctrl+c", "leave", show=False),
        Binding("up,k", "move(-1)", show=False),
        Binding("down,j", "move(1)", show=False),
        Binding("left,h", "turn(-1)", show=False),
        Binding("right,l", "turn(1)", show=False),
        Binding("i", "write", show=False),
    ]

    def __init__(self, vendors: list[Vendor], models: Callable[[str], list[Model]], purpose: str = ""):
        super().__init__()
        self.vendors, self.fetch, self.purpose = vendors, models, purpose
        start = default_agent(vendors)
        self.tab = next((i for i, v in enumerate(vendors) if v.agent == start), 0)
        self.lists: dict[str, list[Model]] = {}
        self.row = -1  # -1 is the vendor line; 0 the default model
        self.effort: dict[tuple[str, str], int] = {}  # (agent, model) → 0 for default, else level + 1
        self.message = ""

    def compose(self) -> ComposeResult:
        yield Static(id="body")
        yield Input(
            placeholder="What should it look at or keep in mind? Enter keeps it, Esc drops it", id="message"
        )

    def on_mount(self) -> None:
        self.query_one("#message", Input).can_focus = False
        self.draw()
        for vendor in self.vendors:
            if vendor.ready:
                self.run_worker(lambda a=vendor.agent: self._load(a), thread=True)

    def _load(self, agent: str) -> None:
        found = self.fetch(agent)
        self.call_from_thread(self._loaded, agent, found)

    def _loaded(self, agent: str, found: list[Model]) -> None:
        self.lists[agent] = found
        self.draw()

    # ── state ──

    @property
    def vendor(self) -> Vendor:
        return self.vendors[self.tab]

    @property
    def rows(self) -> list[Model]:
        return [DEFAULT, *self.lists.get(self.vendor.agent, ())]

    @property
    def model(self) -> Model:
        return self.rows[max(0, self.row)]

    def level(self, model: Model) -> str:
        index = self.effort.get((self.vendor.agent, model.id), 0)
        return model.efforts[index - 1] if index else ""

    # ── drawing ──

    def draw(self) -> None:
        self.query_one("#body", Static).update(self.picture())

    def picture(self) -> Text:
        t = Text(no_wrap=True, overflow="ellipsis")
        t.append("Which agent?", style=f"bold {FG}")
        t.append(f"  {self.purpose}\n" if self.purpose else "\n", style=MUTED)
        for i, v in enumerate(self.vendors):
            color = COLORS[v.agent]
            style = f"bold {BG} on {color}" if i == self.tab else color if v.ready else MUTED
            t.append(f" {v.title} ", style=style)
            t.append(" ")
        t.append("  ◂ ▸" if self.row < 0 else "", style=SOFT)
        t.append(
            f"  {self.vendor.agent}" + (f" · {self.vendor.note}" if self.vendor.note else ""), style=MUTED
        )
        t.append("\n")
        if not self.vendor.ready:
            t.append(f"  {self.vendor.agent}: {self.vendor.note}\n", style=WARN)
        else:
            self._models(t)
        if self.message:
            t.append(f"  + {self.message}\n", style=SOFT)
        t.append(
            "Tab default · ↑↓ model · ←→ vendor/reasoning · i message · Enter go · Esc no agent", style=MUTED
        )
        return t

    def _models(self, t: Text) -> None:
        rows, at = self.rows, max(0, self.row)
        top = min(max(0, at - ROWS + 2), max(0, len(rows) - ROWS))
        width = max(len(m.name) for m in rows)
        for i, m in enumerate(rows[top : top + ROWS], top):
            here = i == self.row
            t.append("▸ " if here else "  ", style=COLORS[self.vendor.agent])
            t.append(m.name.ljust(width), style=f"bold {FG}" if here else SOFT)
            if m.efforts and (here or self.level(m)):
                t.append("  reasoning ", style=MUTED)
                for level in ("", *m.efforts) if here else (self.level(m),):
                    chosen = level == self.level(m)
                    t.append(
                        f" {level or 'default'} ", style=f"bold {BG} on {FG}" if chosen and here else MUTED
                    )
            t.append("\n")
        left = len(rows) - top - ROWS
        if self.vendor.agent not in self.lists:
            t.append("  loading models…\n", style=MUTED)
        elif len(rows) == 1:
            t.append("  no model list; the default still works\n", style=MUTED)
        elif left > 0:
            t.append(f"  ↓ {left} more\n", style=MUTED)

    # ── keys ──

    def action_move(self, step: int) -> None:
        last = len(self.rows) - 1 if self.vendor.ready else -1
        self.row = min(last, max(-1, self.row + step))
        self.draw()

    def action_turn(self, step: int) -> None:
        if self.row < 0:
            self.tab = (self.tab + step) % len(self.vendors)
        else:
            key, count = (self.vendor.agent, self.model.id), len(self.model.efforts)
            self.effort[key] = min(count, max(0, self.effort.get(key, 0) + step))
        self.draw()

    def action_go(self) -> None:
        if self.vendor.ready:
            self.exit(Choice(self.vendor.agent, self.model.id, self.level(self.model), self.message))

    def action_defaults(self) -> None:
        box = self.query_one("#message", Input)
        if box.has_class("open"):
            self._close(keep=True)
        if self.vendor.ready:
            self.exit(Choice(self.vendor.agent, message=self.message))

    def action_leave(self) -> None:
        if self.query_one("#message", Input).has_class("open"):
            self._close(keep=False)
        else:
            self.exit(None)

    def action_write(self) -> None:
        box = self.query_one("#message", Input)
        box.value = self.message
        box.can_focus = True
        box.add_class("open")
        box.focus()

    def on_input_submitted(self) -> None:
        self._close(keep=True)

    def _close(self, keep: bool) -> None:
        box = self.query_one("#message", Input)
        if keep:
            self.message = box.value.strip()
        box.remove_class("open")
        self.set_focus(None)
        box.can_focus = False
        self.draw()


def pick(vendors: list[Vendor], models: Callable[[str], list[Model]], purpose: str = "") -> Choice | None:
    install()
    inline = sys.platform != "win32"  # Textual draws below the prompt everywhere else
    return AgentPicker(vendors, models, purpose).run(inline=inline, inline_no_clear=False)
