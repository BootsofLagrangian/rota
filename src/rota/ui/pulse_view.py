"""The Pulse panel: alerts, plan value at API prices, daily history and busiest hours."""

from __future__ import annotations

import time
from datetime import datetime

from rich.text import Text
from textual.widget import Widget

from .cards import join_lines
from .text import ago, bar, countdown, fit, model_provider, money, provider_color, split_bar
from .theme import (
    ALERT_BAD,
    ALERT_OK,
    ALERT_ROUTE,
    ALERT_WARN,
    BLOCKS,
    FAMILY_DIM,
    FG,
    LINE,
    MUTED,
    OK,
    OK_BAR,
    PANEL,
    PULSE_GOLD,
    SOFT,
    TRACK,
    WARN,
)


def _stack_pulse_blocks(blocks, data, width: int, height: int) -> list[Text]:
    """Stack sections in priority order. Each section offers variants, fullest first; the first that fits the
    remaining rows is used, and a section with no variant that fits is left out."""
    lines: list[Text] = []
    for kind, variants in blocks:
        room = height - len(lines) - (1 if lines else 0)
        if room <= 0:
            break
        if kind == "days":
            variants = [PulsePanel.section_days(data, width, max_rows=room)]
        block = next((v for v in variants if v and len(v) <= room), None)
        if not block:
            continue
        if lines:
            lines.append(Text(""))
        lines.extend(block)
    return lines[:height]


def _wrap_alert(row: Text, width: int) -> list[Text]:
    """An alert row that does not fit goes on two lines, breaking before its action (`→ …`) so that the
    action is never cut off."""
    if row.cell_len <= width:
        return [row]
    plain = row.plain
    cut = plain.find(" → ")
    if cut > 0:
        action_end = plain.find(" · ", cut)
        if (action_end if action_end > 0 else len(plain)) <= width:
            return [fit(row, width)]  # the action fits; only trailing detail is cut
    else:
        cut = plain.rfind(" ", 0, width)
        if cut <= 0:
            return [fit(row, width)]
    head, _space, tail = row.divide([cut, cut + 1])
    return [fit(head, width), fit(Text("    ") + tail, width)]


class PulsePanel(Widget):
    """Alerts that need a decision now, what the month would have cost at API rates, per-day totals, busiest
    hours.

    Every section answers one question. Pace and reset countdowns live on the cards, so they are not repeated
    here. When rows run short, sections drop in reverse priority (alerts stay), and alerts fall back to one
    line each."""

    DEFAULT_CSS = f"""
    PulsePanel {{ height: auto; padding: 0 1; background: {PANEL}; border: round {LINE};
                  border-title-color: {PULSE_GOLD}; border-title-style: bold; border-subtitle-color: {MUTED}; }}
    """

    def __init__(self):
        super().__init__()
        self.border_title = " Pulse "

    def render(self):
        try:
            app = self.app
        except Exception:
            app = None
        data = getattr(app, "pulse", None)
        full_view = bool(getattr(app, "pulse_view", False))
        self.border_subtitle = " u return to board " if full_view else " u expand "
        width = max(20, self.content_size.width or 40)
        height = max(3, self.content_size.height or 20)
        if data is None:
            return Text("Collecting…", style=MUTED)
        now = time.time()
        if full_view and width >= 88 and height >= 10:
            left_w = max(44, (width - 3) * 56 // 100)
            right_w = max(34, width - left_w - 3)
            compact_left = left_w < 48 or height < 14
            left_lines = _stack_pulse_blocks(
                [
                    ("now", self._now_variants(data, left_w, now)),
                    ("money", self._money_variants(data, left_w, compact_left)),
                ],
                data,
                left_w,
                height,
            )
            right_lines = _stack_pulse_blocks(
                [
                    ("days", None),
                    ("rhythm", [self.section_rhythm(data, right_w)]),
                ],
                data,
                right_w,
                height,
            )
            rows = max(len(left_lines), len(right_lines))
            combined = []
            sep = Text(" │ ", style=LINE)
            for idx in range(min(height, rows)):
                l_part = fit(left_lines[idx] if idx < len(left_lines) else Text(""), left_w)
                r_part = fit(right_lines[idx] if idx < len(right_lines) else Text(""), right_w)
                combined.append(l_part + sep + r_part)
            return join_lines(combined)
        compact = width < 48 or height < 14
        lines = _stack_pulse_blocks(
            [
                ("now", self._now_variants(data, width, now)),
                ("money", self._money_variants(data, width, compact)),
                ("days", None),
                ("rhythm", [self.section_rhythm(data, width)]),
            ],
            data,
            width,
            height,
        )
        return join_lines(lines)

    @staticmethod
    def _now_variants(data, width, now):
        return [
            PulsePanel.section_now(data, width, now),
            PulsePanel.section_now(data, width, now, wrap=False),
        ]

    @staticmethod
    def _money_variants(data, width, compact):
        full = [] if compact else PulsePanel.section_money(data, width)
        return [full, PulsePanel.section_money(data, width, compact=True)]

    @staticmethod
    def section_money(data, width, compact=False):
        """Was the subscription worth it: each provider's usage priced at API rates against what it costs."""
        titles = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
        if not data.api_cost:
            return PulsePanel.section_plan_value(data, width, titles)
        lines = [Text(f"{data.month_label or 'This month'} · usage at API prices", style=f"bold {FG}")]
        peak = max(data.api_cost.values()) or 1
        providers = [p for p in titles if p in data.api_cost or data.paid(p)] + [
            p for p in data.api_cost if p not in titles
        ]
        for provider in providers:
            label = fit(Text(f"● {titles.get(provider, provider)}", style=provider_color(provider)), 13)
            cost = data.api_cost.get(provider)
            paid = data.paid(provider)
            if cost is None:
                line = label + Text(" n/a · no local token log", style=MUTED)
                lines.append(fit(line, width))
                continue
            amount = Text(f"{money(cost):>6}", style=f"bold {FG}")
            if paid:
                ratio = cost / paid
                amount.append(f" / {money(paid)}/mo", style=MUTED)
                amount.append(f"  {ratio:.1f}×", style=f"bold {OK}" if ratio >= 1 else WARN)
            bar_width = max(4, min(16, width - 13 - 1 - amount.cell_len - 2))
            chart = split_bar(
                cost,
                data.gen_cost.get(provider, 0.0),
                peak,
                bar_width,
                provider_color(provider),
                dim_color=FAMILY_DIM.get(provider),
            )
            lines.append(fit(label + Text(" ") + chart + Text("  ") + amount, width))
        total = Text("Total ", style=MUTED)
        total.append(money(data.api_total), style=f"bold {FG}")
        if data.plan_total:
            total.append(f" / {money(data.plan_total)}/mo · ", style=MUTED)
            total.append(f"{data.api_total / data.plan_total:.1f}×", style=f"bold {OK}")
        total.append(" · today ", style=MUTED)
        total.append(money(data.today_cost), style=f"bold {OK}" if data.today_cost > 0 else SOFT)
        if not compact and data.month_elapsed < 0.97:
            total.append(f" · month-end ~{money(data.projected)}", style=MUTED)
        lines.append(fit(total, width))
        if compact:
            return lines
        payoff = PulsePanel.payoff_line(data)
        if payoff is not None:
            lines.append(fit(payoff, width))
        gen, cache = sum(data.gen_cost.values()), sum(data.cache_cost.values())
        if gen + cache > 0:
            mix = Text("Spent on ", style=MUTED)
            mix.append("━ new tokens ", style=SOFT)
            mix.append(f"{gen / (gen + cache) * 100:.0f}%", style=FG)
            mix.append(" · ", style=MUTED)
            mix.append("╍ cache reads ", style=MUTED)
            mix.append(f"{cache / (gen + cache) * 100:.0f}%", style=SOFT)
            lines.append(fit(mix, width))
        if data.by_model and width >= 40:
            top = sorted(data.by_model.items(), key=lambda kv: -kv[1])[:3]
            detail = Text("Top models  ", style=MUTED)
            for idx_m, (m, c) in enumerate(top):
                if idx_m:
                    detail.append(" · ", style=MUTED)
                mp = model_provider(m)
                if mp:
                    detail.append("● ", style=provider_color(mp))
                short_m = m.replace("claude-", "").replace("gemini-", "gem-")
                detail.append(f"{short_m} ", style=SOFT)
                detail.append(money(c), style=FG)
            lines.append(fit(detail, width))
        return lines

    @staticmethod
    def payoff_line(data) -> Text | None:
        """When the month's usage passed the plan price, or how far it still is. Never a negative amount."""
        if not (data.plan_total and data.api_total):
            return None
        over = data.api_total - data.plan_total
        line = Text("Plans paid off ", style=MUTED)
        if data.break_even is not None and over >= 0:
            line.append(f"{datetime.fromtimestamp(data.break_even):%b %d %H:%M}", style=f"bold {OK}")
            line.append(" · ", style=MUTED)
            line.append(f"+{money(over)}", style=f"bold {OK}")
            line.append(" since", style=MUTED)
            return line
        if over >= 0:
            line.append("· ", style=MUTED)
            line.append(f"+{money(over)}", style=f"bold {OK}")
            line.append(" beyond the plan price", style=MUTED)
            return line
        line = Text("Plans pay off after ", style=MUTED)
        line.append(f"{money(-over)} more", style=WARN)
        per_day = data.api_total / max(1e-6, data.month_elapsed) / 30.4
        if per_day > 0:
            line.append(f" · ~{-over / per_day:.1f} days at this pace", style=MUTED)
        return line

    @staticmethod
    def section_plan_value(data, width, titles):
        lines = [Text("Subscriptions this month", style=f"bold {FG}")]
        per_provider = {}
        for row in data.values:
            if row.plan_value is None:
                continue
            spent, total = per_provider.get(row.provider, (0.0, 0.0))
            per_provider[row.provider] = (spent + (row.spent or 0.0), total + row.plan_value)
        if not per_provider:
            lines.append(Text("No plan prices known for these accounts (see pulse.PRICES)", style=MUTED))
            return lines
        for provider, (spent, total) in per_provider.items():
            label = fit(Text(f"● {titles.get(provider, provider)}", style=provider_color(provider)), 13)
            amount = Text(f"{money(spent)} / {money(total)}", style=SOFT)
            bar_width = max(4, min(24, width - 13 - 1 - 2 - amount.cell_len))
            line = (
                label + Text(" ") + bar(spent / total * 100 if total else 0, bar_width) + Text("  ") + amount
            )
            lines.append(fit(line, width))
        lines.append(fit(Text("Indexing local transcripts for API-equivalent cost…", style=MUTED), width))
        return lines

    @staticmethod
    def section_now(data, width, now, wrap=True):
        """What needs a decision now, one plain sentence each: whose account, what is happening, what to do.

        Absent when nothing fired (dark board). Rows that would only inform are not shown here. With `wrap`, a
        row too long for the panel takes two lines so its action is never cut off."""
        ins = data.insights
        if ins is None:
            return []
        titles = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
        name = lambda p: titles.get(p, p)  # noqa: E731
        clock = lambda at: f"{datetime.fromtimestamp(at):%H:%M}"  # noqa: E731
        rows: list[Text] = []
        if ins.stop is not None:
            st = ins.stop
            t = Text(" SLOW DOWN ", style=ALERT_BAD)
            if st.provider:
                t.append(f" {name(st.provider)} #{st.slot}", style=provider_color(st.provider))
                t.append(
                    f" 5h window at {st.used:.0f}%" if st.used is not None else " 5h window nearly spent"
                )
            else:
                t.append(" late-night loop", style=SOFT)
            t.append(" → pause or /compact", style=SOFT)
            if st.recover_at:
                t.append(f" · 5h resets {clock(st.recover_at)}", style=MUTED)
            t.append(f" · last 30 min read ~{st.ratio:,.0f} context tokens per token written", style=MUTED)
            rows.append(t)
        for provider, bo in ins.blackouts.items():
            if bo.gap_s > 0 and bo.first_reset_s is not None:
                t = Text(" BLACKOUT ", style=ALERT_WARN)
                t.append(f" {name(provider)}", style=provider_color(provider))
                t.append(f" every account runs out in {countdown(bo.runway_s)}", style=SOFT)
                t.append(
                    f" · nothing usable {clock(now + bo.runway_s)}–{clock(now + bo.first_reset_s)} "
                    f"({countdown(bo.gap_s)})",
                    style=WARN,
                )
                rows.append(t)
        if ins.failover is not None:
            f = ins.failover
            t = Text(" SHIFT WORK ", style=ALERT_ROUTE)
            t.append(f" {name(f.hot)}", style=provider_color(f.hot))
            t.append(" is ahead of pace", style=SOFT)
            t.append(f" → use {name(f.cool)}", style=SOFT)
            if f.minutes:
                t.append(f" for ~{countdown(f.minutes * 60)}", style=MUTED)
            rows.append(t)
        for provider, pw in ins.prewarms.items():
            t = Text(" PRE-WARM ", style=ALERT_OK)
            t.append(f" {name(provider)}", style=provider_color(provider))
            t.append(
                f" active account runs out in {countdown(pw.active_exhaust_s)} → send one request on "
                f"#{pw.slot} now to start its 5h clock",
                style=SOFT,
            )
            rows.append(t)
        for provider, ses in ins.sessions.items():
            if ses.last_call_s > 3600 or ses.ttl_left_s > 0:
                continue
            t = Text(" CACHE COLD ", style=ALERT_ROUTE)
            t.append(f" {name(provider)}", style=provider_color(provider))
            t.append(
                f" session · last reply {ago(ses.last_call_s)} · "
                f"{ses.context_tokens / 1000:,.0f}k-token context no longer cached",
                style=SOFT,
            )
            t.append(" → /compact before the next reply", style=SOFT)
            rows.append(t)
        if not rows:
            return []
        lines = [Text("Needs attention", style=f"bold {FG}")]
        for row in rows[:6]:
            lines.extend(_wrap_alert(row, width) if wrap else [fit(row, width)])
        return lines

    @staticmethod
    def section_rhythm(data, width):
        use_cost = any(data.hourly_cost)
        values = data.hourly_cost if use_cost else data.hourly
        lines = [Text("Busiest hours · last 7 days", style=f"bold {FG}")]
        if not any(values):
            lines.append(Text("No usage observed yet", style=MUTED))
            return lines
        cells = 24 if width >= 26 else 12
        series = values if cells == 24 else [values[2 * i] + values[2 * i + 1] for i in range(12)]
        peak_value = max(series) or 1
        peak_hour = max(range(24), key=lambda h: values[h])
        chart = Text()
        for i, value in enumerate(series):
            hour = i if cells == 24 else 2 * i
            is_peak = hour <= peak_hour < hour + (24 // cells)
            if value > 0:
                frac = value / peak_value
                # Restrained 3-step sequential thermal ramp (slate-blue -> seafoam-teal -> warm gold):
                heat_style = (
                    f"bold {WARN}"
                    if is_peak
                    else WARN
                    if frac >= 0.75
                    else OK_BAR
                    if frac >= 0.35
                    else "#5f78a8"
                )
                chart.append(BLOCKS[min(7, int(frac * 7.999))], style=heat_style)
            else:
                chart.append("·", style=TRACK)
        lines.append(chart)
        cur_hour = datetime.now().hour
        cur_cell = min(cells - 1, cur_hour if cells == 24 else cur_hour // 2)
        ticks = (
            ((0, "0h"), (6, "6h"), (12, "12h"), (18, "18h"), (22, "23h"))
            if cells == 24
            else ((0, "0h"), (3, "6h"), (6, "12h"), (9, "18h"))
        )
        axis_buf = [" "] * max(cells, 25 if cells == 24 else 12)
        for pos, lbl in ticks:
            if not (pos <= cur_cell < pos + len(lbl)):
                for k, ch in enumerate(lbl):
                    if pos + k < len(axis_buf):
                        axis_buf[pos + k] = ch
        axis_buf[cur_cell] = "▲"
        axis = Text()
        for ch in axis_buf:
            axis.append(ch, style=PULSE_GOLD if ch == "▲" else MUTED)
        lines.append(fit(axis, width))
        caption = Text(f"busiest {peak_hour:02d}–{(peak_hour + 1) % 24:02d}h", style=PULSE_GOLD)
        if use_cost:
            caption.append(f" · {money(values[peak_hour])} over 7 days · ▲ now", style=MUTED)
        else:
            points = f"{data.total_points:,.1f}" if data.total_points < 10 else f"{data.total_points:,.0f}"
            caption.append(f" · {points}% of 5h quota over 7 days · ▲ now", style=MUTED)
        lines.append(fit(caption, width))
        return lines

    @staticmethod
    def section_days(data, width, max_rows: int | None = None):
        if max_rows is not None and max_rows < 3:
            return []
        use_cost = any(v for _, v in data.daily_cost)
        series = data.daily_cost if use_cost else data.daily
        if not series and max_rows is not None:
            return []
        shown_series = series[-(max_rows - 1) :] if max_rows is not None and series else series
        span_label = (
            f"Last {len(shown_series)} days" if 0 < len(shown_series) < len(series) else "Last 7 days"
        )
        title = Text(
            f"{span_label} · API $ per day" if use_cost else f"{span_label} · % of 5h quota per day",
            style=f"bold {FG}",
        )
        splits = {label: (gen, cache) for label, gen, cache in data.daily_split} if use_cost else {}
        if splits:
            for legend in ("   ━ new tokens  ╍ cache reads", "   ━ new  ╍ cache"):
                if title.cell_len + len(legend) <= width:
                    title.append(legend, style=MUTED)
                    break
        lines = [title]
        peak = max((v for _, v in series), default=0) or 1
        bar_width = max(4, min(30, width - 5 - 1 - 1 - 7))
        for label, value in shown_series:
            is_today = label == "Today"
            line = fit(Text(label, style=f"bold {PULSE_GOLD}" if is_today else MUTED), 5)
            line.append(" ")
            colour = PULSE_GOLD if is_today else "#9aa5b8"
            dim_c = "#785c22" if is_today else "#484c54"
            if use_cost:
                line.append_text(
                    split_bar(
                        value, splits.get(label, (value, 0.0))[0], peak, bar_width, colour, dim_color=dim_c
                    )
                )
            else:
                fill = round(value / peak * bar_width)
                line.append("━" * fill, style=colour)
                line.append("┄" * (bar_width - fill), style=TRACK)
            line.append(
                f" {money(value) if use_cost else f'{value:4.0f}':>7}",
                style=f"bold {FG}" if is_today else MUTED,
            )
            lines.append(fit(line, width))
        return lines
