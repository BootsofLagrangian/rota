"""The Textual MonitorApp: composition, data refresh, selection, actions and the board screen."""

from __future__ import annotations

import asyncio
import math
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import ModalScreen, Screen
from textual.widgets import Footer, Static

from ..domain import credits as codex_credits
from ..domain import plans as codex_plans
from ..domain.models import ProviderState
from ..domain.rotation import Policy, decide
from ..domain.running import Running
from ..engine import aftercare
from ..engine.monitor import explain
from .cards import AccountCard, CardData, build_card, shown
from .clipboard import clean_selected_text, copy_preview_label, copy_text_everywhere
from .dialogs import (
    AccountInfoDialog,
    CreditCapDialog,
    EnrollDialog,
    RemoveDialog,
    SwitchDialog,
    _CopyScreenMixin,
    _saved_pro_tier,
    _toolbar_button,
)
from .layout import BoardLayoutMixin, Plan, ProviderPanel
from .panes import BoardPanesMixin
from .pulse_view import PulsePanel
from .running_view import RunningPanel
from .theme import ACCENT, BG, FG, MUTED, OK, PANEL, RAISED

AGENT_SCAN_S = 5
DEMO_CALL_S = 6
RUNNING_MODES = {"graph": "graph", "tree": "tree", "off": "hidden"}


class BoardScreen(_CopyScreenMixin, Screen):
    """Re-plan the layout whenever the terminal size changes."""

    def on_resize(self):
        self.app.arrange()


# ── app ────────────────────────────────────────────────────────────────────────
class MonitorApp(BoardLayoutMixin, BoardPanesMixin, App):
    TITLE = "ROTA"
    ENABLE_COMMAND_PALETTE = False
    CSS = f"""
    Screen {{ background: {BG}; color: {FG}; }}
    #top {{ height: 1; padding: 0 1; background: {PANEL}; }}
    #toolbar {{ height: 1; padding: 0 1; background: {PANEL}; }}
    #toolbar Button {{ height: 1; min-width: 0; border: none; padding: 0 1; margin: 0 1 0 0;
                      background: {PANEL}; color: {MUTED}; text-style: none; }}
    #toolbar Button:hover {{ background: {RAISED}; color: {FG}; }}
    #toolbar Button:focus {{ text-style: none; }}
    #toolbar Button.-on {{ background: {RAISED}; color: {FG}; text-style: bold; }}
    #toolbar Button.-live {{ color: {OK}; text-style: bold; }}
    #toolbar .spacer {{ width: 1fr; }}
    #board {{ height: auto; padding: 0 1; overflow-y: auto; scrollbar-size-vertical: 1; }}
    #board .column {{ width: 1fr; height: auto; margin-right: 1; }}
    #board .column.-last {{ margin-right: 0; }}
    #below {{ display: none; margin: 0 1; }}
    #below RunningPanel {{ width: 1fr; height: 100%; }}
    #below PulsePanel {{ width: 1fr; height: 100%; margin-left: 1; }}
    #status {{ height: 1; padding: 0 1; color: {MUTED}; }}
    Toast {{ width: auto; max-width: 64; padding: 0 2; margin-top: 0; background: {RAISED}; color: {FG};
             border-left: outer {OK}; }}
    Footer {{ background: {PANEL}; }}
    Footer FooterKey {{ background: {PANEL}; color: {MUTED}; }}
    Footer FooterKey .footer-key--key {{ color: {ACCENT}; background: {PANEL}; }}
    Footer FooterKey .footer-key--description {{ color: {MUTED}; }}
    """
    BINDINGS = [
        ("q", "quit", "Quit"),
        ("r", "refresh", "Refresh"),
        ("s", "switch", "Switch"),
        ("a", "auto", "Auto"),
        Binding("u", "toggle_pulse", "Pulse"),
        Binding("g", "running", "Graph"),
        ("p", "pool", "AGY pool"),
        ("f", "cycle_filter", "Filter"),
        ("n", "enroll", "Add account"),
        ("i", "inspect", "Details"),
        ("d", "remove", "Remove"),
        Binding("0", "jump_provider('all')", "All", show=False),
        Binding("1", "jump_provider('0')", "Provider 1", show=False),
        Binding("2", "jump_provider('1')", "Provider 2", show=False),
        Binding("3", "jump_provider('2')", "Provider 3", show=False),
        Binding("up,k", "move(-1)", "Account", show=False),
        Binding("down,j", "move(1)", "Account", show=False),
        Binding("left,h", "jump(-1)", "Provider", show=False),
        Binding("right,l", "jump(1)", "Provider", show=False),
        Binding("enter", "switch", "Switch", show=False),
        Binding("y", "yank", "Copy", show=False),
        Binding("c", "credit_cap", "Cap", show=False),
    ]

    MANUAL_REFRESH_COOLDOWN_S = 20.0

    def __init__(self, monitor, demo=False, interval=60, policy=None, auto=False):
        super().__init__()
        self.monitor, self.demo, self.interval = monitor, demo, interval
        if policy is not None:
            self.policy = policy
        elif demo:
            self.policy = Policy()
        else:
            saved_pool = monitor.history.get_pref("agy_pool", "gemini")
            self.policy = Policy(pool=saved_pool if saved_pool in {"all", "gemini", "3p"} else "gemini")
        self.states: list[ProviderState] = []
        if demo:
            self.filter = "all"
        else:
            saved_filter = monitor.history.get_pref("board_filter", "all")
            self.filter = (
                saved_filter if saved_filter == "all" or saved_filter in monitor.providers else "all"
            )
        self.cards: dict[str, AccountCard] = {}
        self.panels: dict[str, ProviderPanel] = {}
        self.data: dict[str, list[CardData]] = {}
        self._full_data: dict[str, CardData] = {}
        self._last_switches: dict[str, float | None] = {}
        self.layout_key = None
        self.pulse = None
        self.pulse_panel = None
        self.pulse_view: bool = False
        self.agents: Running | None = monitor.demo_running if demo else None
        self._devices = () if demo else monitor.device_state
        saved = None if demo else monitor.history.get_pref("running_panel")
        self.running_mode = saved if saved in RUNNING_MODES else "graph"
        self._looking = False
        self.stale: dict[str, aftercare.Stale] = {}  # provider → processes that predate its last switch
        self._layout_lock = asyncio.Lock()
        self._layout_gen = 0
        self.selected_key = None
        self._last_selected_by_provider: dict[str, str] = {}
        self.density = "compact"
        self.plan: Plan | None = None
        self.busy = False
        self._pending_force_refresh = False
        self._last_manual_refresh = 0.0
        self._last_copied_selection = None
        self._cap_revision = 0
        self.auto = bool(auto)
        self.message = "Preparing first lookup…"

    # ── composition ──
    def compose(self) -> ComposeResult:
        yield Static(id="top")
        with Horizontal(id="toolbar"):
            yield _toolbar_button("All", id="all", classes="-on")
            for provider in self.monitor.providers.values():
                yield _toolbar_button(provider.title, id=f"filter-{provider.id}")
            yield Static(classes="spacer")
            yield _toolbar_button("Pulse", id="pulse")
            yield _toolbar_button("auto OFF", id="auto")
            yield _toolbar_button("AGY pool ALL", id="pool")
        yield Horizontal(id="board")
        with Horizontal(id="below"):
            yield RunningPanel(id="running")
            yield PulsePanel(id="pulse-below")
        yield Static(id="status")
        yield Footer()

    def get_default_screen(self):
        return BoardScreen(id="_default")

    def on_mount(self):
        self.arrange()
        self.run_worker(self.show_snapshot(), exclusive=True, group="snapshot")
        self.refresh_data()
        self.set_interval(self.interval, self.refresh_data)
        self.set_interval(30, self.tick)
        if not self.demo:  # also while hidden: the calls keep being counted, and a device may be added
            self.look_for_agents()
            self.set_interval(AGENT_SCAN_S, self.look_for_agents)
        if self.demo and self.agents is not None:
            self.query_one(RunningPanel).follow(self.agents)
            self.set_interval(DEMO_CALL_S, self.demo_call)

    @work(exclusive=False)
    async def look_for_agents(self):
        """Processes come and go between refreshes, so they are listed every few seconds (a few ms each)."""
        if self._looking:
            return
        self._looking = True
        try:
            seen = await asyncio.to_thread(self.monitor.running, time.time())
        except Exception:
            return
        finally:
            self._looking = False
        if seen != self.agents:
            self.show_agents(seen)
        if (devices := self.monitor.device_state) != self._devices:  # the panel may come or go with them
            self._devices = devices
            self.arrange()
            if self.states:  # else the first lookup brings Pulse, with all devices
                self.run_worker(self.refresh_pulse(), exclusive=True, group="pulse")

    @property
    def sees_agents(self) -> bool:
        return self.agents is not None if self.demo else self.monitor.sees_agents

    def demo_call(self):
        self.show_agents(self.monitor.demo_call(self.agents))

    def show_agents(self, seen):
        self.agents = seen
        panel = self.query_one(RunningPanel)
        panel.follow(seen)
        if self.shows_running and self.plan is not None and self.plan.below:
            if self.make_plan(self.size.width - 2, self.size.height, self.visible_states()) != self.plan:
                self.arrange()
            panel.refresh()

    async def show_snapshot(self):
        """Paint the last run's board at once; the live refresh replaces it as soon as it lands."""
        if self.demo or self.states:
            return
        cached = await asyncio.to_thread(self.monitor.history.load_snapshot)
        if not cached or self.states:
            return
        for _ in range(100):  # the screen may still be attaching right after on_mount
            if self.query_one("#board").is_attached:
                break
            await asyncio.sleep(0.02)
        saved_at, states = cached
        if hasattr(self.monitor, "apply_codex_caps"):
            states = await asyncio.to_thread(self.monitor.apply_codex_caps, states)
        self.states = states
        await self.rebuild()
        if self.busy:
            self.status(f"Snapshot from {datetime.fromtimestamp(saved_at):%H:%M} · refreshing…")

    def tick(self):
        if getattr(self.screen, "_selecting", False):
            self.update_top()
            return
        for card in self.cards.values():
            card.refresh()
        self.update_top()
        self.update_status()
        self.update_below()

    def copy_and_announce(self, text: str) -> None:
        if not text:
            return
        copy_text_everywhere(self, text)
        preview, meta = copy_preview_label(text)
        self.clear_notifications()
        self.notify(f"Copied · {preview} ({meta})", timeout=2.2, markup=False)
        self.status(f"Copied · {preview} ({meta})")

    def on_mouse_down(self, event: events.MouseDown) -> None:
        widget, _ = self.screen.get_widget_and_offset_at(event.x, event.y)
        if widget is None or not widget.has_class("-textual-system"):
            self._last_copied_selection = None

    def on_text_selected(self, _event: events.TextSelected) -> None:
        selections = getattr(self.screen, "selections", None)
        if not selections:
            self._last_copied_selection = None
            return
        snapshot = (id(self.screen), tuple((id(w), sel) for w, sel in selections.items()))
        if snapshot == self._last_copied_selection:
            return
        text = clean_selected_text(self.screen.get_selected_text())
        if not text:
            return
        self._last_copied_selection = snapshot
        self.copy_and_announce(text)

    def action_yank(self) -> None:
        text = clean_selected_text(self.screen.get_selected_text())
        if not text:
            acct = self.selected()
            text = acct.label if acct is not None else ""
        if text:
            self.copy_and_announce(text)

    # ── data ──
    def status(self, message):
        self.message = message
        self.update_status()

    @work(exclusive=False)
    async def refresh_data(self, force: bool = False):
        if self.busy:
            return
        if self._pending_force_refresh:
            force = True
            self._pending_force_refresh = False
        if force:
            self._last_manual_refresh = time.monotonic()
        self.busy = True
        try:
            self.status("Refreshing…")
            rev_before = self._cap_revision
            self.states = await (
                asyncio.to_thread(self.monitor.refresh, True)
                if force
                else asyncio.to_thread(self.monitor.refresh)
            )
            messages = [f"{state.title}: {state.notice}" for state in self.states if state.notice]
            if self.auto:
                any_switched = False
                for state in self.states:
                    result = await asyncio.to_thread(
                        self.monitor.rotate, state.provider, self.policy, True, state
                    )
                    if result.switched or any(
                        w in result.message for w in ("hold", "not completed", "failed")
                    ):
                        messages.append(f"{state.title}: {result.message}")
                    if result.switched:
                        any_switched = True
                if any_switched:
                    rev_before = self._cap_revision
                    self.states = await asyncio.to_thread(self.monitor.refresh)
            if self._cap_revision != rev_before and hasattr(self.monitor, "apply_codex_caps"):
                self.states = await asyncio.to_thread(self.monitor.apply_codex_caps, self.states)
                if not self.demo:
                    await asyncio.to_thread(self.monitor.history.save_snapshot, self.states, time.time())
            await self.rebuild()
            self.status(
                " | ".join(messages)
                if messages
                else f"Refreshed {datetime.now():%H:%M:%S} · auto rotation {'ON' if self.auto else 'OFF'}"
            )
        except Exception as exc:
            self.status(f"Held ({type(exc).__name__}) · retrying on the next refresh")
        finally:
            if force:
                self._last_manual_refresh = time.monotonic()
            self.busy = False

    async def rebuild(self):
        """Fresh card data for every account; widgets are (re)built by relayout()."""
        await asyncio.to_thread(self.build_data)
        self.run_worker(self.refresh_pulse(), exclusive=True, group="pulse")
        self.arrange()

    @staticmethod
    def _slice_card_for_pool(full_card: CardData, pool: str) -> CardData:
        a = full_card.account
        trimmed = shown(a, pool)
        if len(trimmed.windows) == len(a.windows):
            return full_card
        keep_keys = {w.key for w in trimmed.windows}
        idx = [i for i, w in enumerate(a.windows) if w.key in keep_keys]
        return CardData(
            trimmed,
            tuple(full_card.forecasts[i] for i in idx),
            tuple(full_card.samples[i] for i in idx),
            rhythm=full_card.rhythm,
            early=tuple(full_card.early[i] for i in idx) if full_card.early else (),
        )

    def build_data(self):
        now = time.time()
        samples_map = getattr(self.monitor.history, "samples_map", None)
        preloaded = samples_map(now) if samples_map is not None else None
        existing_rhythm = (
            self.pulse.insights.rhythm if self.pulse is not None and self.pulse.insights is not None else None
        )
        if existing_rhythm and not any(existing_rhythm):
            existing_rhythm = None
        last_switches = {s.provider: self.monitor.history.last_switch(s.provider) for s in self.states}
        full_map: dict[str, CardData] = {}
        shown_map: dict[str, list[CardData]] = {}
        for state in self.states:
            cards_for_state: list[CardData] = []
            for a in state.accounts:
                full_card = build_card(a, self.monitor.history, now, preloaded=preloaded)
                if existing_rhythm is not None:
                    full_card.rhythm = existing_rhythm
                full_map[a.key] = full_card
                cards_for_state.append(self._slice_card_for_pool(full_card, self.policy.pool))
            shown_map[state.provider] = cards_for_state
        self._last_switches = last_switches
        self._full_data = full_map
        self.data = shown_map

    async def refresh_pulse(self):
        """Statistics for the Pulse column: quota history first (fast), then the transcript ledger."""
        now = time.time()
        states = self.states
        pool = self.policy.pool
        try:
            if self.pulse is None:  # first paint only: quota-based statistics are instant
                self.pulse = await asyncio.to_thread(self.monitor.pulse, states, now, 7, False, pool)
                if self.pulse_panel is not None:
                    self.pulse_panel.refresh()
                self.update_top()
            # Later refreshes keep showing the previous Pulse until the complete one is ready: swapping in an
            # interim quota-only version made the panel shrink for a frame on every refresh.
            self.pulse = await asyncio.to_thread(self.monitor.pulse, states, now, 7, True, pool)
        except Exception:
            return
        await self.scan_processes(now)
        weights = self.pulse.insights.rhythm if self.pulse.insights else None
        if weights and any(weights):
            for full_cd in self._full_data.values():
                full_cd.rhythm = weights
            for card in self.cards.values():
                if card.data.rhythm is not weights:
                    card.data.rhythm = weights
                    card._render_cache = None
                    card.refresh()
                else:
                    card._render_cache = None
                    card.refresh()
        if self.pulse_panel is not None:
            self.pulse_panel.refresh()
        self.update_top()
        self.arrange()  # the row under the cards is as tall as its content

    async def scan_processes(self, now):
        """Processes that predate each provider's last switch; shown in Running now and in account details, never as a toast."""
        if self.demo:
            return
        providers = [s.provider for s in self.states]
        try:
            switches, stale = await asyncio.to_thread(self.monitor.stale_holders, providers)
            self._last_switches.update(switches)
            self.stale = stale
        except Exception:
            self.stale = {}

    # Layout (visible_states … apply_styles) lives in BoardLayoutMixin (layout.py); the selection highlight,
    # top line, status line and the row under the cards live in BoardPanesMixin (panes.py).

    # ── selection ──
    def visual_provider_order(self) -> list[str]:
        if self.plan and self.plan.columns:
            return [p for col in self.plan.columns for p in col]
        return [s.provider for s in self.visible_states()]

    def ordered_keys(self):
        order = self.visual_provider_order()
        return [k for p in order for k, c in self.cards.items() if c.data.account.provider == p]

    def select(self, key):
        if key not in self.cards:
            return
        self.selected_key = key
        self._last_selected_by_provider[self.cards[key].data.account.provider] = key
        self.update_selection()
        self.update_below()
        self.update_status()
        self.cards[key].scroll_visible()

    def selected(self):
        card = self.cards.get(self.selected_key)
        return card.data.account if card else None

    def action_move(self, step: int):
        if self.pulse_view:
            self.pulse_view = False
            self.arrange()
            return
        keys = self.ordered_keys()
        if not keys:
            return
        index = keys.index(self.selected_key) if self.selected_key in keys else 0
        self.select(keys[(index + step) % len(keys)])

    def action_jump(self, step: int):
        if self.pulse_view:
            self.pulse_view = False
            self.arrange()
            return
        providers = [
            p
            for p in self.visual_provider_order()
            if any(c.data.account.provider == p for c in self.cards.values())
        ]
        if not providers:
            return
        current = (
            self.cards[self.selected_key].data.account.provider
            if self.selected_key in self.cards
            else providers[0]
        )
        index = providers.index(current) if current in providers else 0
        target = providers[(index + step) % len(providers)]
        remembered = self._last_selected_by_provider.get(target)
        key = (
            remembered
            if remembered in self.cards and self.cards[remembered].data.account.provider == target
            else next(k for k, c in self.cards.items() if c.data.account.provider == target)
        )
        self.select(key)

    def action_toggle_pulse(self):
        if isinstance(self.screen, ModalScreen):
            return
        self.pulse_view = not self.pulse_view
        self.arrange()

    @property
    def shows_running(self) -> bool:
        return self.sees_agents and self.running_mode != "off"

    def action_running(self):
        """Graph → tree → hidden, remembered across runs."""
        if isinstance(self.screen, ModalScreen):
            return
        if not self.sees_agents:
            self.status("Running now needs a process list, which this system does not offer")
            return
        modes = list(RUNNING_MODES)
        self.running_mode = modes[(modes.index(self.running_mode) + 1) % len(modes)]
        if not self.demo:
            self.monitor.history.set_pref("running_panel", self.running_mode)
        self.arrange()
        self.update_below()
        room = "" if not self.shows_running or self.plan.below else " · no room for it at this terminal size"
        self.status(f"Running now: {RUNNING_MODES[self.running_mode]}{room}")

    def action_jump_provider(self, target: str):
        if isinstance(self.screen, ModalScreen):
            return
        was_pulse = self.pulse_view
        self.pulse_view = False
        if target == "all":
            if self.filter != "all":
                self.filter = "all"
                if not self.demo:
                    self.monitor.history.set_pref("board_filter", self.filter)
                self.arrange()
            elif was_pulse:
                self.arrange()
            return
        provider_ids = list(self.monitor.providers)
        idx = int(target)
        if idx >= len(provider_ids):
            return
        pid = provider_ids[idx]
        need_arrange = was_pulse
        if self.filter != "all" and self.filter != pid:
            self.filter = pid
            if not self.demo:
                self.monitor.history.set_pref("board_filter", self.filter)
            need_arrange = True
        provider_keys = [d.account.key for d in self.data.get(pid, ())]
        chosen_key = self._last_selected_by_provider.get(pid)
        if chosen_key not in provider_keys:
            chosen_key = provider_keys[0] if provider_keys else None
        if chosen_key is not None:
            self.selected_key = chosen_key
            self._last_selected_by_provider[pid] = chosen_key
        if need_arrange:
            self.arrange()
        elif chosen_key in self.cards:
            self.select(chosen_key)

    # ── actions ──
    def on_button_pressed(self, event):
        bid = event.button.id or ""
        if bid == "all" or bid.startswith("filter-"):
            self.pulse_view = False
            self.filter = "all" if bid == "all" else bid[7:]
            if not self.demo:
                self.monitor.history.set_pref("board_filter", self.filter)
            self.arrange()
        elif bid == "pulse":
            self.action_toggle_pulse()
        elif bid == "auto":
            self.action_auto()
        elif bid == "pool":
            self.action_pool()

    def action_cycle_filter(self):
        self.pulse_view = False
        options = ["all", *self.monitor.providers]
        self.filter = (
            options[(options.index(self.filter) + 1) % len(options)] if self.filter in options else "all"
        )
        if not self.demo:
            self.monitor.history.set_pref("board_filter", self.filter)
        self.arrange()

    def action_refresh(self):
        if self.busy or self._pending_force_refresh:
            self.status("A refresh or switch is already running · the board updates when it finishes")
            return
        now = time.monotonic()
        if self._last_manual_refresh and now - self._last_manual_refresh < self.MANUAL_REFRESH_COOLDOWN_S:
            wait = max(1, math.ceil(self.MANUAL_REFRESH_COOLDOWN_S - (now - self._last_manual_refresh)))
            self.status(f"Refreshed just now · wait {wait}s before forcing another lookup")
            return
        self._pending_force_refresh = True
        self.refresh_data(force=True)

    def action_pool(self):
        pools = ["all", "gemini", "3p"]
        new_pool = pools[(pools.index(self.policy.pool) + 1) % 3]
        self.policy = replace(self.policy, pool=new_pool)
        if not self.demo:
            self.monitor.history.set_pref("agy_pool", new_pool)
        if self.states and all(a.key in self._full_data for s in self.states for a in s.accounts):
            self.data = {
                s.provider: [self._slice_card_for_pool(self._full_data[a.key], new_pool) for a in s.accounts]
                for s in self.states
            }
        else:
            self.build_data()
        self.run_worker(self.refresh_pulse(), exclusive=True, group="pulse")
        self.arrange()
        self.update_below()

    def action_auto(self):
        self.auto = not self.auto
        self.arrange()
        if self.auto and not self.busy and self.states:
            now = time.time()
            due = any(
                decide(s, self.policy, now, self._cached_last_switch(s.provider)).target is not None
                for s in self.states
            )
            if due:
                self.refresh_data()
                return
        self.status(f"Auto rotation {'ON · watching active quotas' if self.auto else 'OFF'}")

    @work
    async def action_switch(self):
        if self.busy:
            self.status("Wait for the current refresh/switch to finish.")
            return
        account = self.selected()
        if account is None:
            return
        if account.active:
            self.status(f"#{account.slot} {account.label} is already active · no switch needed")
            return
        if account.disabled or not account.switchable or account.status == "quarantined":
            self.status(f"#{account.slot} {account.label} is excluded or not switchable")
            return
        # Freeze refresh/auto while the user reviews the concrete destination.
        self.busy = True
        try:
            if await self.push_screen_wait(SwitchDialog(account)):
                result = await asyncio.to_thread(
                    self.monitor.manual_switch, account.provider, account.slot, account.key
                )
                self.status(result.message)
                self.states = await asyncio.to_thread(self.monitor.refresh)
                await self.rebuild()
        except Exception as exc:
            self.status(f"Switch held · {explain(exc)}")
        finally:
            self.busy = False

    def action_inspect(self):
        account = self.selected()
        if account is not None:
            account = next(
                (a for state in self.states for a in state.accounts if a.key == account.key), account
            )
            full_card = self._full_data.get(account.key)
            if full_card is None or full_card.account != account:
                now = time.time()
                samples_map = getattr(self.monitor.history, "samples_map", None)
                preloaded = samples_map(now) if samples_map is not None else None
                full_card = build_card(account, self.monitor.history, now, preloaded=preloaded)
                self._full_data[account.key] = full_card
            self.push_screen(
                AccountInfoDialog(account, full_card, pulse=self.pulse, notes=self.account_notes(account))
            )

    @work
    async def action_credit_cap(self, from_modal: bool = False):
        if isinstance(self.screen, ModalScreen) and not from_modal:
            return
        account = self.selected()
        if account is None:
            return
        account = next((a for s in self.states for a in s.accounts if a.key == account.key), account)
        if account.provider != "codex" or account.api_key:
            self.status(
                "Monthly credit cap applies to Codex subscription / Edu accounts · select a Codex slot"
            )
            return
        is_pro = codex_plans.is_pro_plan_label(account.plan)
        current_pro_tier = _saved_pro_tier(account)
        base_pro_plan: str | None = None
        codex_prov = self.monitor.providers.get("codex")
        if is_pro and not self.demo and codex_prov is not None and hasattr(codex_prov, "backend"):
            current_pro_tier, base_pro_plan = await asyncio.to_thread(
                self.monitor.codex_tier_hint, account.slot, account.identity, current_pro_tier
            )
        now = time.time()
        caps, observed = await asyncio.to_thread(self.monitor.credit_prefs)
        digest = codex_credits.identity_digest(account.identity)
        current = caps.get(digest)
        obs_day = observed.get(digest)
        auto_cycle = codex_credits.infer_credit_cycle(account, now, cap=None, observed_day=obs_day)
        result = await self.push_screen_wait(
            CreditCapDialog(
                account,
                current,
                auto_cycle,
                observed_day=obs_day,
                current_pro_tier=current_pro_tier,
            )
        )
        if result is None:
            return
        mode, cfg, pro_tier = result
        target_cap = None if mode == "clear" else cfg
        target_tier = None if mode == "clear" else pro_tier
        tier_changed = is_pro and target_tier != current_pro_tier
        if tier_changed and not self.demo and codex_prov is not None and hasattr(codex_prov, "backend"):
            try:
                await asyncio.to_thread(self.monitor.set_pro_tier, account.slot, target_tier)
            except Exception as exc:
                self.status(f"Pro tier update held · {explain(exc)}")
                return
        await asyncio.to_thread(self.monitor.save_credit_cap, account, target_cap)
        if tier_changed:
            self.states = [
                ProviderState(
                    s.provider,
                    s.title,
                    [
                        codex_plans.apply_pro_tier_to_account(a, target_tier, default_plan=base_pro_plan)
                        if a.key == account.key
                        else a
                        for a in s.accounts
                    ],
                    s.error,
                )
                for s in self.states
            ]
        self._cap_revision += 1
        if hasattr(self.monitor, "apply_codex_caps"):
            self.states = await asyncio.to_thread(self.monitor.apply_codex_caps, self.states)
            if not self.demo:
                await asyncio.to_thread(self.monitor.history.save_snapshot, self.states, time.time())
        await self.rebuild()
        parts: list[str] = []
        if tier_changed:
            auto_lbl = base_pro_plan if codex_plans.is_pro_plan_label(base_pro_plan) else "Pro"
            parts.append(f"Pro ${target_tier}" if target_tier else f"{auto_lbl} (auto)")
        if target_cap is not None:
            r_tag = (
                f"day {target_cap.reset_day} UTC"
                if target_cap.reset_day is not None
                else f"auto day {auto_cycle.reset_day} UTC"
            )
            parts.append(f"cap {target_cap.limit:,.0f} cr ({r_tag})")
        elif current is not None and target_cap is None:
            parts.append("cleared monthly cap")
        if mode == "clear" and not parts:
            self.status(f"Cleared saved Codex #{account.slot} overrides")
        elif parts:
            self.status(f"Saved Codex #{account.slot} · " + " · ".join(parts))
        else:
            self.status(f"Codex #{account.slot} unchanged")

    @work
    async def action_remove(self):
        if self.busy:
            self.status("Wait for the current refresh/switch to finish.")
            return
        account = self.selected()
        if account is None:
            return
        self.busy = True
        try:
            if await self.push_screen_wait(RemoveDialog(account)):
                message = await asyncio.to_thread(
                    self.monitor.remove_account, account.provider, account.slot, account.key
                )
                self.status(message)
                self.states = await asyncio.to_thread(self.monitor.refresh)
                await self.rebuild()
        except Exception as exc:
            self.status(f"Remove held · {explain(exc)}")
        finally:
            self.busy = False

    @work
    async def action_enroll(self):
        if self.busy:
            self.status("Wait for the current refresh/switch to finish.")
            return
        self.busy = True
        workdir: Path | None = None
        try:
            provider_id = await self.push_screen_wait(EnrollDialog(self.monitor.providers, self.demo))
            if provider_id is None:
                return
            current = provider_id.startswith("current:")
            if current:
                provider_id = provider_id.split(":", 1)[1]
            provider = self.monitor.providers[provider_id]
            if current:
                if not hasattr(provider, "register_current"):
                    self.status(f"{provider.title}: saving the current login is unavailable")
                    return
                try:
                    self.status(await asyncio.to_thread(provider.register_current))
                    self.states = await asyncio.to_thread(self.monitor.refresh)
                    await self.rebuild()
                except Exception as exc:
                    self.status(f"Save current login held · {explain(exc)}")
                return
            if not hasattr(provider, "enroll_register"):
                self.status(f"{provider.title}: this provider has no enrolment flow")
                return
            workdir = Path(tempfile.mkdtemp(prefix="rota-enroll-"))
            try:
                login = (
                    await asyncio.to_thread(provider.enroll_login, workdir)
                    if hasattr(provider, "enroll_login")
                    else None
                )
                if login is not None:
                    argv, env = login
                    with self.suspend():
                        print(f"\n── {provider.title}: sign in to the ADDITIONAL account ──")
                        print(f"   isolated profile: {workdir}  (your current login is not touched)\n")
                        code = subprocess.call(argv, env={**os.environ, **env})
                        print("\n── returning to the board… ──")
                    if code != 0:
                        self.status(f"{provider.title}: sign-in exited with code {code} · nothing registered")
                        return
                self.status(await asyncio.to_thread(provider.enroll_register, workdir))
                self.states = await asyncio.to_thread(self.monitor.refresh)
                await self.rebuild()
            except Exception as exc:
                self.status(f"Add account held · {explain(exc)}")
        finally:
            if workdir is not None:
                shutil.rmtree(workdir, ignore_errors=True)  # the temporary profile holds a credential copy
            self.busy = False
