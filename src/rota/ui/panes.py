"""MonitorApp panes around the board: selection highlight, top line, status line and the row under the cards."""

from __future__ import annotations

import time
from datetime import datetime

from rich.text import Text
from textual.color import Color
from textual.widgets import Static

from ..domain.rotation import decide
from .cards import (
    current_forecast,
)
from .text import (
    countdown,
    fit,
    money,
    stale_detail,
    status_label,
)
from .theme import (
    ALERT_BAD,
    ALERT_OK,
    ALERT_WARN,
    BG,
    FG,
    MUTED,
    OK,
    PANEL,
    PROVIDER_TITLES,
    SOFT,
    WARN,
)


class BoardPanesMixin:
    """Selection highlight, top line, status line and the row under the cards of MonitorApp."""

    def update_selection(self):
        if not self.cards:
            return
        if self.selected_key not in self.cards:
            remembered = self._last_selected_by_provider.get(self.filter)
            if remembered in self.cards:
                self.selected_key = remembered
            else:
                ordered = self.ordered_keys()
                self.selected_key = ordered[0] if ordered else next(iter(self.cards), None)
        if self.selected_key in self.cards:
            self._last_selected_by_provider[self.cards[self.selected_key].data.account.provider] = (
                self.selected_key
            )
        for key, card in self.cards.items():
            card.set_class(key == self.selected_key, "-selected")
            if key == self.selected_key:
                # A faint wash of the provider colour plus a thin rule, instead of a heavy block and grey slab.
                accent = Color.parse(card.data.color)
                panel_bg = Color.parse(PANEL)
                card.styles.background = panel_bg.blend(accent, 0.10)
                card.styles.border_left = ("solid", panel_bg.blend(accent, 0.65))
                card.styles.padding = (0, 1, 0, 0)
            else:
                card.styles.background = None
                card.styles.border_left = None
                card.styles.padding = (0, 1)

    def update_top(self):
        width = self.size.width - 2
        count = sum(len(s.accounts) for s in self.visible_states())
        left = Text("◆ ROTA", style=f"bold {FG}")
        if self.demo:
            left.append("  ")
            left.append(" DEMO ", style=f"bold {BG} on {WARN}")
        pulse_visible = bool(self.pulse_view or (self.plan and (self.plan.pulse or self.plan.pulse_below)))
        alert: tuple[str, str] | None = None
        ins = self.pulse.insights if self.pulse is not None else None
        if ins is not None:
            if ins.stop is not None:
                alert = (" SLOW DOWN ", ALERT_BAD)
            elif any(bo.gap_s > 0 for bo in ins.blackouts.values()):
                alert = (" BLACKOUT ", ALERT_WARN)
            elif ins.prewarms:
                alert = (" PRE-WARM ", ALERT_OK)
        has_cost = self.pulse is not None and (self.pulse.api_total > 0 or self.pulse.today_cost > 0)
        has_alert_pill = alert is not None and not pulse_visible
        subtitle = Text("   Claude · Codex · Antigravity", style=MUTED)
        compact_subtitle = Text("")
        if has_cost:
            subtitle = Text("   ")
            if self.pulse.plan_total > 0:
                subtitle.append(
                    f"+{money(self.pulse.today_cost)} today",
                    style=f"bold {OK}" if self.pulse.today_cost > 0 else MUTED,
                )
                subtitle.append(" · ", style=MUTED)
                subtitle.append(f"{money(self.pulse.api_total)} API", style=SOFT)
                ratio = self.pulse.api_total / self.pulse.plan_total
                subtitle.append(f" ({ratio:.1f}×)", style=f"bold {OK}" if ratio >= 1 else WARN)
            else:
                subtitle.append(f"{money(self.pulse.api_total)} API", style=SOFT)
                subtitle.append(" · ", style=MUTED)
                subtitle.append(
                    f"today +{money(self.pulse.today_cost)}",
                    style=f"bold {OK}" if self.pulse.today_cost > 0 else MUTED,
                )
            compact_subtitle = Text("  ")
            compact_subtitle.append(
                f"+{money(self.pulse.today_cost)}",
                style=f"bold {OK}" if self.pulse.today_cost > 0 else SOFT,
            )
            if has_alert_pill and alert is not None:
                subtitle.append(" · ", style=MUTED)
                subtitle.append(alert[0], style=alert[1])
                compact_subtitle.append(" · ", style=MUTED)
                compact_subtitle.append(alert[0], style=alert[1])
        elif has_alert_pill and alert is not None:
            subtitle = Text("   Claude · Codex · Antigravity · ", style=MUTED)
            subtitle.append(alert[0], style=alert[1])
            compact_subtitle = Text("  ")
            compact_subtitle.append(alert[0], style=alert[1])
        right = Text()
        right.append(f"{count} accounts", style=FG)
        right.append("  ·  auto ", style=MUTED)
        right.append("ON" if self.auto else "OFF", style=f"bold {OK}" if self.auto else MUTED)
        right.append(
            f"  ·  threshold {self.policy.threshold:g}%  ·  AGY {self.policy.pool.upper()}", style=MUTED
        )
        right.append(f"  ·  {datetime.now():%H:%M}", style=MUTED)
        short_right = Text(
            f"{count} acc · auto {'ON' if self.auto else 'OFF'} · {datetime.now():%H:%M}", style=MUTED
        )
        if left.cell_len + subtitle.cell_len + right.cell_len + 2 <= width:
            left.append_text(subtitle)
        elif (
            has_cost or has_alert_pill
        ) and left.cell_len + subtitle.cell_len + short_right.cell_len + 2 <= width:
            left.append_text(subtitle)
            right = short_right
        elif (
            compact_subtitle.cell_len
            and left.cell_len + compact_subtitle.cell_len + short_right.cell_len + 2 <= width
        ):
            left.append_text(compact_subtitle)
            right = short_right
        elif left.cell_len + right.cell_len + 2 > width:
            right = short_right
        gap = max(1, width - left.cell_len - right.cell_len)
        self.query_one("#top", Static).update(fit(left + Text(" " * gap) + right, width))

    def update_status(self):
        width = self.size.width - 2
        msg_low = self.message.lower()
        copied = msg_low.startswith("copied")
        warn = not copied and any(
            word in msg_low for word in ("held", "hold", "failed", "timeout", "unverified", "not switch")
        )
        left = Text(
            ("DEMO · " if self.demo else "") + self.message,
            style=OK if copied else WARN if warn else MUTED,
        )
        right = Text()
        if self.plan and self.plan.below == 0 and self.selected_key in self.cards:
            data = self.cards[self.selected_key].data
            forecasts = [current_forecast(data, i, time.time()) for i in range(len(data.forecasts))]
            reasons = {f.reason for f in forecasts if f.minutes is None}
            if data.account.status not in {"ok", "api_key"}:
                label = status_label(data.account, time.time())
                right = Text(f"#{data.account.slot} {label} · i details · d remove", style=WARN)
            elif reasons:
                right = Text(
                    f"#{data.account.slot} {data.account.label} · " + " · ".join(sorted(reasons)), style=MUTED
                )
        room = width - left.cell_len - 2
        if right.cell_len and room >= 20:
            right = fit(right, min(right.cell_len, room), "right")
            left = fit(left, width - right.cell_len - 2) + Text("  ") + right
        self.query_one("#status", Static).update(fit(left, width))

    def update_below(self):
        """Redraw Running now, and Pulse when it sits beside it."""
        self.query_one("#running").refresh()
        self.query_one("#pulse-below").refresh()

    def account_notes(self, a) -> list[Text]:
        """What the board knows about an account's provider: sessions on an old login, and rotation."""
        now = time.time()
        notes: list[Text] = []
        ins = self.pulse.insights if self.pulse is not None else None
        mb = ins.misbilled.get(a.provider) if ins is not None else None
        st = self.stale.get(a.provider)
        if mb is not None:
            line = Text("Billing: ", style=MUTED)
            total = sum(n for _, n, _ in mb.billed)
            when = (
                f"since the switch at {datetime.fromtimestamp(mb.since):%H:%M}"
                if mb.since_switch
                else "in the last 30m"
            )
            title = PROVIDER_TITLES.get(a.provider, a.provider)
            line.append(f"{total} {title} requests {when} were billed to ", style=WARN)
            line.append(", ".join(f"{label} ({n})" for label, n, _ in mb.billed), style=f"bold {WARN}")
            line.append(f", not the active #{mb.active_slot}", style=SOFT)
            last = max(t for _, _, t in mb.billed)
            line.append(f" · last {countdown(now - last)} ago", style=MUTED)
            line.append(" → restart ", style=MUTED)
            line.append(
                stale_detail(st, now) if st is not None else "the processes started before the switch",
                style=WARN,
            )
            notes.append(line)
        elif st is not None:
            line = Text("Processes: ", style=MUTED)
            line.append(stale_detail(st, now), style=WARN)
            line.append(
                " predate switch · restart to pick up new login"
                if a.provider == "codex"
                else " predate switch · new login applies next session",
                style=SOFT,
            )
            notes.append(line)
        state = next((s for s in self.states if s.provider == a.provider), None)
        if state is not None:
            decision = decide(state, self.policy, now, self._cached_last_switch(a.provider))
            line = Text("Rotation: ", style=MUTED)
            line.append(decision.reason, style=OK if decision.target else FG)
            if decision.target:
                line.append(f"  →  #{decision.target}", style="bold")
            notes.append(line)
        return notes
