"""Adaptive terminal board.

The layout is planned from the terminal size on every resize: provider panels are arranged in as many
columns as the width allows, then the richest card density (full → compact → dense) that still fits every
account on screen is chosen, and whatever height is left over goes to the details pane.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from rich import box
from rich.console import Console, Group
from rich.panel import Panel
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.color import Color
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widget import Widget
from textual.widgets import Button, Footer, Static

from . import insights as insight_rules
from . import procs as proc_scan
from . import pulse as pulse_stats
from .forecast import Estimate, estimate
from .models import Account, ProviderState
from .rotation import Policy, decide
from .service import explain

# ── palette ────────────────────────────────────────────────────────────────────
BG, PANEL, RAISED = "#0b0e14", "#10141b", "#171d27"
FG, SOFT, MUTED = "#e8edf4", "#b4bdcb", "#808a9c"
TRACK, LINE, CAP = "#2a3342", "#262e3b", "#3b465a"
OK, WARN, BAD, ACCENT = "#3ecf8e", "#f2b544", "#ff6b6b", "#8b95ff"
COLORS = {"claude": "#e0825a", "codex": "#4fd1b5", "agy": "#7fb3ff"}

# window key → (regular label, dense label)
PROVIDER_TITLES = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}

LABELS = {
    "fiveHour": ("5 hour", "5h"),
    "sevenDay": ("Weekly", "7d"),
    "weekly": ("Weekly", "7d"),
    "gemini-5h": ("Gemini 5h", "Gem 5h"),
    "gemini-weekly": ("Gemini weekly", "Gem 7d"),
    "3p-5h": ("Claude/GPT 5h", "C/G 5h"),
    "3p-weekly": ("Claude/GPT weekly", "C/G 7d"),
    "gemini-models": ("Gemini 5h", "Gem 5h"),  # the shared Google-model pool; a 5-hour window
}
# One glyph per coupon/credit fact (all single-cell in Rich): ¤ balance, ⟲ reset coupons, + extra usage, ◈ included.
GLYPH = {
    "Credits": "¤",
    "Credit status": "¤",
    "Reset coupons": "⟲",
    "Extra usage": "+",
    "Included credits": "◈",
}
# Benefit rows share the label column with quota windows; avoid the word "reset" there (it names the countdown).
BENEFIT_LABEL = {
    "Credits": "¤ Credits",
    "Reset coupons": "⟲ Coupons",
    "Extra usage": "+ Extra",
    "Included credits": "◈ Included",
    "Credit status": "¤ Credit",
    "Gemini models": "Gemini",
    "Gemini pool covers": "Gemini covers",
    "Claude and GPT models": "Claude/GPT covers",
}
RATIO = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)")
# roomy = compact lines plus coupon/credit/plan rows and breathing room; it soaks up spare height in a row.
DENSITIES = ("full", "roomy", "compact", "dense", "micro")
MIN_INNER = {"full": 66, "roomy": 44, "compact": 44, "dense": 24, "micro": 16}
MICRO_NAME = 12  # longest account name on a one-line micro card
PANEL_MAX = 72  # beyond this a panel column only stretches whitespace; the surplus becomes the Pulse column
PULSE_MIN = 42
BLOCKS = "▁▂▃▄▅▆▇█"


# ── formatting helpers ─────────────────────────────────────────────────────────
def duration(seconds):
    minutes = max(0, int(seconds // 60))
    if minutes >= 1440:
        return f"{minutes // 1440}d {minutes % 1440 // 60}h"
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def countdown(seconds):
    minutes = max(0, int(seconds // 60))
    if minutes >= 1440:
        return f"{minutes // 1440}d{minutes % 1440 // 60}h"
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def stale_detail(st, now):
    """'app-server daemon pid 11211 (up 2d3h) + 9 clients': what predates the switch."""
    parts = []
    d = st.daemon
    if d is not None:
        parts.append(f"app-server daemon pid {d.pid} (up {countdown(now - d.started)})")
    if st.clients:
        parts.append(
            f"{st.clients} {PROVIDER_TITLES.get(st.provider, st.provider)} process{'es' if st.clients > 1 else ''}"
        )
    return " + ".join(parts) if parts else "no process"


def ago(seconds):
    s = max(0, int(seconds))
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60}m ago"
    return f"{s // 3600}h {s % 3600 // 60:02d}m ago"


def provider_color(provider):
    return COLORS.get(provider, ACCENT)


def usage_color(used):
    return BAD if used >= 90 else WARN if used >= 70 else OK


def window_label(window, dense=False):
    pair = LABELS.get(window.key)
    if pair:
        return pair[1] if dense else pair[0]
    key = window.key.split(":", 1)[-1]
    if window.label == window.key and "-" in key:  # raw upstream bucket id such as "argon-5h"
        name, _, period = key.rpartition("-")
        period = {"5h": "5h", "weekly": "weekly" if not dense else "7d"}.get(period, period)
        return f"{name[:3].title()} {period}" if dense else f"{name.title()} {period}"
    return window.label[:6] if dense else window.label


def fit(text: Text, width: int, align="left") -> Text:
    width = max(0, width)
    t = text.copy()
    t.no_wrap, t.overflow = True, "ellipsis"
    t.truncate(width, overflow="ellipsis")
    gap = width - t.cell_len
    if gap > 0:
        (t.pad_left if align == "right" else t.pad_right)(gap)
    return t


window_length = insight_rules.window_length
pace = insight_rules.pace
trend = insight_rules.ewma_rate


def rhythm_mark(account, window, now, weights):
    """Pace tick by the user's own hour-of-week spending over 30 days (None without that history)."""
    length = window_length(account, window)
    if not length or not weights or window.resets_at is None or window.resets_at <= now:
        return None
    return insight_rules.rhythm_pace(weights, window.resets_at - length, window.resets_at, now)


def trend_text(rate, width=6, idle=False):
    """Growth arrow; flat windows stay blank on cards (idle=False) and read "→ idle" in the details pane."""
    if rate is None or (abs(rate) < 1 and not idle):
        return fit(Text(""), width)
    if rate >= 1:
        t = Text(f"↗ {rate:.0f}%/h", style=WARN if rate >= 20 else SOFT)
    elif rate <= -30:
        t = Text("↘ reset", style=OK)
    elif rate <= -1:
        t = Text(f"↘ {abs(rate):.0f}%/h", style=OK)
    else:
        t = Text("→ idle", style=MUTED)
    return fit(t, width, "right")


def bar(used, width, mark=None, rhythm=None):
    """Usage bar with a faint end cap so the 100% point is always visible. `mark` (0..1) is the linear pace tick
    `┃`; `rhythm` (0..1) is the pace by your own weekly rhythm, drawn as `╎` where it differs."""
    width = max(2, width)
    span = width - 1  # last cell is the cap
    if used is None:
        return Text("┄" * span, style=TRACK) + Text("┤", style=CAP)
    fill = round(min(100, max(0, used)) / 100 * span)
    t = Text("━" * fill, style=usage_color(used))
    t.append("┄" * (span - fill), style=TRACK)
    if rhythm is not None and span >= 8:
        index = min(span - 1, max(0, round(rhythm * span) - 1))
        t = t[:index] + Text("╎", style=ACCENT) + t[index + 1 :]
    if mark is not None and span >= 5:
        index = min(span - 1, max(0, round(mark * span) - 1))
        tick = Text("┃", style=f"bold {FG}")
        t = t[:index] + tick + t[index + 1 :]
    t.append("┫" if fill >= span else "┤", style=usage_color(used) if fill >= span else CAP)
    return t


def percent(used, decimals=False):
    if used is None:
        return Text("  n/a" if decimals else " n/a", style=MUTED)
    return Text(f"{used:5.1f}%" if decimals else f"{used:3.0f}%", style=usage_color(used))


def forecast_text(result: Estimate | None, long=False):
    if result is None or result.minutes is None:
        return Text("—", style=MUTED)
    return Text(
        f"≈ {duration(result.minutes * 60)}" if long else f"≈{countdown(result.minutes * 60)}", style="bold"
    )


def sparkline(values, width=24):
    values = values[-width:]
    if len(values) < 2:
        return Text("")
    t = Text()
    for v in values:
        t.append(BLOCKS[min(7, max(0, int(v / 100 * 8)))], style=usage_color(v))
    return t


# ── card model & renderers ─────────────────────────────────────────────────────
@dataclass
class CardData:
    account: Account
    forecasts: tuple[Estimate, ...]
    samples: tuple[tuple[tuple[float, float], ...], ...]
    rhythm: list[float] | None = None  # 168 hour-of-week weights for the rhythm pace tick
    early: tuple[tuple[float, float, float] | None, ...] = ()  # per window: latest off-schedule reset

    @property
    def color(self):
        return provider_color(self.account.provider)


def shown(account: Account, pool: str = "all") -> Account:
    """The windows an AGY card shows. Gemini is what Antigravity is used for, so the Claude/GPT buckets are
    optional: with pool "all" they appear only once they carry usage, `p` (pool gemini / 3p) forces one side.
    The details pane always lists every window."""
    if account.provider != "agy" or not account.windows:
        return account
    gemini = [w for w in account.windows if w.pool == "gemini"]
    other = [w for w in account.windows if w.pool != "gemini"]
    if pool == "gemini":
        keep = gemini or other
    elif pool == "3p":
        keep = other or gemini
    else:
        keep = gemini + (other if not gemini or any((w.used or 0) > 0 for w in other) else [])
    return account if len(keep) == len(account.windows) else replace(account, windows=tuple(keep))


def build_card(account, history, now) -> CardData:
    forecasts, samples, early = [], [], []
    lookup = getattr(history, "early_reset", None)
    for w in account.windows:
        s = history.samples(account.key, w.key, now)
        samples.append(tuple((sample[0], sample[1]) for sample in s))
        forecasts.append(estimate(account, w, s, now))
        early.append(lookup(account.key, w.key, now) if lookup else None)
    return CardData(account, tuple(forecasts), tuple(samples), early=tuple(early))


def cycle_len(window) -> float:
    key = window.key.split(":", 1)[-1]
    return 5 * 3600.0 if key in insight_rules.SHORT_KEYS or key.endswith("5h") else 7 * 86400.0


def early_mark(window, event, now):
    """The off-schedule reset that started this window's current cycle, or None once a scheduled reset has
    passed since. `event` is (at, scheduled, used_before) from the history."""
    if not event:
        return None
    start = (window.resets_at if window.resets_at else now) - cycle_len(window)
    return event if event[0] >= start - 900 else None


def off_schedule(data: CardData, index, now) -> bool:
    event = data.early[index] if index < len(data.early) else None
    return early_mark(data.account.windows[index], event, now) is not None


def reset_glyph(data: CardData, index, now) -> Text:
    """↺ for a window on its normal schedule, ↯ when its current cycle began with an off-schedule reset."""
    return Text("↯", style=WARN) if off_schedule(data, index, now) else Text("↺", style=MUTED)


def dense_pairs(inner):
    return (inner - 1) // 2 >= 16


def shows_benefit_rows(density):
    return density in {"full", "roomy"}


def micro_label(window) -> str:
    """`5h` `7d` `G5h` `G7d` `CG5h`: the dense label with its spaces squeezed out."""
    return window_label(window, dense=True).replace("Gem ", "G").replace("C/G ", "CG").replace(" ", "")


def micro_pct(window) -> str:
    return "n/a" if window.used is None else f"{window.used:.0f}%"


def micro_rows(account, width) -> list[list[int]]:
    """Window indices per line of a micro card. Line 0 carries the name; the windows join it when they all fit
    after a name of at least MICRO_NAME cells, otherwise they flow onto the following lines. Each window takes
    `label pct%` plus one cell kept for the off-schedule mark, so the height never depends on the history."""
    chunks = [len(micro_label(w)) + 1 + len(micro_pct(w)) + 1 for w in account.windows]
    if not chunks:
        return [[]]
    name = 5 + min(len(display_name(account.label, "micro")), MICRO_NAME)
    if name + 1 + sum(chunks) + len(chunks) - 1 <= width:
        return [list(range(len(chunks)))]
    rows, row, used = [[]], [], 0
    for i, c in enumerate(chunks):
        if row and used + 1 + c > width:
            rows.append(row)
            row, used = [], 0
        row.append(i)
        used += c + (1 if used else 0)
    rows.append(row)
    return rows


def card_height(account, density, inner=80):
    n = len(account.windows)
    if density == "micro":
        return len(micro_rows(account, inner))
    if density == "dense":
        return 1 + (math.ceil(n / 2) if dense_pairs(inner) else n)
    if density == "compact":
        return 1 + max(1, n)
    rows = sum(
        1 for b in account.benefits if b.source != "meta"
    )  # plan/coverage facts live in the details pane
    return 1 + max(1, n) + rows  # roomy and full: one row per coupon / credit fact


def label_column(account, density):
    labels = [Text(window_label(w)).cell_len for w in account.windows]
    if shows_benefit_rows(density):
        labels += [
            Text(BENEFIT_LABEL.get(b.label, b.label)).cell_len for b in account.benefits if b.source != "meta"
        ]
    return min(18, max(labels, default=0))


def benefit_line(benefit, label_width, width, density):
    """A coupon / credit / plan fact rendered on the same grid as a quota window; `a / b` values get a bar."""
    line = fit(Text(BENEFIT_LABEL.get(benefit.label, benefit.label), style=MUTED), label_width)
    line.append(" ")
    match = RATIO.match(benefit.value)
    if match and float(match.group(2)) > 0:
        used = float(match.group(1)) / float(match.group(2)) * 100
        bar_width = max(4, min(36 if density != "full" else 40, width - label_width - 1 - 1 - 4 - 2 - 24))
        line.append_text(bar(used, bar_width))
        line.append(" ")
        line.append_text(percent(used))
        line.append("  ")
        line.append(benefit.value, style=SOFT)
    else:
        line.append(benefit.value, style=SOFT)
    return fit(line, width)


def panel_height(state, density, inner=80, frame=True):
    """Rows a provider panel takes: the round frame costs two, the frameless title rule one."""
    chrome = 2 if frame else 1
    if state.error or not state.accounts:
        return chrome + 1
    gaps = len(state.accounts) - 1 if density in {"full", "roomy"} else 0
    return chrome + gaps + sum(card_height(a, density, inner) for a in state.accounts)


def display_name(label, density):
    if "@" not in label or density == "full":
        return label
    local, _, domain = label.partition("@")
    return local if density in {"dense", "micro"} or len(label) > 26 else f"{local}@{domain}"


BRIEF_ORDER = {"Credits": 0, "Extra usage": 1, "Included credits": 2, "Credit status": 3, "Reset coupons": 4}


def brief_parts(benefits) -> list[str]:
    """Each coupon/credit fact as glyph + value ("¤ 41,851", "⟲ 2"), most important first (credits before
    coupons), for the header of a compact or dense card where no benefit rows exist."""
    facts = sorted(
        (b for b in benefits if b.label != "Auth" and b.source != "meta"),
        key=lambda b: BRIEF_ORDER.get(b.label, 9),
    )
    parts = []
    for b in facts:
        value = b.value.split(" · ")[0].strip()
        if b.label == "Credits":
            try:
                value = f"{float(value):,.0f}"
            except ValueError:
                pass
        elif b.label == "Reset coupons":
            match = re.match(r"\s*(\d+)", value)
            value = match.group(1) if match else value
        parts.append(f"{GLYPH.get(b.label, b.label.lower())} {value}")
    return parts


def header_line(data: CardData, width, density, now):
    a, color = data.account, data.color
    fresh = a.fresh(now)
    marker = "●" if a.active else "◇" if a.api_key else "◌" if not fresh else "○"
    name = Text(f"{marker} ", style=color if a.active else MUTED)
    name.append(f"#{a.slot} {display_name(a.label, density)}", style=f"bold {color}" if a.active else FG)
    flags = []
    if a.disabled:
        flags.append(("excluded", WARN))
    if a.api_key:
        flags.append(("API key", MUTED))
    elif not fresh:
        when = ago(now - a.observed_at) if a.observed_at else "never observed"
        flags.append((f"{a.status} · {when}", WARN))
    elif density != "dense":
        flags.append((ago(now - a.observed_at), MUTED))

    def left_part(with_plan: bool, min_name: int | None = None) -> Text:
        tail = Text()
        if a.plan and with_plan:
            tail.append("  ")
            tail.append(f" {a.plan} ", style=f"{FG} on {LINE}")
        if a.active:
            tail.append("  ")
            tail.append(" ACTIVE ", style=f"bold {BG} on {color}")
        for text, style in flags:
            if tail.cell_len + name.cell_len + 2 + Text(text).cell_len > width:
                break
            tail.append("  ")
            tail.append(text, style=style)
        name_width = min(name.cell_len, max(8, width - tail.cell_len))
        if min_name is not None:
            name_width = min(name_width, max(8, min_name))
        return fit(name, name_width) + tail

    left = left_part(True)
    parts = brief_parts(a.benefits) if density in {"compact", "dense"} else []
    if parts:
        # Credits and coupons are worth a header slot when the card has no benefit rows. If the first fact does
        # not fit, the plan badge gives way (the plan is in the details), then the name shrinks, so even a
        # 30-cell card keeps its credit balance in view.
        variants = [(True, None), (False, None), (False, 8)] if a.plan else [(True, None), (True, 8)]
        best = None  # (priority of the top fact shown, variant index, -facts shown) → lower wins
        for index, (with_plan, min_name) in enumerate(variants):
            candidate = left_part(with_plan, min_name)
            room = width - candidate.cell_len - 2
            shown: list[str] = []
            for rank, part in enumerate(parts):  # a lower-priority fact that fits beats none at all
                if Text(" · ".join([*shown, part])).cell_len <= room:
                    shown.append(part)
                    if len(shown) == 1:
                        top = rank
            if shown:
                score = (top, index, -len(shown))
                if best is None or score < best[0]:
                    best = (score, candidate, Text(" · ".join(shown), style=MUTED))
        if best is not None:
            _score, candidate, right = best
            return fit(candidate, width - right.cell_len - 2) + Text("  ") + right
    return fit(left, width)


def window_line(data: CardData, index, width, density, now):
    a, w, result = data.account, data.account.windows[index], data.forecasts[index]
    label_width = label_column(a, density)
    line = fit(Text(window_label(w), style=MUTED), label_width)
    if density == "full":  # roomy falls through to the compact line below
        reset = Text()
        if w.resets_at is None:
            reset.append("no reset time", style=MUTED)
        elif w.resets_at <= now:
            reset.append("reset passed · refresh", style=WARN)
        else:
            reset.append_text(reset_glyph(data, index, now))
            reset.append(" ")
            reset.append(f"{duration(w.resets_at - now):>7}")
            reset.append(f" · {datetime.fromtimestamp(w.resets_at):%m/%d %H:%M}", style=MUTED)
        forecast = forecast_text(result, long=True)
        rate = trend(data.samples[index], now)
        show_trend = width - label_width - 1 - 1 - 6 - 2 - 24 - 2 - 9 - 10 >= 8
        bar_width = width - label_width - 1 - 1 - 6 - 2 - 24 - 2 - 9 - (10 if show_trend else 0)
        bar_width = max(8, min(40, bar_width))
        line.append(" ")
        line.append_text(bar(w.used, bar_width, pace(a, w, now), rhythm_mark(a, w, now, data.rhythm)))
        line.append(" ")
        line.append_text(percent(w.used, decimals=True))
        if show_trend:
            line.append("  ")
            line.append_text(trend_text(rate, 8))
        line.append("  ")
        line.append_text(fit(reset, 24))
        line.append("  ")
        line.append_text(fit(forecast, 9, "right"))
        return fit(line, width)
    # compact: optional segments are dropped from the right when the column is tight.
    fixed = label_width + 1 + 1 + 4
    show_reset = width - fixed - 9 >= 6
    flag = not show_reset and off_schedule(data, index, now)  # no room for the countdown: keep the mark
    fixed += 1 if flag else 0
    show_forecast = show_reset and width - fixed - 9 - 9 >= 8
    rate = trend(data.samples[index], now)
    show_trend = show_forecast and rate is not None and width - fixed - 9 - 9 - 9 >= 10
    bar_width = (
        width - fixed - (9 if show_reset else 0) - (9 if show_forecast else 0) - (9 if show_trend else 0)
    )
    bar_width = max(4, min(36, bar_width))
    line.append(" ")
    line.append_text(bar(w.used, bar_width, pace(a, w, now), rhythm_mark(a, w, now, data.rhythm)))
    line.append(" ")
    line.append_text(percent(w.used))
    if flag:
        line.append("↯", style=WARN)
    if show_trend:
        line.append("  ")
        line.append_text(trend_text(rate, 7))
    if show_reset:
        line.append("  ")
        if w.resets_at is None:
            line.append_text(fit(Text("no reset", style=MUTED), 7))
        elif w.resets_at <= now:
            line.append_text(fit(Text("passed", style=WARN), 7))
        else:
            reset = reset_glyph(data, index, now)
            reset.append(f"{countdown(w.resets_at - now):>6}")
            line.append_text(fit(reset, 7))
    if show_forecast:
        line.append("  ")
        line.append_text(fit(forecast_text(result), 7, "right"))
    return fit(line, width)


def dense_chunk(data: CardData, index, width, now):
    w = data.account.windows[index]
    label_width = min(6, max(Text(window_label(x, dense=True)).cell_len for x in data.account.windows))
    show_reset = width >= 23 + label_width
    # Too narrow for the countdown: an off-schedule cycle still gets its one-cell mark after the percent.
    flag = not show_reset and off_schedule(data, index, now)
    bar_width = max(
        3, min(24, width - label_width - 1 - 1 - 4 - (8 if show_reset else 0) - (1 if flag else 0))
    )
    chunk = fit(Text(window_label(w, dense=True), style=MUTED), label_width)
    chunk.append(" ")
    chunk.append_text(
        bar(w.used, bar_width, pace(data.account, w, now), rhythm_mark(data.account, w, now, data.rhythm))
    )
    chunk.append(" ")
    chunk.append_text(percent(w.used))
    if flag:
        chunk.append("↯", style=WARN)
    if show_reset and w.resets_at is not None:
        reset = Text(" ") + reset_glyph(data, index, now)
        if w.resets_at > now:
            reset.append(f"{countdown(w.resets_at - now):>6}", style=FG)
        else:
            reset.append("  past", style=WARN)
        chunk.append_text(reset)
    return fit(chunk, width)


def micro_lines(data: CardData, width, now) -> list[Text]:
    """One line per account when the terminal is tiny: marker, slot, name, then `5h 92% 7d 71%` with the
    usage colours and the ↯ mark doing the work the bars do elsewhere. Active is the filled marker, stale the
    dotted one, API keys the diamond; the plan badge and countdowns live in the details pane."""
    a, color = data.account, data.color
    fresh = a.fresh(now)
    marker = "●" if a.active else "◇" if a.api_key else "◌" if not fresh else "○"
    name = Text(f"{marker} ", style=color if a.active else MUTED)
    name.append(f"#{a.slot} {display_name(a.label, 'micro')}", style=f"bold {color}" if a.active else FG)

    def chunk(i: int) -> Text:
        w = a.windows[i]
        t = Text(micro_label(w) + " ", style=MUTED)
        t.append(micro_pct(w), style=MUTED if w.used is None else usage_color(w.used))
        t.append("↯" if off_schedule(data, i, now) else " ", style=WARN)
        return t

    def row(indices) -> Text:
        out = Text()
        for n, i in enumerate(indices):
            if n:
                out.append(" ")
            out.append_text(chunk(i))
        return out

    rows = micro_rows(a, width)
    first = row(rows[0])
    parts = brief_parts(a.benefits)  # `¤ 126`: the Codex balance rides along whenever a slot is left
    if rows[0]:
        line = fit(name, width - first.cell_len - 1) + Text(" ") + first
        slack = width - (name.cell_len + 1 + first.cell_len)
        if parts and slack >= Text(parts[0]).cell_len + 2:
            line = fit(name, width - first.cell_len - 1 - Text(parts[0]).cell_len - 2) + Text(" ") + first
            line.append("  ")
            line.append(parts[0], style=MUTED)
    else:
        tail = Text()
        if not a.windows:
            tail.append("API key" if a.api_key else "no quota data", style=MUTED)
        if parts and name.cell_len + 2 + Text(parts[0]).cell_len <= width:
            tail = Text(parts[0], style=MUTED)
        line = fit(name, width - tail.cell_len - (1 if tail.cell_len else 0))
        if tail.cell_len:
            line.append(" ")
            line.append_text(tail)
    lines = [fit(line, width)]
    lines.extend(fit(row(indices), width) for indices in rows[1:])
    return lines


def card_lines(data: CardData, width, density, now) -> list[Text]:
    a = data.account
    width = max(8, width)
    if density == "micro":
        return micro_lines(data, width, now)
    lines = [header_line(data, width, density, now)]
    if density == "dense":
        if not dense_pairs(width):
            lines.extend(dense_chunk(data, i, width, now) for i in range(len(a.windows)))
            return lines
        half = (width - 1) // 2
        for i in range(0, len(a.windows), 2):
            if i + 1 < len(a.windows):
                lines.append(
                    dense_chunk(data, i, half, now)
                    + Text(" ")
                    + dense_chunk(data, i + 1, width - half - 1, now)
                )
            else:
                lines.append(dense_chunk(data, i, width, now))
        return lines
    if a.windows:
        lines.extend(window_line(data, i, width, density, now) for i in range(len(a.windows)))
    else:
        note = "No subscription quota · API key account" if a.api_key else "Waiting for quota data"
        lines.append(fit(Text(note, style=MUTED), width))
    if shows_benefit_rows(density):
        label_width = label_column(a, density)
        lines.extend(benefit_line(b, label_width, width, density) for b in a.benefits if b.source != "meta")
    return lines


def join_lines(lines):
    out = Text(no_wrap=True, overflow="crop")
    for i, line in enumerate(lines):
        if i:
            out.append("\n")
        out.append_text(line)
    return out


# ── widgets ────────────────────────────────────────────────────────────────────
class AccountCard(Widget):
    DEFAULT_CSS = """
    AccountCard { height: auto; padding: 0 1; }
    AccountCard.-selected { }
    """

    def __init__(self, data: CardData):
        super().__init__(classes="card")
        self.data = data

    def render(self):
        width = self.content_size.width or self.size.width or 40
        density = getattr(self.parent, "density", None) or self.app.density
        return join_lines(card_lines(self.data, width, density, time.time()))

    def on_click(self):
        self.app.select(self.data.account.key)


def split_bar(total, generation, peak, width, color):
    """Bar whose solid part is generation $ and whose dim part is cache-read $, scaled against `peak`."""
    width = max(2, width)
    fill = round(total / peak * width) if peak else 0
    gen_fill = min(fill, round(generation / peak * width)) if peak else 0
    t = Text("━" * gen_fill, style=color)
    t.append("╍" * (fill - gen_fill), style=Color.parse(PANEL).blend(Color.parse(color), 0.55).hex)
    t.append("┄" * (width - fill), style=TRACK)
    return t


def money(value):
    if value >= 10_000:
        return f"${value / 1000:,.1f}k"
    return f"${value:,.0f}" if value >= 10 else f"${value:,.1f}"


class PulsePanel(Widget):
    """What the month would have cost at API rates, alerts that need a decision now, burn rhythm, per-day totals.

    Reset countdowns live on the cards, so they are not repeated here. A small panel (narrow or short) keeps
    only the numbers and the alerts: no cost split, break-even, model list, leverage or session rows."""

    DEFAULT_CSS = f"""
    PulsePanel {{ height: auto; padding: 0 1; background: {PANEL}; border: round {LINE};
                  border-title-color: {ACCENT}; border-title-style: bold; border-subtitle-color: {MUTED}; }}
    """

    def __init__(self):
        super().__init__()
        self.border_title = " Pulse "

    def render(self):
        data = getattr(self.app, "pulse", None)
        width = max(20, self.content_size.width or 40)
        height = max(3, self.content_size.height or 20)
        if data is None:
            return Text("Collecting…", style=MUTED)
        now = time.time()
        compact = width < 60 or height < 16
        sections = [
            self.section_money(data, width, compact),
            self.section_now(data, width, now, compact),
            self.section_rhythm(data, width),
            self.section_days(data, width),
        ]
        lines: list[Text] = []
        for block in sections:
            if not block:
                continue
            room = height - len(lines) - (1 if lines else 0)
            if len(block) > room:
                continue
            if lines:
                lines.append(Text(""))
            lines.extend(block)
        return join_lines(lines[:height])

    @staticmethod
    def section_money(data, width, compact=False):
        titles = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
        if not data.api_cost:
            return PulsePanel.section_plan_value(data, width, titles)
        lines = [Text(f"{data.month_label or 'This month'} · billed as API it would be", style=f"bold {FG}")]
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
                amount.append(f"  vs {money(paid)}/mo", style=MUTED)
                amount.append(f"  {ratio:.1f}×", style=f"bold {OK}" if ratio >= 1 else WARN)
            bar_width = max(4, min(16, width - 13 - 1 - amount.cell_len - 2))
            chart = split_bar(
                cost, data.gen_cost.get(provider, 0.0), peak, bar_width, provider_color(provider)
            )
            lines.append(fit(label + Text(" ") + chart + Text("  ") + amount, width))
        total = Text("≈ ", style=MUTED)
        total.append(money(data.api_total), style=f"bold {FG}")
        if data.plan_total:
            total.append(f" vs {money(data.plan_total)}/mo paid · ", style=MUTED)
            total.append(f"{data.api_total / data.plan_total:.1f}×", style=f"bold {OK}")
        if data.month_elapsed < 0.97:
            total.append(f" · month pace {money(data.projected)}", style=MUTED)
        lines.append(fit(total, width))
        if compact:
            return lines
        gen, cache = sum(data.gen_cost.values()), sum(data.cache_cost.values())
        if gen or cache:
            mix = Text("━ generation ", style=SOFT)
            mix.append(money(gen), style=FG)
            mix.append("   ╍ cache reads ", style=MUTED)
            mix.append(money(cache), style=SOFT)
            lines.append(fit(mix, width))
        if data.break_even is not None and data.plan_total:
            be = Text("Break-even ", style=MUTED)
            be.append(f"{datetime.fromtimestamp(data.break_even):%b %d %H:%M}", style=f"bold {OK}")
            be.append(" · since then ", style=MUTED)
            be.append(f"+{money(data.api_total - data.plan_total)}", style=f"bold {OK}")
            be.append(f" · today +{money(data.today_cost)}", style=MUTED)
            lines.append(fit(be, width))
        elif data.plan_total and data.api_total:
            remaining = data.plan_total - data.api_total
            pace = data.api_total / max(1e-6, data.month_elapsed) / 30.4  # USD per day
            be = Text("Break-even ", style=MUTED)
            be.append(f"{money(remaining)} to go", style=WARN)
            if pace > 0:
                be.append(f" · ≈ {remaining / pace:.1f} days at this pace", style=MUTED)
            lines.append(fit(be, width))
        if data.by_model and width >= 40:
            top = sorted(data.by_model.items(), key=lambda kv: -kv[1])[:3]
            detail = Text("  ·  ".join(f"{m.replace('claude-', '')} {money(c)}" for m, c in top), style=MUTED)
            lines.append(fit(detail, width))
        if data.price_note:
            lines.append(fit(Text(data.price_note, style=TRACK), width))
        return lines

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
    def section_now(data, width, now, compact=False):
        """Alerts that need a decision now, one terse row each; absent when nothing fired. The leverage and
        session rows (quota-point value, cache state) only appear on a roomy panel."""
        ins = data.insights
        if ins is None:
            return []
        titles = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
        name = lambda p: titles.get(p, p)  # noqa: E731
        clock = lambda at: f"{datetime.fromtimestamp(at):%H:%M}"  # noqa: E731
        rows: list[Text] = []
        if ins.stop is not None:
            t = Text("STOP? ", style=f"bold {BAD}")
            t.append(f"{ins.stop.reason} · {ins.stop.ratio:,.0f} read tok per output tok", style=SOFT)
            if ins.stop.recover_at:
                t.append(f" · 5h back {clock(ins.stop.recover_at)}", style=MUTED)
            rows.append(t)
        for provider, bo in ins.blackouts.items():
            if bo.gap_s > 0 and bo.first_reset_s is not None:
                t = Text(f"BLACKOUT {name(provider)} ", style=f"bold {WARN}")
                t.append(
                    f"{clock(now + bo.runway_s)}–{clock(now + bo.first_reset_s)} ({countdown(bo.gap_s)})",
                    style=WARN,
                )
                t.append(f" · every account locked in {countdown(bo.runway_s)}", style=SOFT)
                rows.append(t)
        if ins.failover is not None:
            f = ins.failover
            t = Text("ROUTE ", style=f"bold {ACCENT}")
            t.append(f"{name(f.hot)} +{f.hot_dev:.0f} pt, {name(f.cool)} {f.cool_dev:.0f} pt", style=SOFT)
            if f.minutes:
                t.append(f" → {name(f.cool)} for ~{countdown(f.minutes * 60)}", style=MUTED)
            rows.append(t)
        for provider, pw in ins.prewarms.items():
            t = Text(f"PRE-WARM {name(provider)} ", style=f"bold {OK}")
            t.append(f"active out in {countdown(pw.active_exhaust_s)} → ping #{pw.slot} now", style=SOFT)
            rows.append(t)
        if not compact:
            for provider, lev in ins.leverages.items():
                t = Text(f"{name(provider)} ", style=provider_color(provider))
                if lev.per_point is not None:
                    t.append(f"{money(lev.per_point)}/quota pt", style=SOFT)
                else:
                    t.append(f"{money(lev.cost_30m)} API in 30m", style=SOFT)
                if lev.hit_30m is not None:
                    t.append(f" · cache {lev.hit_30m * 100:.0f}%", style=BAD if lev.cold else MUTED)
                    if lev.cold and lev.hit_60m is not None:
                        t.append(f" (was {lev.hit_60m * 100:.0f}%) → cold context", style=BAD)
                rows.append(t)
            for provider, ses in ins.sessions.items():
                if ses.last_call_s > 3600:
                    continue
                t = Text(f"{name(provider)} ", style=provider_color(provider))
                t.append(f"ctx {ses.context_tokens / 1000:,.0f}k", style=SOFT)
                t.append(f" · last {countdown(ses.last_call_s)} ago", style=MUTED)
                if ses.ttl_left_s > 0:
                    t.append(f" · TTL {countdown(ses.ttl_left_s)}", style=OK)
                else:
                    t.append(" · cache expired", style=WARN)
                if ses.compact_saving > 0.3:
                    t.append(f" · /compact −{ses.compact_saving * 100:.0f}%", style=MUTED)
                rows.append(t)
        if not rows:
            return []
        return [Text("Right now", style=f"bold {FG}")] + [fit(r, width) for r in rows[:6]]

    @staticmethod
    def section_rhythm(data, width):
        use_cost = any(data.hourly_cost)
        values = data.hourly_cost if use_cost else data.hourly
        lines = [Text("Last 7 days · when you burn it, by local hour", style=f"bold {FG}")]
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
                chart.append(
                    BLOCKS[min(7, int(value / peak_value * 7.999))], style=ACCENT if is_peak else SOFT
                )
            else:
                chart.append("·", style=TRACK)
        lines.append(chart)
        lines.append(
            fit(Text("0h    6h    12h   18h   23h" if cells == 24 else "0h  6h  12h 18h", style=TRACK), width)
        )
        caption = Text(f"peak {peak_hour:02d}–{(peak_hour + 1) % 24:02d}h", style=ACCENT)
        if use_cost:
            caption.append(f" · {money(values[peak_hour])} in that hour over the week", style=MUTED)
        else:
            points = f"{data.total_points:,.1f}" if data.total_points < 10 else f"{data.total_points:,.0f}"
            caption.append(f" · {points} quota points this week", style=MUTED)
        lines.append(fit(caption, width))
        return lines

    @staticmethod
    def section_days(data, width):
        use_cost = any(v for _, v in data.daily_cost)
        series = data.daily_cost if use_cost else data.daily
        lines = [
            Text(
                "Last 7 days · API $ per day" if use_cost else "Last 7 days · quota points per day",
                style=f"bold {FG}",
            )
        ]
        peak = max((v for _, v in series), default=0) or 1
        splits = {label: (gen, cache) for label, gen, cache in data.daily_split} if use_cost else {}
        show_gen = use_cost and width >= 44
        bar_width = max(4, min(24, width - 5 - 1 - 1 - 7 - (10 if show_gen else 0)))
        for label, value in series:
            line = fit(Text(label, style=SOFT if label == "Today" else MUTED), 5)
            line.append(" ")
            colour = ACCENT if label == "Today" else SOFT
            if use_cost:
                line.append_text(
                    split_bar(value, splits.get(label, (value, 0.0))[0], peak, bar_width, colour)
                )
            else:
                fill = round(value / peak * bar_width)
                line.append("━" * fill, style=colour)
                line.append("┄" * (bar_width - fill), style=TRACK)
            line.append(f" {money(value) if use_cost else f'{value:4.0f}':>7}", style=MUTED)
            if show_gen:
                line.append(f"  gen {money(splits.get(label, (0.0, 0.0))[0])}", style=TRACK)
            lines.append(fit(line, width))
        return lines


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


class SwitchDialog(ModalScreen[bool]):
    CSS = f"""
    SwitchDialog {{ align: center middle; background: {BG} 70%; }}
    #dialog {{ width: 90%; max-width: 66; height: auto; padding: 1 2; background: {PANEL}; border: round {ACCENT};
              border-title-style: bold; }}
    #dialog Horizontal {{ height: 3; margin-top: 1; align-horizontal: right; }}
    #dialog Button {{ margin-left: 2; min-width: 10; }}
    """

    def __init__(self, account):
        super().__init__()
        self.account = account

    def compose(self):
        a, color = self.account, provider_color(self.account.provider)
        body = Text()
        body.append(f"{a.provider.upper()}  →  ", style=MUTED)
        body.append(f"#{a.slot} {a.label}\n\n", style=f"bold {color}")
        body.append("The default login for this provider will switch to the account above.\n")
        body.append("Running CLIs may need a restart to pick it up.", style=MUTED)
        if a.api_key:
            body.append("\n\nAPI key account · usage may incur separate charges.", style=WARN)
        with Vertical(id="dialog") as dialog:
            dialog.border_title = " Switch account "
            dialog.styles.border = ("round", color)
            dialog.styles.border_title_color = color
            yield Static(body)
            with Horizontal():
                yield Button("Cancel", id="cancel")
                yield Button("Switch", id="confirm", variant="success")

    def on_button_pressed(self, event):
        self.dismiss(event.button.id == "confirm")

    def key_escape(self):
        self.dismiss(False)


class EnrollDialog(ModalScreen[str | None]):
    """Pick the provider to add an account for."""

    CSS = f"""
    EnrollDialog {{ align: center middle; background: {BG} 70%; }}
    #enroll {{ width: 90%; max-width: 70; height: auto; padding: 1 2; background: {PANEL}; border: round {ACCENT};
              border-title-style: bold; border-title-color: {ACCENT}; }}
    #enroll Horizontal {{ height: 3; margin-top: 1; }}
    #enroll Button {{ margin-right: 2; min-width: 10; }}
    """

    def __init__(self, providers, demo=False):
        super().__init__()
        self.providers = providers
        self.demo = demo

    def compose(self):
        body = Text()
        body.append("Sign in to an additional account without touching your current login.\n\n", style=FG)
        body.append(
            "The login runs in a throw-away profile directory (CLAUDE_CONFIG_DIR / CODEX_HOME / agy --gemini_dir).\n"
            "The board hands you the terminal for the sign-in, registers the result with CCSwap or aswap,\n"
            "deletes the temporary profile, and comes back. Your active account stays exactly as it is.",
            style=MUTED,
        )
        if self.demo:
            body.append("\n\nDEMO · adds a synthetic account, no sign-in.", style=WARN)
        with Vertical(id="enroll") as box:
            box.border_title = " Add account "
            yield Static(body)
            with Horizontal():
                for provider in self.providers.values():
                    button = Button(provider.title, id=f"enroll-{provider.id}")
                    button.styles.color = provider_color(provider.id)
                    yield button
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event):
        bid = event.button.id or ""
        self.dismiss(bid[7:] if bid.startswith("enroll-") else None)

    def key_escape(self):
        self.dismiss(None)


class BoardScreen(Screen):
    """Re-plan the layout whenever the terminal size changes."""

    def on_resize(self):
        self.app.arrange()


@dataclass(frozen=True)
class Plan:
    cols: int
    density: str  # base density every panel can at least use
    board: int  # board region height
    details: int  # details pane height (0 = hidden)
    columns: tuple[tuple[str, ...], ...] = ()  # provider ids stacked per column (masonry)
    heights: tuple[tuple[str, int], ...] = ()  # panel height at the base density
    inner: int = 40  # usable text width inside a panel
    stack: int = 0  # tallest column = height every column is stretched to
    pulse: int = 0  # width of the Pulse column (0 = none)
    colw: int = 0  # fixed panel column width when a Pulse column takes the surplus (0 = share equally)
    chrome: int = 4  # rows taken by top line, toolbar, status line and footer (2 when toolbar+footer hide)
    fits: bool = True  # every account is on the board without scrolling
    frame: bool = True  # round frame around each panel; False keeps only the title rule on top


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


# ── app ────────────────────────────────────────────────────────────────────────
class MonitorApp(App):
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
    #details {{ display: none; height: 6; margin: 0 1; padding: 0 1; border: round {LINE};
               border-title-color: {MUTED}; border-subtitle-color: {TRACK}; }}
    #status {{ height: 1; padding: 0 1; color: {MUTED}; }}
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
        ("p", "pool", "AGY pool"),
        ("f", "cycle_filter", "Filter"),
        ("n", "enroll", "Add account"),
        Binding("up,k", "move(-1)", "Account", show=False),
        Binding("down,j", "move(1)", "Account", show=False),
        Binding("left,h", "jump(-1)", "Provider", show=False),
        Binding("right,l", "jump(1)", "Provider", show=False),
        Binding("enter", "switch", "Switch", show=False),
    ]

    def __init__(self, monitor, demo=False, interval=60, policy=None):
        super().__init__()
        self.monitor, self.demo, self.interval = monitor, demo, interval
        self.policy = policy or Policy()
        self.states: list[ProviderState] = []
        self.filter = "all"
        self.cards: dict[str, AccountCard] = {}
        self.panels: dict[str, ProviderPanel] = {}
        self.data: dict[str, list[CardData]] = {}
        self.layout_key = None
        self.pulse = None
        self.pulse_panel = None
        self.stale: dict[str, proc_scan.Stale] = {}  # provider → processes that predate its last switch
        self._layout_lock = asyncio.Lock()
        self._layout_gen = 0
        self.selected_key = None
        self.density = "compact"
        self.plan: Plan | None = None
        self.busy = False
        self.auto = False
        self.message = "Preparing first lookup…"

    # ── composition ──
    def compose(self) -> ComposeResult:
        yield Static(id="top")
        with Horizontal(id="toolbar"):
            yield Button("All", id="all", classes="-on")
            for provider in self.monitor.providers.values():
                yield Button(provider.title, id=f"filter-{provider.id}")
            yield Static(classes="spacer")
            yield Button("auto OFF", id="auto")
            yield Button("AGY pool ALL", id="pool")
        yield Horizontal(id="board")
        yield Static(id="details")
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
        self.states = states
        await self.rebuild()
        if self.busy:
            self.status(f"Snapshot from {datetime.fromtimestamp(saved_at):%H:%M} · refreshing…")

    def tick(self):
        for card in self.cards.values():
            card.refresh()
        self.update_top()

    # ── data ──
    def status(self, message):
        self.message = message
        self.update_status()

    @work(exclusive=False)
    async def refresh_data(self):
        if self.busy:
            return
        self.busy = True
        try:
            self.status("Refreshing…")
            self.states = await asyncio.to_thread(self.monitor.refresh)
            messages = []
            if self.auto:
                for state in self.states:
                    result = await asyncio.to_thread(self.monitor.rotate, state.provider, self.policy, True)
                    messages.append(f"{state.title}: {result.message}")
                self.states = await asyncio.to_thread(self.monitor.refresh)
            await self.rebuild()
            self.status(
                " | ".join(messages)
                if messages
                else f"Refreshed {datetime.now():%H:%M:%S} · auto rotation {'ON' if self.auto else 'OFF'}"
            )
        except Exception as exc:
            self.status(f"Held ({type(exc).__name__}) · retrying on the next refresh")
        finally:
            self.busy = False

    async def rebuild(self):
        """Fresh card data for every account; widgets are (re)built by relayout()."""
        self.build_data()
        self.run_worker(self.refresh_pulse(), exclusive=True, group="pulse")
        self.arrange()

    def build_data(self):
        now = time.time()
        self.data = {
            state.provider: [
                build_card(shown(a, self.policy.pool), self.monitor.history, now) for a in state.accounts
            ]
            for state in self.states
        }

    async def refresh_pulse(self):
        """Statistics for the Pulse column: quota history first (fast), then the transcript ledger."""
        now = time.time()
        states, history, ledger = self.states, self.monitor.history, self.monitor.ledger
        try:
            if self.pulse is None:  # first paint only: quota-based statistics are instant
                self.pulse = await asyncio.to_thread(
                    pulse_stats.compute, states, history, now, 7, None, self.monitor.prices
                )
                if self.pulse_panel is not None:
                    self.pulse_panel.refresh()
            # Later refreshes keep showing the previous Pulse until the complete one is ready: swapping in an
            # interim quota-only version made the panel shrink for a frame on every refresh.
            self.pulse = await asyncio.to_thread(
                pulse_stats.compute, states, history, now, 7, ledger, self.monitor.prices
            )
        except Exception:
            return
        await self.scan_processes(now)
        weights = self.pulse.insights.rhythm if self.pulse.insights else None
        if weights and any(weights):
            for card in self.cards.values():
                if card.data.rhythm is not weights:
                    card.data.rhythm = weights
                    card.refresh()
        if self.pulse_panel is not None:
            self.pulse_panel.refresh()
        self.update_details()  # Binding / Chain / my-rhythm lines come from the insights

    async def scan_processes(self, now):
        """Processes that predate each provider's last switch; shown in the details pane, never as a toast."""
        history = self.monitor.history
        switches = {s.provider: history.last_switch(s.provider) for s in self.states}
        try:
            self.stale = await asyncio.to_thread(proc_scan.stale_all, switches)
        except Exception:
            self.stale = {}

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
            variants = [((width - (cols - 1)) // cols - sides, 0)]
            surplus = width - cols * (PANEL_MAX + 1)
            if surplus >= PULSE_MIN:  # panels capped at PANEL_MAX, the rest becomes the Pulse column
                variants.append((PANEL_MAX - sides, surplus))
            for inner, pulse_width in variants:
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
                        )
                    )
                    if total <= avail:
                        break
        fitting = [c for c in candidates if c[0]]
        if any(c[2] != "micro" for c in fitting):
            fitting = [c for c in fitting if c[2] != "micro"]  # micro is the floor, never a tidier choice
        if fitting:
            # Avoid layouts that leave more than a fifth of the board empty when a tidier one exists,
            # then prefer the richest density, then the least empty space, then more columns.
            tidy = [c for c in fitting if c[1] <= 0.2] or fitting
            # richest density, unwrapped micro lines, then a Pulse column when it costs nothing, then more
            # columns (a 125-wide Pulse beside one panel column is never the better board), then least empty space
            chosen = min(tidy, key=lambda c: (DENSITIES.index(c[2]), c[8], -min(1, c[7]), -len(c[4]), c[1]))
        else:  # nothing fits: the shortest board scrolls the least
            chosen = min(candidates, key=lambda c: (c[5], DENSITIES.index(c[2])))
        fits, _, density, heights, columns, total, inner, pulse_width, _wrapped = chosen
        cols = len(columns)
        spare = avail - min(total, avail)
        windows = max((len(a.windows) for s in states for a in s.accounts), default=0)
        details = min(spare, 4 + max(1, windows)) if spare >= 5 else 0
        return Plan(
            cols,
            density,
            avail - details,
            details,
            columns,
            tuple(heights.items()),
            inner,
            total,
            pulse_width,
            PANEL_MAX if pulse_width else 0,
            chrome,
            bool(fits),
            frame,
        )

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
            plan.columns,
            bool(plan.pulse),
            self.filter,
            tuple(d.account.key for cards in self.data.values() for d in cards),
        )
        if key == self.layout_key and self.sync_cards():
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
        fresh = {d.account.key: d for cards in self.data.values() for d in cards}
        if set(fresh) != set(self.cards):
            return False
        for key, card in self.cards.items():
            card.data = fresh[key]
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
                    cards = [AccountCard(d) for d in self.data[panel.provider_id]]
                    for card in cards:
                        self.cards[card.data.account.key] = card
                    await panel.mount(*cards)
        self.apply_styles(plan, states)

    def apply_styles(self, plan: Plan, states):
        width = self.size.width
        board = self.query_one("#board", Horizontal)
        board.styles.height = plan.board
        now = time.time()
        if self.pulse_panel is not None:
            self.pulse_panel.styles.height = plan.stack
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
                panel.frame(plan.frame)
                stretch = spare if i == len(ids) - 1 else 0
                panel.styles.height = heights[pid] + stretch
                decision = decide(state, self.policy, now, self.monitor.history.last_switch(pid))
                panel.border_subtitle = (
                    f" {decision.reason} " if density not in {"dense", "micro"} or plan.cols == 1 else ""
                )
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
        if self.selected_key not in self.cards:
            self.selected_key = next(iter(self.cards), None)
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
        details = self.query_one("#details", Static)
        details.display = plan.details > 0
        details.styles.height = plan.details
        for button in self.query("#toolbar Button"):
            if button.id == "all" or button.id.startswith("filter-"):
                button.set_class(
                    button.id == ("all" if self.filter == "all" else f"filter-{self.filter}"), "-on"
                )
        narrow = width < 100
        self.query_one("#all", Button).label = "All"
        for provider in self.monitor.providers.values():
            short = {"claude": "Claude", "codex": "Codex", "agy": "AGY"}.get(provider.id, provider.title[:6])
            self.query_one(f"#filter-{provider.id}", Button).label = short if narrow else provider.title
        auto = self.query_one("#auto", Button)
        auto.label = f"auto {'ON' if self.auto else 'OFF'}"
        auto.set_class(self.auto, "-live")
        self.query_one(
            "#pool", Button
        ).label = f"{'pool' if narrow else 'AGY pool'} {self.policy.pool.upper()}"
        self.update_top()
        self.update_details()
        self.update_status()

    def update_top(self):
        width = self.size.width - 2
        count = sum(len(s.accounts) for s in self.visible_states())
        left = Text("◆ ROTA", style=f"bold {FG}")
        if self.demo:
            left.append("  ")
            left.append(" DEMO ", style=f"bold {BG} on {WARN}")
        subtitle = Text("   Claude · Codex · Antigravity", style=MUTED)
        right = Text()
        right.append(f"{count} accounts", style=FG)
        right.append("  ·  auto ", style=MUTED)
        right.append("ON" if self.auto else "OFF", style=f"bold {OK}" if self.auto else MUTED)
        right.append(
            f"  ·  threshold {self.policy.threshold:g}%  ·  AGY {self.policy.pool.upper()}", style=MUTED
        )
        right.append(f"  ·  {datetime.now():%H:%M:%S}", style=MUTED)
        if left.cell_len + subtitle.cell_len + right.cell_len + 2 <= width:
            left.append_text(subtitle)
        if left.cell_len + right.cell_len + 2 > width:
            right = Text(
                f"{count} acc · auto {'ON' if self.auto else 'OFF'} · {datetime.now():%H:%M}", style=MUTED
            )
        gap = max(1, width - left.cell_len - right.cell_len)
        self.query_one("#top", Static).update(left + Text(" " * gap) + right)

    def update_status(self):
        width = self.size.width - 2
        warn = any(
            word in self.message for word in ("Held", "failed", "Timeout", "unverified", "hold", "not switch")
        )
        left = Text(("DEMO · " if self.demo else "") + self.message, style=WARN if warn else MUTED)
        right = Text()
        if self.plan and self.plan.details == 0 and self.selected_key in self.cards:
            data = self.cards[self.selected_key].data
            reasons = {f.reason for f in data.forecasts if f.minutes is None}
            if reasons:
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
            data = build_card(full, self.monitor.history, now)
            a = full
        width = max(10, details.content_size.width or self.size.width - 6)
        color = data.color
        details.border_title = f" {a.provider.upper()} · #{a.slot} {a.label} "
        details.border_subtitle = " ↑↓ account · ←→ provider · s switch "
        head = Text()
        head.append(f"{a.status}", style=OK if a.fresh(now) else WARN)
        head.append(f"  ·  observed {ago(now - a.observed_at) if a.observed_at else 'never'}", style=MUTED)
        if a.plan:
            head.append(f"  ·  {a.plan}", style=SOFT)
        facts = [b for b in a.benefits if b.source != "meta"]
        if facts:
            head.append("  ·  ", style=MUTED)
            head.append("  ·  ".join(f"{b.label} {b.value}" for b in facts), style=SOFT)
        lines = [fit(head, width)]
        if a.provider == "agy" and self.pulse is not None and any(w.pool == "gemini" for w in a.windows):
            recent = sorted(
                ((m, c) for m, c in self.pulse.by_model.items() if m.startswith("gemini")),
                key=lambda kv: -kv[1],
            )
            note = Text("Gemini pool  ", style=MUTED)
            note.append(
                "shared by every Google model; your recent usage: " + ", ".join(m for m, _ in recent)
                if recent
                else "shared by every Google model (Argon, 3.8 Flash, …) · no local usage recorded yet",
                style=SOFT,
            )
            lines.append(fit(note, width))
        for b in a.benefits:
            if b.source == "meta":
                meta = Text(f"{BENEFIT_LABEL.get(b.label, b.label)}  ", style=MUTED)
                meta.append(b.value, style=SOFT)
                lines.append(fit(meta, width))
        label_width = min(18, max((Text(window_label(w)).cell_len for w in a.windows), default=0))
        for i, (w, result, samples) in enumerate(zip(a.windows, data.forecasts, data.samples)):
            line = fit(Text(window_label(w), style=color), label_width)
            line.append("  ")
            line.append_text(percent(w.used, decimals=True))
            if w.resets_at:
                # The card already shows the countdown; here only the clock time (or that it has passed).
                line.append(f"  resets {datetime.fromtimestamp(w.resets_at):%m/%d %H:%M}", style=MUTED)
                if w.resets_at <= now:
                    line.append(" (passed)", style=WARN)
            frac = pace(a, w, now)
            if frac is not None and w.used is not None:
                gap = w.used - frac * 100
                line.append(f"  pace {frac * 100:.0f}%", style=MUTED)
                line.append(
                    f" ({'ahead' if gap > 0 else 'behind'} by {abs(gap):.0f} pt)",
                    style=WARN if gap > 10 else MUTED,
                )
                mine = rhythm_mark(a, w, now, data.rhythm)
                if mine is not None and abs(mine - frac) >= 0.03:
                    line.append(f" · my rhythm {mine * 100:.0f}%", style=ACCENT)
            rate = trend(samples, now)
            if rate is not None:
                line.append("  ")
                line.append_text(trend_text(rate, 8, idle=True))
            line.append("  ")
            line.append_text(forecast_text(result, long=True))
            line.append(f"  {result.reason}", style=MUTED)
            if result.intervals:
                line.append(f" · {result.intervals} intervals", style=MUTED)
            spark = sparkline([used for _, used in samples])
            if spark.cell_len and line.cell_len + spark.cell_len + 2 <= width:
                line = fit(line, width - spark.cell_len - 2) + Text("  ") + spark
            lines.append(fit(line, width))
            event = early_mark(w, data.early[i] if i < len(data.early) else None, now)
            if event is not None:
                at, scheduled, before = event
                note = fit(Text("", style=MUTED), label_width)
                note.append("  ↯ ", style=WARN)
                note.append(
                    f"reset off-schedule {datetime.fromtimestamp(at):%m/%d %H:%M}"
                    f" · was due {datetime.fromtimestamp(scheduled):%m/%d %H:%M} · {before:.0f}% cleared",
                    style=WARN,
                )
                note.append(" · provider-side reset (incident clean-up, coupon or plan change)", style=MUTED)
                lines.append(fit(note, width))
        if a.windows and insight_rules.short_window(a) is None and insight_rules.weekly_window(a) is not None:
            note = fit(Text("5 hour", style=MUTED), label_width)
            note.append("  no 5-hour window on this account · only the weekly window applies", style=SOFT)
            if a.provider == "claude":
                note.append(" · Anthropic removed it for verified Ultra accounts (2026-10-30)", style=MUTED)
            lines.append(fit(note, width))
        ins = self.pulse.insights if self.pulse is not None else None
        if ins is not None:
            b = ins.bindings.get(a.key)
            if b is not None:
                line = Text("Binding   ", style=MUTED)
                line.append(f"{b.binding} window", style=f"bold {WARN if b.binding == 'weekly' else OK}")
                line.append(
                    f" · one full 5h burst costs {b.weekly_per_burst:.0f} weekly pt"
                    f" · {b.bursts_left:.1f} full bursts left",
                    style=SOFT,
                )
                if b.per_day is not None:
                    line.append(f" ({b.per_day:.1f}/day until the weekly reset)", style=MUTED)
                lines.append(fit(line, width))
            bo = ins.blackouts.get(a.provider)
            if bo is not None:
                line = Text("Chain     ", style=MUTED)
                line.append(
                    f"rotating every account lasts {countdown(bo.runway_s)} at {bo.rate:.0f}%/h", style=SOFT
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
                line = Text("Processes ", style=MUTED)
                line.append(stale_detail(st, now), style=WARN)
                line.append(
                    " started before the switch and still hold the previous login"
                    if a.provider == "codex"
                    else " started before the switch still use the previous login",
                    style=SOFT,
                )
                line.append(
                    " · restart them when convenient"
                    if a.provider == "codex"
                    else " · the new login applies from the next agy session",
                    style=MUTED,
                )
                lines.append(fit(line, width))
            if mb is not None:
                line = Text("Billing   ", style=MUTED)
                total = sum(n for _, n, _ in mb.billed)
                when = (
                    f"since the switch at {datetime.fromtimestamp(mb.since):%H:%M}"
                    if mb.since_switch
                    else "in the last 6h"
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
            decision = decide(state, self.policy, now, self.monitor.history.last_switch(a.provider))
            rot = Text("Rotation  ", style=MUTED)
            rot.append(decision.reason, style=OK if decision.target else FG)
            if decision.target:
                rot.append(f"  →  #{decision.target}", style=f"bold {color}")
            lines.append(fit(rot, width))
        details.update(join_lines(lines))

    # ── selection ──
    def ordered_keys(self):
        order = [s.provider for s in self.visible_states()]
        return [k for p in order for k, c in self.cards.items() if c.data.account.provider == p]

    def select(self, key):
        if key not in self.cards:
            return
        self.selected_key = key
        self.arrange()
        self.cards[key].scroll_visible()

    def selected(self):
        card = self.cards.get(self.selected_key)
        return card.data.account if card else None

    def action_move(self, step: int):
        keys = self.ordered_keys()
        if not keys:
            return
        index = keys.index(self.selected_key) if self.selected_key in keys else 0
        self.select(keys[(index + step) % len(keys)])

    def action_jump(self, step: int):
        providers = [
            s.provider
            for s in self.visible_states()
            if any(c.data.account.provider == s.provider for c in self.cards.values())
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
        self.select(next(k for k, c in self.cards.items() if c.data.account.provider == target))

    # ── actions ──
    def on_button_pressed(self, event):
        bid = event.button.id or ""
        if bid == "all" or bid.startswith("filter-"):
            self.filter = "all" if bid == "all" else bid[7:]
            self.arrange()
        elif bid == "auto":
            self.action_auto()
        elif bid == "pool":
            self.action_pool()

    def action_cycle_filter(self):
        options = ["all", *self.monitor.providers]
        self.filter = (
            options[(options.index(self.filter) + 1) % len(options)] if self.filter in options else "all"
        )
        self.arrange()

    def action_refresh(self):
        if self.busy:
            self.status("A refresh or switch is already running · the board updates when it finishes")
            return
        self.refresh_data()

    def action_pool(self):
        pools = ["all", "gemini", "3p"]
        self.policy = replace(self.policy, pool=pools[(pools.index(self.policy.pool) + 1) % 3])
        self.build_data()  # the pool also decides which AGY windows the cards show
        self.arrange()
        self.update_details()

    def action_auto(self):
        if self.busy:
            self.status("Wait for the current refresh/switch to finish.")
            return
        self.auto = not self.auto
        self.arrange()
        self.status(f"Auto rotation {'ON · applies from the next refresh' if self.auto else 'OFF'}")

    @work
    async def action_switch(self):
        if self.busy:
            return
        account = self.selected()
        if account is None:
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

    @work
    async def action_enroll(self):
        if self.busy:
            self.status("Wait for the current refresh/switch to finish.")
            return
        provider_id = await self.push_screen_wait(EnrollDialog(self.monitor.providers, self.demo))
        if provider_id is None:
            return
        provider = self.monitor.providers[provider_id]
        if not hasattr(provider, "enroll_register"):
            self.status(f"{provider.title}: this provider has no enrolment flow")
            return
        self.busy = True
        workdir = Path(tempfile.mkdtemp(prefix="rota-enroll-"))
        try:
            login = provider.enroll_login(workdir) if hasattr(provider, "enroll_login") else None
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
            self.status(f"Add account held ({type(exc).__name__}) · nothing was changed")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)  # the temporary profile holds a credential copy
            self.busy = False


# ── one-shot rendering for `rota list` ────────────────────────────────
def render_board(states, history, width=None):
    width = width or Console().width
    inner = width - 4
    density = (
        "full" if inner >= MIN_INNER["full"] else "compact" if inner >= MIN_INNER["compact"] else "dense"
    )
    now = time.time()
    header = Text("◆ ROTA", style=f"bold {FG}")
    header.append("   Claude · Codex · Antigravity", style=MUTED)
    parts = [header]
    for state in states:
        color = provider_color(state.provider)
        if state.error:
            body = Text(state.error, style=WARN)
        elif not state.accounts:
            body = Text("No accounts registered", style=MUTED)
        else:
            lines = []
            for i, a in enumerate(state.accounts):
                if i and density == "full":
                    lines.append(Text(""))
                lines.extend(card_lines(build_card(shown(a), history, now), inner, density, now))
            body = join_lines(lines)
        decision = decide(state, Policy(), now, history.last_switch(state.provider))
        parts.append(
            Panel(
                body,
                title=Text(f" {state.title} ", style=f"bold {color}"),
                title_align="left",
                subtitle=Text(decision.reason, style=MUTED),
                subtitle_align="right",
                border_style=color,
                box=box.ROUNDED,
                padding=(0, 1),
            )
        )
    parts.append(
        Text(
            "≈ remaining time assumes the recent work pattern continues · 5% safety margin · — when samples are "
            "insufficient · not a guarantee",
            style=MUTED,
        )
    )
    return Group(*parts)
