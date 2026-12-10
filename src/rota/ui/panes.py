"""MonitorApp panes around the board: selection highlight, top line, status line and details pane."""

from __future__ import annotations

import time
from datetime import datetime

from rich.text import Text
from textual.color import Color
from textual.widgets import Static

from ..domain.models import is_short_key, is_weekly_key
from ..domain.rotation import decide
from .benefits import INTERNAL_META_LABELS, card_benefits, codex_credit_detail_lines
from .cards import (
    _inactive_ultra_five_hour,
    build_card,
    current_forecast,
    early_mark,
    idle_window_clock,
    join_lines,
    reset_clock,
    shows_benefit_rows,
)
from .text import (
    ago,
    countdown,
    fit,
    money,
    pace,
    rhythm_mark,
    sparkline,
    stale_detail,
    status_label,
    trend_text,
    window_label,
    window_trend_text,
)
from .theme import (
    ACCENT,
    ALERT_BAD,
    ALERT_OK,
    ALERT_WARN,
    BENEFIT_LABEL,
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
    """Selection highlight, top line, status line and details pane of MonitorApp."""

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
        pulse_visible = bool(self.pulse_view or (self.plan and self.plan.pulse))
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
        if self.plan and self.plan.details == 0 and self.selected_key in self.cards:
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

    def update_details(self):
        details = self.query_one("#details", Static)
        if not details.display:
            return
        if self.selected_key not in self.cards:
            details.border_title = " Details "
            details.update(
                Text("Select an account with ↑/↓ to see estimate reasons and data status.", style=MUTED)
            )
            return
        data = self.cards[self.selected_key].data
        a, now = data.account, time.time()
        full = next((x for s in self.states for x in s.accounts if x.key == a.key), None)
        if full is not None and len(full.windows) != len(a.windows):  # the card may hide idle AGY buckets
            cached_full = self._full_data.get(a.key)
            if cached_full is not None and cached_full.account == full:
                data = cached_full
            else:
                samples_map = getattr(self.monitor.history, "samples_map", None)
                preloaded = samples_map(now) if samples_map is not None else None
                data = build_card(full, self.monitor.history, now, preloaded=preloaded)
                self._full_data[a.key] = data
            a = full
        width = max(10, details.content_size.width or self.size.width - 6)
        color = data.color
        fresh = a.fresh(now)
        status_tag = "ok" if fresh and a.status == "ok" else status_label(a, now)
        age_tag = ago(now - a.observed_at) if a.observed_at else "never"
        plan_part = f" · {a.plan}" if a.plan else ""
        details.border_title = (
            f" {a.provider.upper()} · #{a.slot} {a.label}{plan_part} · {status_tag} {age_tag} "
        )
        cap_hint = " · c cap" if a.provider == "codex" and not a.api_key else ""
        details.border_subtitle = f" i details{cap_hint} · d remove · s switch · u pulse "
        lines: list[Text] = []
        if a.diagnostic:
            lines.append(fit(Text(a.diagnostic, style=WARN), width))
        panel_density = self.panels[a.provider].density if a.provider in self.panels else self.density
        extra_benefits = [
            b for b in a.benefits if b.source == "meta" and b.label not in INTERNAL_META_LABELS
        ] + ([] if shows_benefit_rows(panel_density) else card_benefits(a))
        if extra_benefits:
            meta = Text()
            for idx_b, b in enumerate(extra_benefits):
                if idx_b:
                    meta.append("  ·  ", style=MUTED)
                meta.append(f"{BENEFIT_LABEL.get(b.label, b.label)} ", style=MUTED)
                meta.append(b.value, style=SOFT)
            lines.append(fit(meta, width))
        if a.provider == "agy" and self.pulse is not None and any(w.pool == "gemini" for w in a.windows):
            recent = sorted(
                ((m, c) for m, c in self.pulse.by_model.items() if m.startswith("gemini")),
                key=lambda kv: -kv[1],
            )
            note = Text("Gemini    ", style=MUTED)
            note.append(
                "shared pool · recent: " + ", ".join(m for m, _ in recent)
                if recent
                else "shared pool across Google models · no local usage recorded yet",
                style=SOFT,
            )
            lines.append(fit(note, width))
        key_width = max(9, min(18, max((Text(window_label(w)).cell_len for w in a.windows), default=0)))
        has_spark = any(len(s) >= 2 for s in data.samples)
        for i, (w, samples) in enumerate(zip(a.windows, data.samples)):
            result = current_forecast(data, i, now)
            if _inactive_ultra_five_hour(a, w):
                lines.append(
                    fit(
                        Text(
                            "5 hour: no active reset window reported (0% placeholder on Ultra)", style=MUTED
                        ),
                        width,
                    )
                )
                continue
            line = fit(Text(window_label(w), style=color), key_width)
            if has_spark:
                line.append("  ")
                line.append_text(fit(sparkline([used for _, used in samples], width=10), 10))
            if w.resets_at:
                line.append(f"  resets {reset_clock(w.resets_at)}", style=MUTED)
                if w.resets_at <= now:
                    line.append(" (passed)", style=WARN)
                elif idle_window_clock(a, w, now):
                    line.append(" (idle · starts on use)", style=MUTED)
            frac = pace(a, w, now)
            if frac is not None and w.used is not None:
                gap = w.used - frac * 100
                sign = f"+{gap:.0f}" if gap >= 0.5 else f"-{abs(gap):.0f}" if gap <= -0.5 else "0"
                line.append(f"  pace {frac * 100:.0f}%", style=MUTED)
                mine = rhythm_mark(a, w, now, data.rhythm)
                if mine is not None and abs(mine - frac) >= 0.03:
                    line.append(f" ({sign} points", style=WARN if gap > 10 else MUTED)
                    line.append(f" · rhythm {mine * 100:.0f}%", style=ACCENT)
                    line.append(")", style=WARN if gap > 10 else MUTED)
                else:
                    line.append(f" ({sign} points)", style=WARN if gap > 10 else MUTED)
            if fresh:
                step = window_trend_text(w, samples, now, None, idle=True)
                if step.plain:
                    line.append("  ")
                    line.append_text(step)
            line.append(f"  {result.reason}", style=MUTED)
            if result.intervals:
                line.append(f" · {result.intervals} intervals", style=MUTED)
            lines.append(fit(line, width))
            event = early_mark(w, data.early[i] if i < len(data.early) else None, now)
            if event is not None:
                at, scheduled, before = event
                note = fit(Text("", style=MUTED), key_width)
                note.append("  past: ", style=MUTED)
                note.append(
                    f"early usage drop observed {datetime.fromtimestamp(at):%m/%d %H:%M}"
                    f" · reset was due {datetime.fromtimestamp(scheduled):%m/%d %H:%M} · was {before:.0f}% used",
                    style=WARN,
                )
                note.append(" · historical observation", style=MUTED)
                lines.append(fit(note, width))
        if (
            a.windows
            and not any(_inactive_ultra_five_hour(a, w) for w in a.windows)
            and not any(is_short_key(w.key) for w in a.windows)
            and any(is_weekly_key(w.key) for w in a.windows)
        ):
            note = fit(Text("5 hour", style=MUTED), key_width)
            if a.plan == "Ultra":
                note.append(
                    "  no 5-hour window reported · not capped on Ultra (weekly limits govern)", style=SOFT
                )
            else:
                note.append("  no 5-hour window reported · weekly limits shown", style=SOFT)
                if a.provider == "claude" and not a.plan:
                    note.append(" · Ultra verification is not established by this response", style=MUTED)
            lines.append(fit(note, width))
        lines.extend(codex_credit_detail_lines(a, self.pulse, key_width, width))
        ins = self.pulse.insights if self.pulse is not None else None
        if ins is not None:
            b = ins.bindings.get(a.key)
            if b is not None:
                line = fit(Text("Binding", style=MUTED), key_width) + Text("  ")
                line.append(f"{b.binding} window", style=f"bold {WARN if b.binding == 'weekly' else OK}")
                line.append(
                    f" · one full 5h window uses {b.weekly_per_burst:.0f}% of the weekly window"
                    f" · {b.bursts_left:.1f} full 5h windows left",
                    style=SOFT,
                )
                if b.per_day is not None:
                    line.append(f" ({b.per_day:.1f}/day until the weekly reset)", style=MUTED)
                lines.append(fit(line, width))
            bo = ins.blackouts.get(a.provider)
            if bo is not None:
                line = fit(Text("Chain", style=MUTED), key_width) + Text("  ")
                if bo.runway_s <= 0 and bo.uncapped:
                    slots = ", ".join(f"#{s}" for s in bo.uncapped)
                    line.append(f"no 5-hour cap on {slots} · weekly headroom governs", style=OK)
                else:
                    pace_step = trend_text(bo.rate, width=None, idle=True, short=True).plain
                    line.append(
                        f"rotating every account lasts {countdown(bo.runway_s)} ({pace_step})", style=SOFT
                    )
                    if bo.uncapped:
                        slots = ", ".join(f"#{s}" for s in bo.uncapped)
                        verb = "has" if len(bo.uncapped) == 1 else "have"
                        line.append(f" · no blackout · {slots} {verb} no 5-hour window", style=OK)
                    elif bo.first_reset_s is not None:
                        line.append(f" · first 5h reset in {countdown(bo.first_reset_s)}", style=MUTED)
                        line.append(
                            f" · blackout {countdown(bo.gap_s)}"
                            if bo.gap_s > 0
                            else " · no blackout at this pace",
                            style=WARN if bo.gap_s > 0 else OK,
                        )
                lines.append(fit(line, width))
            mb = ins.misbilled.get(a.provider)
            st = self.stale.get(a.provider)
            if mb is None and st is not None:
                line = fit(Text("Processes", style=MUTED), key_width) + Text("  ")
                line.append(stale_detail(st, now), style=WARN)
                line.append(
                    " predate switch · restart to pick up new login"
                    if a.provider == "codex"
                    else " predate switch · new login applies next session",
                    style=SOFT,
                )
                lines.append(fit(line, width))
            if mb is not None:
                line = fit(Text("Billing", style=MUTED), key_width) + Text("  ")
                total = sum(n for _, n, _ in mb.billed)
                when = (
                    f"since the switch at {datetime.fromtimestamp(mb.since):%H:%M}"
                    if mb.since_switch
                    else "in the last 30m"
                )
                line.append(
                    f"{total} {PROVIDER_TITLES.get(a.provider, a.provider)} requests {when} ", style=WARN
                )
                line.append("were billed to ", style=SOFT)
                line.append(", ".join(f"{label} ({n})" for label, n, _ in mb.billed), style=f"bold {WARN}")
                line.append(f", not the active #{mb.active_slot}", style=SOFT)
                last = max(t for _, _, t in mb.billed)
                line.append(f" · last {countdown(now - last)} ago", style=MUTED)
                if st is not None:
                    line.append(" → restart ", style=MUTED)
                    line.append(stale_detail(st, now), style=WARN)
                else:
                    line.append(" → restart the Codex processes started before the switch", style=MUTED)
                lines.append(fit(line, width))
        state = next((s for s in self.states if s.provider == a.provider), None)
        if state:
            decision = decide(state, self.policy, now, self._cached_last_switch(a.provider))
            rot = fit(Text("Rotation", style=MUTED), key_width) + Text("  ")
            rot.append(decision.reason, style=OK if decision.target else FG)
            if decision.target:
                rot.append(f"  →  #{decision.target}", style=f"bold {color}")
            lines.append(fit(rot, width))
        details.update(join_lines(lines))
