"""The Pulse panel: estimated API cost, quota use, alerts and recent activity."""

from __future__ import annotations

import math
import time
from datetime import datetime

from rich import get_console
from rich.text import Text
from textual.widget import Widget

from .cards import join_lines
from .text import ago, countdown, fit, model_provider, money, provider_color, split_bar, tok_count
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
    OK_BAR,
    PANEL,
    PROVIDER_TITLES,
    PULSE_GOLD,
    SOFT,
    TRACK,
    WARN,
)


def _stack_pulse_blocks(blocks, data, width: int, height: int, now: float) -> list[Text]:
    lines: list[Text] = []
    for kind, block in blocks:
        room = height - len(lines) - (1 if lines else 0)
        if room <= 0:
            break
        if kind == "alerts":
            compact_money_rows = len(PulsePanel.section_money(data, width, compact=True))
            block = PulsePanel.section_now(
                data, width, now, max_rows=room, reserve_rows=compact_money_rows + 1
            )
        if kind == "days":
            block = PulsePanel.section_days(data, width, max_rows=room)
        if kind == "money" and len(block) > room:
            block = PulsePanel.section_money(data, width, compact=True)
        if kind == "recent":
            block = block[:room] if room >= 2 else []
        if not block or len(block) > room:
            continue
        if lines:
            lines.append(Text(""))
        lines.extend(block)
    return lines[:height]


class PulsePanel(Widget):
    """What the month would have cost at API rates, alerts that need a decision now, burn rhythm, per-day totals.

    A narrow or short panel leaves out the detailed cost and recent usage rows."""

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
            return Text("Loading usage…", style=MUTED)
        now = time.time()
        if full_view and width >= 88 and height >= 10:
            left_w = max(44, (width - 3) * 56 // 100)
            right_w = max(34, width - left_w - 3)
            compact_left = left_w < 48 or height < 14
            left_lines = _stack_pulse_blocks(
                [
                    ("alerts", None),
                    ("money", self.section_money(data, left_w, compact_left)),
                    ("recent", [] if compact_left else self.section_recent(data, left_w)),
                ],
                data,
                left_w,
                height,
                now,
            )
            right_lines = _stack_pulse_blocks(
                [
                    ("days", None),
                    ("rhythm", self.section_rhythm(data, right_w)),
                ],
                data,
                right_w,
                height,
                now,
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
                ("alerts", None),
                ("money", self.section_money(data, width, compact)),
                ("rhythm", self.section_rhythm(data, width)),
                ("recent", [] if compact else self.section_recent(data, width)),
                ("days", None),
            ],
            data,
            width,
            height,
            now,
        )
        return join_lines(lines)

    @staticmethod
    def section_money(data, width, compact=False):
        titles = PROVIDER_TITLES
        if not data.api_cost:
            return PulsePanel.section_plan_value(data, width, titles)
        lines = [Text(f"Estimated API cost · {data.month_label or 'this month'}", style=f"bold {FG}")]
        peak = max(data.api_cost.values()) or 1
        providers = [p for p in titles if p in data.api_cost or data.paid(p)] + [
            p for p in data.api_cost if p not in titles
        ]
        provider_rows = []
        for provider in providers:
            label = Text(f"● {titles.get(provider, provider)} · ", style=provider_color(provider))
            cost = data.api_cost.get(provider)
            paid = data.paid(provider)
            if cost is None:
                provider_rows.append((label + Text("no token records", style=MUTED), provider, cost))
                continue
            amount = Text(money(cost), style=f"bold {FG}")
            if paid:
                ratio = cost / paid
                amount.append(f" vs {money(paid)}/mo · {ratio:.1f}×", style=MUTED)
            provider_rows.append((label + amount, provider, cost))
        label_width = max(line.cell_len for line, _, cost in provider_rows if cost is not None)
        bar_width = min(16, width - label_width - 2)
        for line, provider, cost in provider_rows:
            if cost is not None and bar_width >= 4:
                line.append(" " * (label_width - line.cell_len + 2))
                line.append_text(
                    split_bar(
                        cost,
                        data.gen_cost.get(provider, 0.0),
                        peak,
                        bar_width,
                        provider_color(provider),
                        dim_color=FAMILY_DIM.get(provider),
                    )
                )
            lines.append(fit(line, width))
        total = Text(f"Total · {money(data.api_total)}", style=f"bold {FG}")
        if data.plan_total:
            total.append(
                f" vs {money(data.plan_total)}/mo plans · {data.api_total / data.plan_total:.1f}×",
                style=MUTED,
            )
        lines.append(fit(total, width))
        today = Text(f"Today · {money(data.today_cost)}", style=MUTED)
        if not compact and data.month_elapsed < 0.97:
            today.append(f" · month-end estimate {money(data.projected)}")
        lines.append(fit(today, width))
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
                    tline.append(f" · {hit:.0f}% of input from cache", style=MUTED)
                tline.append(" · output ", style=MUTED)
                tline.append(tok_count(out_tok), style=SOFT)
                lines.append(fit(tline, width))
        gen, cache = sum(data.gen_cost.values()), sum(data.cache_cost.values())
        if gen or cache:
            mix = Text("━ other tokens ", style=SOFT)
            mix.append(money(gen), style=FG)
            mix.append(" · ╍ cached input ", style=MUTED)
            mix.append(money(cache), style=SOFT)
            lines.append(fit(mix, width))
        if data.break_even is not None and data.plan_total:
            when = datetime.fromtimestamp(data.break_even)
            be = Text(f"API cost matched plans · {when:%b %d %H:%M}", style=MUTED)
            be.append(f" · {money(data.api_total - data.plan_total)} above plans now")
            lines.append(fit(be, width))
        elif data.plan_total > data.api_total > 0:
            remaining = data.plan_total - data.api_total
            pace = data.api_total / max(1e-6, data.month_elapsed) / 30.4  # USD per day
            be = Text(f"{money(remaining)} until API cost matches plans", style=MUTED)
            be.append(f" · about {remaining / pace:.1f} days at this rate")
            lines.append(fit(be, width))
        if data.by_model and width >= 40:
            top = sorted(data.by_model.items(), key=lambda kv: -kv[1])[:3]
            detail = Text("Top models · ", style=MUTED)
            for idx_m, (m, c) in enumerate(top):
                if idx_m:
                    detail.append("  ·  ", style=MUTED)
                mp = model_provider(m)
                if mp:
                    detail.append("● ", style=provider_color(mp))
                detail.append(f"{m} ", style=SOFT)
                detail.append(money(c), style=FG)
            lines.append(fit(detail, width))
        if data.price_note:
            lines.append(fit(Text(data.price_note, style=TRACK), width))
        return lines

    @staticmethod
    def section_plan_value(data, width, titles):
        lines = [Text("Plan cost scaled by quota used", style=f"bold {FG}")]
        per_provider = {}
        for row in data.values:
            if row.plan_value is None:
                continue
            spent, total = per_provider.get(row.provider, (0.0, 0.0))
            per_provider[row.provider] = (spent + (row.spent or 0.0), total + row.plan_value)
        if not per_provider:
            lines.append(fit(Text("Plan prices unavailable", style=MUTED), width))
            return lines
        provider_rows = []
        for provider, (spent, total) in per_provider.items():
            label = Text(f"● {titles.get(provider, provider)} · ", style=provider_color(provider))
            amount = Text(f"{money(spent)} of {money(total)}/mo", style=MUTED)
            provider_rows.append((label + amount, spent, total))
        label_width = max(line.cell_len for line, _, _ in provider_rows)
        bar_width = min(24, width - label_width - 2)
        for line, spent, total in provider_rows:
            if bar_width >= 4:
                line.append(" " * (label_width - line.cell_len + 2))
                line.append_text(split_bar(spent, spent, total or 1, bar_width, MUTED))
            lines.append(fit(line, width))
        lines.append(fit(Text("API cost needs local token records", style=MUTED), width))
        return lines

    @staticmethod
    def section_now(data, width, now, *, max_rows=None, reserve_rows=0):
        ins = data.insights
        if ins is None:
            return []

        def clock(at):
            return f"{datetime.fromtimestamp(at):%H:%M}"

        def name(provider):
            return PROVIDER_TITLES.get(provider, provider)

        alerts: list[Text] = []
        evidence: list[Text] = []
        if ins.stop is not None:
            st = ins.stop
            t = Text(" SLOW DOWN ", style=MUTED)
            t.stylize(ALERT_BAD)
            if st.provider:
                t.append(f" {name(st.provider)} #{st.slot}", style=provider_color(st.provider))
                t.append(f" · 5h quota {st.used:.0f}% used" if st.used is not None else " · 5h quota low")
            else:
                t.append(" All providers · little output overnight")
            t.append(" → pause or run /compact")
            if st.recover_at:
                t.append(f" · first 5h reset {clock(st.recover_at)}")
            alerts.append(t)
            ratio = (
                f"~{st.ratio:,.0f} tokens read per output token"
                if math.isfinite(st.ratio)
                else "tokens read with no output"
            )
            evidence.append(Text(f"All providers · {ratio} in 30 min", style=MUTED))
        for provider, bo in ins.blackouts.items():
            if bo.gap_s > 0 and bo.first_reset_s is not None:
                t = Text(" BLACKOUT ", style=MUTED)
                t.stylize(ALERT_WARN)
                t.append(f" {name(provider)}", style=provider_color(provider))
                t.append(f" · 5h quota may run out in {countdown(bo.runway_s)}")
                start, end = clock(now + bo.runway_s), clock(now + bo.first_reset_s)
                t.append(f" even with account switches → pause {start}–{end} ({countdown(bo.gap_s)})")
                alerts.append(t)
        if ins.failover is not None:
            f = ins.failover
            t = Text(" SHIFT WORK ", style=MUTED)
            t.stylize(ALERT_ROUTE)
            t.append(f" {name(f.hot)}", style=provider_color(f.hot))
            t.append(
                f" · quota use {f.hot_dev:.0f} percentage points above an even pace → use {name(f.cool)}"
            )
            if f.minutes:
                t.append(f" · for about {countdown(f.minutes * 60)}")
            alerts.append(t)
            t = Text(name(f.cool), style=provider_color(f.cool))
            if f.cool_dev < 0:
                t.append(f" · {-f.cool_dev:.0f} percentage points below an even pace", style=MUTED)
            else:
                t.append(" · quota use on pace", style=MUTED)
            evidence.append(t)
        for provider, pw in ins.prewarms.items():
            t = Text(" PRE-WARM ", style=MUTED)
            t.stylize(ALERT_OK)
            t.append(f" {name(provider)} #{pw.slot}", style=provider_color(provider))
            t.append(" · 5h window hasn't started → send one request now")
            t.append(f" · active account runs out in about {countdown(pw.active_exhaust_s)}")
            alerts.append(t)
        if not alerts:
            return []
        rows = [Text("Alerts", style=f"bold {FG}")]
        for index, message in enumerate((*alerts, *evidence)):
            wrapped = message.wrap(get_console(), width, overflow="fold")
            reserve = reserve_rows if index >= len(alerts) else 0
            if max_rows is not None and len(rows) + len(wrapped) + reserve > max_rows:
                break
            rows.extend(wrapped)
        return rows if len(rows) > 1 else []

    @staticmethod
    def section_recent(data, width):
        ins = data.insights
        if ins is None:
            return []
        status: list[Text] = []
        for provider, lev in ins.leverages.items():
            t = Text(PROVIDER_TITLES.get(provider, provider), style=provider_color(provider))
            if lev.per_point is not None:
                t.append(f" · {money(lev.per_point)} at API rates per 1% of quota used", style=MUTED)
            else:
                t.append(f" · {money(lev.cost_30m)} at API rates", style=MUTED)
            t.append(" · last 30 min", style=MUTED)
            status.append(t)
            if lev.hit_30m is not None:
                t = Text(PROVIDER_TITLES.get(provider, provider), style=provider_color(provider))
                t.append(f" · {lev.hit_30m:.0%} of input from cache in last 30 min", style=MUTED)
                if lev.cold and lev.hit_60m is not None:
                    t.append(f" · down from {lev.hit_60m:.0%} in prior 30 min", style=MUTED)
                status.append(t)
        for provider, ses in ins.sessions.items():
            if ses.last_call_s > 3600:
                continue
            t = Text(PROVIDER_TITLES.get(provider, provider), style=provider_color(provider))
            t.append(f" · {tok_count(ses.context_tokens)} input tokens", style=MUTED)
            t.append(f" · last reply {ago(ses.last_call_s)}", style=MUTED)
            if ses.ttl_left_s > 0:
                t.append(f" · cache likely expires in {countdown(ses.ttl_left_s)}", style=MUTED)
            else:
                t.append(" · cache likely expired, next reply may cost more", style=MUTED)
            if ses.compact_saving > 0.3:
                t.append(f" · /compact may cut input ~{ses.compact_saving:.0%}", style=MUTED)
            status.append(t)
        if not status:
            return []
        return [Text("Recent usage", style=f"bold {FG}"), *(fit(row, width) for row in status)]

    @staticmethod
    def section_rhythm(data, width):
        use_cost = any(data.hourly_cost)
        values = data.hourly_cost if use_cost else data.hourly
        metric = "API cost" if use_cost else "5h quotas used"
        lines = [fit(Text(f"{metric} by local hour · 7 days", style=f"bold {FG}"), width)]
        if not any(values):
            lines.append(Text("No usage recorded yet", style=MUTED))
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
            ((0, "00"), (6, "06"), (12, "12"), (18, "18"), (22, "23"))
            if cells == 24
            else ((0, "00"), (3, "06"), (6, "12"), (9, "18"))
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
        caption = Text(f"Busiest hour {peak_hour:02d}:00", style=PULSE_GOLD)
        if use_cost:
            caption.append(f" · {money(values[peak_hour])} · ▲ now", style=MUTED)
        else:
            lines.append(
                fit(
                    Text(
                        f"{data.total_points / 100:,.3f}".rstrip("0").rstrip(".")
                        + " full 5h quotas in 7 days",
                        style=MUTED,
                    ),
                    width,
                )
            )
            caption.append(" · ▲ now", style=MUTED)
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
                f"API cost per day · {span_label}" if use_cost else f"5h quotas used per day · {span_label}",
                style=f"bold {FG}",
            )
        ]
        peak = max((v for _, v in series), default=0) or 1
        splits = {label: (gen, cache) for label, gen, cache in data.daily_split} if use_cost else {}
        show_gen = use_cost and width >= 44
        day_rows = []
        for label, value in shown_series:
            is_today = label == "Today"
            line = Text(label, style=f"bold {PULSE_GOLD}" if is_today else MUTED)
            amount = money(value) if use_cost else f"{value / 100:,.2f}"
            line.append(f" · {amount}", style=f"bold {FG}" if is_today else MUTED)
            gen = splits.get(label, (value, 0.0))[0]
            if show_gen and label in splits:
                line.append(f" · {money(gen)} other tokens", style=MUTED)
            day_rows.append((line, value, gen, is_today))
        label_width = max((line.cell_len for line, _, _, _ in day_rows), default=0)
        bar_width = min(24, width - label_width - 2)
        for line, value, gen, is_today in day_rows:
            if bar_width >= 4:
                line.append(" " * (label_width - line.cell_len + 2))
                colour = PULSE_GOLD if is_today else "#9aa5b8"
                if use_cost:
                    dim_c = "#785c22" if is_today else "#484c54"
                    line.append_text(split_bar(value, gen, peak, bar_width, colour, dim_color=dim_c))
                else:
                    fill = round(value / peak * bar_width)
                    line.append("━" * fill, style=colour)
                    line.append("┄" * (bar_width - fill), style=TRACK)
            lines.append(fit(line, width))
        return lines
