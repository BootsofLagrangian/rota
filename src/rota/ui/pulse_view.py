"""The Pulse panel: spend, plan value, live rate, weekly rhythm and daily history."""

from __future__ import annotations

import time
from datetime import datetime

from rich.text import Text
from textual.widget import Widget

from .cards import join_lines
from .text import ago, bar, countdown, fit, model_provider, money, provider_color, split_bar, tok_count
from .theme import (
    ALERT_BAD,
    ALERT_OK,
    ALERT_ROUTE,
    ALERT_WARN,
    BAD,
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


def times(ratio: float) -> str:
    """`84×`, `2.5×`: the decimal only where it still matters."""
    return f"{ratio:.0f}×" if ratio >= 10 else f"{ratio:.1f}×"


def _stack_pulse_blocks(blocks, data, width: int, height: int) -> list[Text]:
    lines: list[Text] = []
    for kind, block in blocks:
        room = height - len(lines) - (1 if lines else 0)
        if room <= 0:
            break
        if kind == "days":
            block = PulsePanel.section_days(data, width, max_rows=room)
        if not block or len(block) > room:
            continue
        if lines:
            lines.append(Text(""))
        lines.extend(block)
    return lines[:height]


class PulsePanel(Widget):
    """What the month would have cost at API rates, alerts that need a decision now, burn rhythm, per-day totals.

    Reset countdowns live on the cards, so they are not repeated here. A small panel (narrow or short) keeps
    only the numbers and the alerts: no cost split, break-even, model list, leverage or session rows."""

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
                    ("money", self.section_money(data, left_w, compact_left)),
                    ("now", self.section_now(data, left_w, now, compact_left)),
                ],
                data,
                left_w,
                height,
            )
            right_lines = _stack_pulse_blocks(
                [
                    ("days", None),
                    ("rhythm", self.section_rhythm(data, right_w)),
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
                ("money", self.section_money(data, width, compact)),
                ("now", self.section_now(data, width, now, compact)),
                ("rhythm", self.section_rhythm(data, width)),
                ("days", None),
            ],
            data,
            width,
            height,
        )
        return join_lines(lines)

    @staticmethod
    def section_money(data, width, compact=False):
        titles = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
        if not data.api_cost:
            return PulsePanel.section_plan_value(data, width, titles)
        lines = [Text(f"{data.month_label or 'This month'} · your usage at API prices", style=f"bold {FG}")]
        peak = max(data.api_cost.values()) or 1
        providers = [p for p in titles if p in data.api_cost or data.paid(p)] + [
            p for p in data.api_cost if p not in titles
        ]
        for provider in providers:
            label = fit(Text(f"● {titles.get(provider, provider)}", style=provider_color(provider)), 13)
            cost = data.api_cost.get(provider)
            paid = data.paid(provider)
            if cost is None:
                line = label + Text(" no usage logs on this machine", style=MUTED)
                lines.append(fit(line, width))
                continue
            amount = Text(f"{money(cost):>6}", style=f"bold {FG}")
            if paid:
                # Ratio first: rows are cut to the width. "100× $200/mo paid" reads as the product it is.
                ratio = cost / paid
                amount.append(f"  {times(ratio)}", style=f"bold {OK}" if ratio >= 1 else WARN)
                amount.append(f" {money(paid)}/mo paid", style=MUTED)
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
            total.append("  ", style=MUTED)
            total.append(times(data.api_total / data.plan_total), style=f"bold {OK}")
            total.append(f" {money(data.plan_total)}/mo paid", style=MUTED)
        total.append(" · today ", style=MUTED)
        total.append(f"+{money(data.today_cost)}", style=f"bold {OK}" if data.today_cost > 0 else SOFT)
        if not compact and data.month_elapsed < 0.97:
            total.append(f" · ~{money(data.projected)} by month end at this pace", style=MUTED)
        lines.append(fit(total, width))
        if compact:
            return lines
        tokens_map = getattr(data, "tokens", None) or {}
        if tokens_map:
            inp = sum(getattr(t, "input", 0.0) for t in tokens_map.values())
            cread = sum(getattr(t, "cache_read", 0.0) for t in tokens_map.values())
            cw5 = sum(getattr(t, "cache_write_5m", 0.0) for t in tokens_map.values())
            cw1 = sum(getattr(t, "cache_write_1h", 0.0) for t in tokens_map.values())
            out_tok = sum(getattr(t, "output", 0.0) for t in tokens_map.values())
            ctx_tok = inp + cread + cw5 + cw1
            all_tok = ctx_tok + out_tok
            if all_tok > 0:
                tline = Text("Tokens ", style=MUTED)
                tline.append(tok_count(all_tok), style=f"bold {FG}")
                if ctx_tok > 0:
                    hit = cread / ctx_tok * 100
                    tline.append(" · ", style=MUTED)
                    tline.append(f"{hit:.0f}%", style=OK if hit >= 70 else SOFT)
                    tline.append(" of input from cache", style=MUTED)
                tline.append(" · ", style=MUTED)
                tline.append(tok_count(out_tok), style=SOFT)
                tline.append(" output", style=MUTED)
                lines.append(fit(tline, width))
        gen, cache = sum(data.gen_cost.values()), sum(data.cache_cost.values())
        if gen or cache:
            # "new tokens" = input, output and cache writes: everything not re-read from the prompt cache.
            mix = Text("━ new tokens ", style=SOFT)
            mix.append(money(gen), style=FG)
            mix.append("  ╍ cache reads ", style=MUTED)
            mix.append(money(cache), style=SOFT)
            lines.append(fit(mix, width))
        if data.break_even is not None and data.plan_total:
            be = Text("Plan price covered ", style=MUTED)
            be.append(f"{datetime.fromtimestamp(data.break_even):%b %d %H:%M}", style=f"bold {OK}")
            be.append(" · ", style=MUTED)
            be.append(f"+{money(data.api_total - data.plan_total)}", style=f"bold {OK}")
            be.append(" since", style=MUTED)
            lines.append(fit(be, width))
        elif data.plan_total and data.api_total:
            remaining = data.plan_total - data.api_total
            pace = data.api_total / max(1e-6, data.month_elapsed) / 30.4  # USD per day
            be = Text("Plan price covered after ", style=MUTED)
            be.append(f"{money(remaining)} more", style=WARN)
            if pace > 0:
                be.append(f" · ~{remaining / pace:.1f} days at this pace", style=MUTED)
            lines.append(fit(be, width))
        if data.by_model and width >= 40:
            top = sorted(data.by_model.items(), key=lambda kv: -kv[1])[:3]
            detail = Text("Top models ", style=MUTED)
            for idx_m, (m, c) in enumerate(top):
                if idx_m:
                    detail.append("  ·  ", style=MUTED)
                mp = model_provider(m)
                if mp:
                    detail.append("● ", style=provider_color(mp))
                short_m = m.replace("claude-", "")
                detail.append(f"{short_m} ", style=SOFT)
                detail.append(money(c), style=FG)
            lines.append(fit(detail, width))
        if data.price_note:
            lines.append(fit(Text(data.price_note, style=TRACK), width))
        return lines

    @staticmethod
    def section_plan_value(data, width, titles):
        lines = [Text("Plan value used this month", style=f"bold {FG}")]
        per_provider = {}
        for row in data.values:
            if row.plan_value is None:
                continue
            spent, total = per_provider.get(row.provider, (0.0, 0.0))
            per_provider[row.provider] = (spent + (row.spent or 0.0), total + row.plan_value)
        if not per_provider:
            lines.append(
                Text("No plan price known for these accounts → set one: rota prices plan", style=MUTED)
            )
            return lines
        for provider, (spent, total) in per_provider.items():
            label = fit(Text(f"● {titles.get(provider, provider)}", style=provider_color(provider)), 13)
            amount = Text(f"{money(spent)} of {money(total)}", style=SOFT)
            bar_width = max(4, min(24, width - 13 - 1 - 2 - amount.cell_len))
            line = (
                label + Text(" ") + bar(spent / total * 100 if total else 0, bar_width) + Text("  ") + amount
            )
            lines.append(fit(line, width))
        lines.append(fit(Text("Reading local session logs to price usage at API rates…", style=MUTED), width))
        return lines

    @staticmethod
    def section_now(data, width, now, compact=False):
        """What needs a decision now, one plain sentence each: whose account, what is happening, what to do.

        Absent when nothing fired. The cost and session rows (quota value, prompt cache) only appear on a
        roomy panel."""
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
                t.append(" Late night", style=SOFT)
            # The action comes before the reason: rows are cut to the panel width.
            t.append(" → pause or /compact", style=SOFT)
            if st.recover_at:
                t.append(f" · 5h resets {clock(st.recover_at)}", style=MUTED)
            t.append(
                f" · last 30 min re-read ~{st.ratio:,.0f} tokens of context per token written", style=MUTED
            )
            rows.append(t)
        for provider, bo in ins.blackouts.items():
            if bo.gap_s > 0 and bo.first_reset_s is not None:
                t = Text(" BLACKOUT ", style=ALERT_WARN)
                t.append(f" {name(provider)}", style=provider_color(provider))
                t.append(
                    f" no account usable {clock(now + bo.runway_s)}–{clock(now + bo.first_reset_s)} "
                    f"({countdown(bo.gap_s)})",
                    style=WARN,
                )
                t.append(" → slow down or use another provider", style=SOFT)
                t.append(" · forecast at the current rate", style=MUTED)
                rows.append(t)
        if ins.failover is not None:
            # "23% ahead of even pace": used % of the binding window minus the % of its time that has passed.
            f = ins.failover
            t = Text(" SHIFT WORK ", style=ALERT_ROUTE)
            t.append(f" {name(f.hot)}", style=provider_color(f.hot))
            t.append(f" {f.hot_dev:.0f}% ahead of even pace → use ", style=SOFT)
            t.append(name(f.cool), style=provider_color(f.cool))
            if f.minutes:
                t.append(f" for ~{countdown(f.minutes * 60)}", style=SOFT)
            cool = f"{-f.cool_dev:.0f}% behind" if round(f.cool_dev) < 0 else "on even pace"
            t.append(f" · {name(f.cool)} is {cool}", style=MUTED)
            rows.append(t)
        for provider, pw in ins.prewarms.items():
            t = Text(" PRE-WARM ", style=ALERT_OK)
            t.append(f" {name(provider)}", style=provider_color(provider))
            t.append(
                f" active account out ~{clock(now + pw.active_exhaust_s)} → send one request on #{pw.slot} now",
                style=SOFT,
            )
            t.append(" · starts its 5h window early so it resets sooner", style=MUTED)
            rows.append(t)
        if not compact:
            for provider, lev in ins.leverages.items():
                t = Text(f"{name(provider)}", style=provider_color(provider))
                t.append(" last 30 min: ", style=MUTED)
                if lev.per_point is not None:
                    t.append(f"{money(lev.per_point)} at API prices per 1% of quota", style=SOFT)
                else:
                    t.append(f"{money(lev.cost_30m)} at API prices", style=SOFT)
                if lev.hit_30m is not None:
                    t.append(
                        f" · {lev.hit_30m * 100:.0f}% of input from cache",
                        style=BAD if lev.cold else MUTED,
                    )
                    if lev.cold and lev.hit_60m is not None:
                        t.append(
                            f", down from {lev.hit_60m * 100:.0f}%: context re-sent at full price", style=BAD
                        )
                rows.append(t)
            for provider, ses in ins.sessions.items():
                if ses.last_call_s > 3600:
                    continue
                t = Text(f"{name(provider)}", style=provider_color(provider))
                t.append(f" session: {ses.context_tokens / 1000:,.0f}k tokens of context", style=SOFT)
                t.append(f" · last reply {ago(ses.last_call_s)}", style=MUTED)
                if ses.ttl_left_s > 0:
                    t.append(f" · cached for {countdown(ses.ttl_left_s)} more", style=OK)
                else:
                    t.append(" · cache expired: next reply pays full price for the context", style=WARN)
                if ses.compact_saving > 0.3:
                    t.append(
                        f" · /compact cuts ~{ses.compact_saving * 100:.0f}% of input per reply", style=MUTED
                    )
                rows.append(t)
        if not rows:
            return []
        return [Text("Right now", style=f"bold {FG}")] + [fit(r, width) for r in rows[:6]]

    @staticmethod
    def section_rhythm(data, width):
        use_cost = any(data.hourly_cost)
        values = data.hourly_cost if use_cost else data.hourly
        # Without a token log the unit is quota: the sum of 5h-window increases, in % of one 5h window.
        unit = "usage at API prices" if use_cost else "% of a 5h window"
        lines = [Text(f"Last 7 days by hour · {unit}", style=f"bold {FG}")]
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
        caption = Text(f"busiest hour {peak_hour:02d}–{(peak_hour + 1) % 24:02d}h", style=PULSE_GOLD)
        if use_cost:
            caption.append(f": {money(values[peak_hour])} · ▲ now", style=MUTED)
        else:
            points = f"{data.total_points:,.1f}" if data.total_points < 10 else f"{data.total_points:,.0f}"
            caption.append(f" · total {points}% · ▲ now", style=MUTED)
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
        lines = [
            Text(
                f"{span_label} · usage at API prices"
                if use_cost
                else f"{span_label} · % of a 5h window used",
                style=f"bold {FG}",
            )
        ]
        peak = max((v for _, v in series), default=0) or 1
        splits = {label: (gen, cache) for label, gen, cache in data.daily_split} if use_cost else {}
        show_gen = use_cost and width >= 44
        bar_width = max(4, min(24, width - 5 - 1 - 1 - 7 - (10 if show_gen else 0)))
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
                f" {money(value) if use_cost else f'{value:4.0f}%':>7}",
                style=f"bold {FG}" if is_today else MUTED,
            )
            if show_gen:
                line.append(
                    f"  new {money(splits.get(label, (0.0, 0.0))[0])}", style=SOFT if is_today else MUTED
                )
            lines.append(fit(line, width))
        return lines
