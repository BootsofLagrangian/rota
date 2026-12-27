"""The Pulse panel: alerts, plan value at API prices, daily history and busiest hours."""

from __future__ import annotations

import time
from datetime import datetime

from rich.text import Text
from textual.widget import Widget

from ..domain.models import model_provider
from .cards import join_lines
from .text import ago, bar, countdown, fit, money, provider_color, short_model, split_bar, tokens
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

MODELS_LEAST, MODELS_MOST = 3, 8  # rows of the table of models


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

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.border_title = " Pulse "

    def render(self):
        try:
            app = self.app
        except Exception:
            app = None
        data = getattr(app, "pulse", None)
        full_view = bool(getattr(app, "pulse_view", False))
        self.border_subtitle = " u return to board " if full_view else " u expand "
        devices = getattr(getattr(app, "monitor", None), "devices", None)
        title = f" Pulse · {' + '.join(['here', *devices.known])} " if devices else " Pulse "
        if title != self.border_title:
            self.border_title = title
        width = max(20, self.content_size.width or 40)
        height = max(3, self.content_size.height or 20)
        if data is None:
            return Text("Collecting…", style=MUTED)
        return join_lines(self.body_lines(data, width, height))

    @staticmethod
    def rows_needed(data, width: int, room: int) -> int:
        """The fewest rows that still show everything `room` rows would: a shorter panel picks shorter variants."""
        full = [line.plain for line in PulsePanel.body_lines(data, width, room)]
        for rows in range(len(full), room):
            if [line.plain for line in PulsePanel.body_lines(data, width, rows)] == full:
                return rows
        return room

    @staticmethod
    def body_lines(data, width: int, height: int) -> list[Text]:
        """The panel's rows for this size: two columns when both halves stay readable, else one."""
        now = time.time()
        if width >= 88 and height >= 10:
            left_w = max(44, (width - 3) * 56 // 100)
            right_w = max(34, width - left_w - 3)
            compact_left = left_w < 48 or height < 14
            left_lines = PulsePanel._with_models(
                lambda top: [
                    ("now", PulsePanel._now_variants(data, left_w, now)),
                    ("money", PulsePanel._money_variants(data, left_w, compact_left, top)),
                ],
                data,
                left_w,
                height,
            )
            right_lines = _stack_pulse_blocks(
                [
                    ("days", None),
                    ("rhythm", [PulsePanel.section_rhythm(data, right_w)]),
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
            return combined
        compact = width < 48 or height < 14
        return PulsePanel._with_models(
            lambda top: [
                ("now", PulsePanel._now_variants(data, width, now)),
                ("money", PulsePanel._money_variants(data, width, compact, top)),
                ("days", None),
                ("rhythm", [PulsePanel.section_rhythm(data, width)]),
            ],
            data,
            width,
            height,
        )

    @staticmethod
    def _with_models(blocks, data, width: int, height: int) -> list[Text]:
        """The sections, and in the rows they leave the models by tokens. `blocks(top)` gives the sections, with the
        one line about the top models or, when there is a table of them, without."""
        lines = _stack_pulse_blocks(blocks(False), data, width, height)
        table = PulsePanel.section_models(data, width, height - len(lines) - 1)
        if table and lines:
            return [*lines, Text(""), *table]
        return _stack_pulse_blocks(blocks(True), data, width, height)

    @staticmethod
    def _now_variants(data, width, now):
        return [
            PulsePanel.section_now(data, width, now),
            PulsePanel.section_now(data, width, now, wrap=False),
        ]

    @staticmethod
    def _money_variants(data, width, compact, top=True):
        full = [] if compact else PulsePanel.section_money(data, width, top=top)
        return [full, PulsePanel.section_money(data, width, compact=True)]

    @staticmethod
    def section_money(data, width, compact=False, top=True):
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
        if top and data.by_model and width >= 40:
            first = sorted(data.by_model.items(), key=lambda kv: -kv[1])[:3]
            detail = Text("Top models  ", style=MUTED)
            for idx_m, (m, c) in enumerate(first):
                if idx_m:
                    detail.append(" · ", style=MUTED)
                mp = model_provider(m)
                if mp:
                    detail.append("● ", style=provider_color(mp))
                short_m = short_model(m)
                detail.append(f"{short_m} ", style=SOFT)
                detail.append(money(c), style=FG)
            lines.append(fit(detail, width))
        return lines

    @staticmethod
    def section_models(data, width: int, rows: int) -> list[Text]:
        """Which models did the work this month: all tokens, of these the ones they wrote, and their price. As many
        of the largest as fit in `rows`, up to MODELS_MOST; nothing when that would be fewer than MODELS_LEAST."""
        used = sorted(data.model_tokens.items(), key=lambda kv: -kv[1].total)
        used = [(model, t) for model, t in used if t.total > 0]
        shown = min(len(used), MODELS_MOST, rows - 1)
        if shown < len(used):  # one row says what the others come to
            shown = min(shown, rows - 2)
        if width < 44 or not used or shown < min(len(used), MODELS_LEAST):
            return []
        wide = width >= 56
        name_w = min(18, max(len(short_model(m)) + 2 for m, _ in used[:shown]))
        numbers = 8 + 9 * wide + 9
        bar_w = max(4, min(16, width - name_w - 1 - numbers))

        def row(label: Text, chart: Text, total: str, written: str, cost: str, style: str) -> Text:
            line = fit(label, name_w) + Text(" ") + fit(chart, bar_w)
            line.append(f"{total:>8}", style=style)
            if wide:
                line.append(f"{written:>9}", style=SOFT if style != MUTED else MUTED)
            return fit(line.append(f"{cost:>9}", style=MUTED), width)

        everything = sum(t.total for _, t in used)
        title = (
            Text()
            .append(f"{tokens(everything)} tokens", f"bold {PULSE_GOLD}")
            .append(" by model", f"bold {FG}")
        )
        lines = [row(title, Text(""), "all", "written", "API $", MUTED)]
        if title.cell_len > name_w + 1 + bar_w:
            return []
        lines[0] = fit(title, name_w + 1 + bar_w) + lines[0][name_w + 1 + bar_w :]
        peak = used[0][1].total
        for model, t in used[:shown]:
            family = model_provider(model)
            color = provider_color(family) if family else MUTED
            chart = split_bar(
                t.total, t.total - t.cache_read, peak, bar_w, color, dim_color=FAMILY_DIM.get(family)
            )
            label = Text().append("● ", color).append(short_model(model), SOFT)
            cost = money(data.by_model.get(model, 0.0))
            lines.append(row(label, chart, tokens(t.total), tokens(t.output), cost, f"bold {FG}"))
        rest = used[shown:]
        if rest:
            label = Text(f"  {len(rest)} more", style=MUTED)
            cost = money(sum(data.by_model.get(m, 0.0) for m, _ in rest))
            total, written = (sum(getattr(t, x) for _, t in rest) for x in ("total", "output"))
            lines.append(row(label, Text(""), tokens(total), tokens(written), cost, MUTED))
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

        Absent when nothing fired (dark board). Only what the cards cannot show: a spent window or a provider
        ahead of pace is already on its card. With `wrap`, a row too long for the panel takes two lines so its
        action is never cut off."""
        ins = data.insights
        if ins is None:
            return []
        titles = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
        name = lambda p: titles.get(p, p)  # noqa: E731
        clock = lambda at: f"{datetime.fromtimestamp(at):%H:%M}"  # noqa: E731
        rows: list[Text] = []
        if ins.stop is not None:
            t = Text().append(" SLOW DOWN ", style=ALERT_BAD)
            t.append(" late-night loop", style=SOFT)
            t.append(" → pause or /compact", style=SOFT)
            t.append(
                f" · last 30 min read ~{ins.stop.ratio:,.0f} context tokens per token written", style=MUTED
            )
            rows.append(t)
        for provider, bo in ins.blackouts.items():
            if bo.gap_s > 0 and bo.first_reset_s is not None:
                t = Text().append(" BLACKOUT ", style=ALERT_WARN)
                t.append(f" {name(provider)}", style=provider_color(provider))
                t.append(f" every account runs out in {countdown(bo.runway_s)}", style=SOFT)
                t.append(
                    f" · nothing usable {clock(now + bo.runway_s)}–{clock(now + bo.first_reset_s)} "
                    f"({countdown(bo.gap_s)})",
                    style=WARN,
                )
                rows.append(t)
        for provider, pw in ins.prewarms.items():
            t = Text().append(" PRE-WARM ", style=ALERT_OK)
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
            t = Text().append(" CACHE COLD ", style=ALERT_ROUTE)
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
