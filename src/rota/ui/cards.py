"""Card model and renderers: CardData, header/window/micro lines, the AccountCard widget, `rota list`."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime

from rich import box
from rich.console import Console, Group
from rich.panel import Panel
from rich.text import Text
from textual.widget import Widget

from ..domain import insights as insight_rules
from ..domain.forecast import Estimate, estimate
from ..domain.models import Account, empty_ultra_window, is_short_key
from ..domain.rotation import Policy, decide
from .benefits import brief_parts, card_benefits, spending
from .clipboard import clean_selected_text
from .text import (
    _int_pct,
    ago,
    bar,
    countdown,
    fit,
    forecast_text,
    pace,
    percent,
    provider_color,
    status_label,
    usage_color,
    window_label,
    window_length,
    window_trend_text,
)
from .theme import (
    BAD,
    BENEFIT_LABEL,
    BG,
    FG,
    GLYPH,
    MICRO_NAME,
    MIN_INNER,
    MUTED,
    OK,
    RATIO,
    SOFT,
    WARN,
    plan_badge,
)

EXPIRES_SOON_S = 48 * 3600  # a coupon this close to its expiry turns amber
RESET_NEWS_S = 24 * 3600  # how long an early reset stays on the panel


# ── card model & renderers ─────────────────────────────────────────────────────
@dataclass
class CardData:
    account: Account
    forecasts: tuple[Estimate, ...]
    samples: tuple[tuple[tuple[float, float], ...], ...]
    rhythm: list[float] | None = None  # 168 hour-of-week weights, for account details
    early: tuple[tuple[float, float, float] | None, ...] = ()  # per window: latest off-schedule reset

    @property
    def color(self):
        return provider_color(self.account.provider)


empty_ultra_session = empty_ultra_window


def _inactive_ultra_five_hour(account: Account, window) -> bool:
    return empty_ultra_session(account, window) or (
        account.provider == "claude"
        and account.plan == "Ultra"
        and window.key == "fiveHour"
        and window.used == 0
        and window.resets_at is None
    )


def idle_window_clock(account: Account, window, now: float) -> bool:
    """True when a 0% window's reset sits at a full cycle from observation (drifting until first use)."""
    if window.used != 0 or window.resets_at is None or window.resets_at <= now:
        return False
    length = window_length(account, window)
    base = account.observed_at if account.observed_at is not None else now
    return bool(length and abs((window.resets_at - base) - length) <= 120)


def reset_clock(epoch: float) -> str:
    """Format local reset time after rounding subsecond endpoint jitter up to a second."""
    return datetime.fromtimestamp(math.ceil(epoch)).strftime("%m/%d %H:%M")


def shown(account: Account, pool: str = "all") -> Account:
    """Card windows, with empty Ultra session placeholders and idle AGY third-party pools omitted.

    Full observations remain available to diagnostics and rotation. A nonzero
    5-hour window stays visible regardless of the plan badge.
    """
    if account.provider == "claude" and any(w.key != "fiveHour" for w in account.windows):
        keep = tuple(w for w in account.windows if not empty_ultra_session(account, w))
        return account if keep == account.windows else replace(account, windows=keep)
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


def hidden_usage(accounts, pool: str) -> str:
    """ "Gemini hidden · 70%" when the pool filter hides a fuller window than any it shows, else "".

    `p` on the board switches the filter in one key, and a quota that jumps from 70% to 0% then reads as a reset."""
    windows = [w for a in accounts if a.provider == "agy" and not a.disabled for w in a.windows]
    kept = {id(w) for a in accounts for w in shown(a, pool).windows}
    most = max((w.used or 0 for w in windows if id(w) not in kept), default=0)
    if most < 1 or most <= max((w.used or 0 for w in windows if id(w) in kept), default=0):
        return ""
    return f"{'Gemini' if pool == '3p' else 'Claude/GPT'} hidden · {most:.0f}%"


def build_card(account, history, now, preloaded=None) -> CardData:
    forecasts, samples, early = [], [], []
    lookup = getattr(history, "early_reset", None)
    for w in account.windows:
        s = (
            preloaded.get((account.key, w.key), [])
            if preloaded is not None
            else history.samples(account.key, w.key, now)
        )
        samples.append(
            () if w.used is None else tuple(insight_rules.cycle_samples(s, w.resets_at, w.used, now))
        )
        forecasts.append(estimate(account, w, s, now))
        early.append(lookup(account.key, w.key, now) if lookup else None)
    return CardData(account, tuple(forecasts), tuple(samples), early=tuple(early))


def current_forecast(data: CardData, index, now) -> Estimate:
    """Recheck cached estimates as cards age between provider polls."""
    account, window = data.account, data.account.windows[index]
    if not account.fresh(now):
        return Estimate(None, "Needs a fresh observation")
    if warning_marker(account, window, now) == "x":
        return Estimate(0, "100% of the reported quota is used")
    if window.used is None or window.resets_at is None or window.resets_at <= now:
        return Estimate(None, "Needs a valid reset time")
    return data.forecasts[index]


def cycle_len(window) -> float:
    return 5 * 3600.0 if is_short_key(window.key) else 7 * 86400.0


def early_mark(window, event, now):
    """The off-schedule reset that started this window's current cycle, or None once a scheduled reset has
    passed since. `event` is (at, scheduled, used_before) from the history."""
    if not event:
        return None
    start = (window.resets_at if window.resets_at else now) - cycle_len(window)
    return event if event[0] >= start - 900 else None


def early_reset_news(cards, now) -> tuple[str, str]:
    """("Early reset 2h ago", "#1 was 79%, #2 was 17%") for a day after a provider's longer windows emptied
    before they were due, else ("", ""). Only the drop in usage is measured: a gift from the provider, a
    coupon and a plan change look the same, so no cause is named."""
    seen, was = 0.0, {}
    for data in cards:
        a = data.account
        if a.disabled:
            continue
        for w, event in zip(a.windows, data.early):
            # By age alone: an unused window's reset time drifts, which would end its cycle within minutes.
            if event and not is_short_key(w.key) and 0 <= now - event[0] <= RESET_NEWS_S:
                seen = max(seen, event[0])
                was[a.slot] = max(was.get(a.slot, 0), event[2])
    if not was:
        return "", ""
    hours = int((now - seen) // 3600)
    used = ", ".join(f"#{slot} was {_int_pct(v)}%" for slot, v in was.items())
    return f"Early reset {hours or '<1'}h ago", used


def panel_footer(cards, decision, now, width, reason=True) -> Text:
    """The line on a panel's lower border: early reset news for a day, then the rotation state. `cards` come
    unfiltered, so that a hidden pool's reset still counts. Too narrow for both, the details go first, then the
    state shrinks and goes. While a switch is due there is no news at all."""
    news, used = early_reset_news(cards, now)
    state = decision.reason if reason else ""
    if news and not decision.target:
        for rest in ((used, state), (state,), (state.split(" · ")[0],), ()):
            tail = "".join(f" · {part}" for part in rest if part)
            if len(news + tail) <= width:
                return Text(news, style=OK) + Text(tail, style=MUTED)
    return Text(state, style=MUTED)


def reset_text(window, now, long=False):
    if window.resets_at is None:
        return Text("@ ?", style=MUTED)
    if window.resets_at <= now:
        return Text("@ 0m", style=WARN)
    text = Text(f"@ {countdown(window.resets_at - now)}", style=MUTED)
    if long:
        text.append(f" · {reset_clock(window.resets_at)}", style=MUTED)
    return text


def warning_marker(account, window, now):
    if (
        not account.fresh(now)
        or window.used is None
        or (window.resets_at is not None and window.resets_at <= now)
    ):
        return ""
    return "x" if window.used >= 100 else "!" if window.used >= 95 else ""


def dense_pairs(inner):
    return (inner - 1) // 2 >= 16


def shows_benefit_rows(density):
    return density in {"full", "roomy"}


def micro_label(window) -> str:
    """`5h` `7d` `G5h` `G7d` `CG5h`: the dense label with its spaces squeezed out."""
    return window_label(window, dense=True).replace("Gem ", "G").replace("C/G ", "CG").replace(" ", "")


def micro_pct(window) -> str:
    return " n/a" if window.used is None else f"{_int_pct(window.used):3d}%"


def micro_rows(account, width) -> list[list[int]]:
    """Window indices per line of a micro card. Line 0 carries the name; the windows join it when they all fit
    after a name of at least MICRO_NAME cells, otherwise they flow onto the following lines. Each window takes
    `label pct%` plus one status cell; percentage width stays fixed as values change."""
    chunks = [Text(micro_label(w)).cell_len + 1 + len(micro_pct(w)) + 1 for w in account.windows]
    if not chunks:
        return [[]]
    name = Text(f"○ #{account.slot} ").cell_len + min(
        Text(display_name(account.label, "micro")).cell_len, MICRO_NAME
    )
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
    rows = len(card_benefits(account))  # plan/coverage facts live in account details
    return 1 + max(1, n) + rows  # roomy and full: one row per coupon / credit fact


def label_column(account, density):
    labels = [Text(window_label(w)).cell_len for w in account.windows]
    if shows_benefit_rows(density):
        labels += [Text(BENEFIT_LABEL.get(b.label, b.label)).cell_len for b in card_benefits(account)]
    return min(18, max(labels, default=0))


def expires_soon(benefit) -> bool:
    left = None if benefit.expires_at is None else benefit.expires_at - time.time()
    return left is not None and 0 < left <= EXPIRES_SOON_S and not benefit.value.startswith("0")


def brief_text(account, text: str) -> Text:
    """Header facts (`¤ 126 · ⟲ 1`): amber for credits being spent now and for a coupon about to expire."""
    out = Text(text, style=MUTED)
    if any(b.label == "Reset coupons" and expires_soon(b) for b in account.benefits):
        out.highlight_regex(rf"{GLYPH['Reset coupons']} \d+", WARN)
    if label := spending(account, time.time()):
        out.highlight_regex(rf"{re.escape(GLYPH[label])} [^·]*[^·\s]", WARN)
    return out


def benefit_line(benefit, label_width, width, density, columns=None, spending=False):
    """A coupon / credit / plan fact rendered on the same grid as a quota window; `a / b` values get a bar. Amber
    while the account is `spending` it."""
    label = Text(BENEFIT_LABEL.get(benefit.label, benefit.label), style=f"bold {WARN}" if spending else MUTED)
    line = Text() + fit(label, label_width)
    line.append(" ")
    match = RATIO.match(benefit.value)
    if match and float(match.group(2)) > 0:
        used = float(match.group(1)) / float(match.group(2)) * 100
        bar_width = (
            columns.bar
            if columns
            else max(4, min(36 if density != "full" else 40, width - label_width - 1 - 1 - 4 - 2 - 24))
        )
        line.append_text(bar(used, bar_width))
        line.append(" ")
        line.append_text(percent(used, decimals=columns.decimals if columns else False))
        line.append("  ")
        line.append(benefit.value, style=f"bold {WARN}" if spending else SOFT)
    else:
        line.append(
            benefit.value, style=f"bold {WARN}" if spending else WARN if expires_soon(benefit) else SOFT
        )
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


def header_line(data: CardData, width, density, now, peers=None):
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
        flags.append((f"{status_label(a, now)} · {when}", WARN))
    elif density != "dense":
        flags.append((ago(now - a.observed_at), MUTED))

    b_text, b_style = plan_badge(a.provider, a.plan)

    if shows_benefit_rows(density) and peers:
        plan_width = max(
            (
                Text(f" {pb} ").cell_len
                for p in peers
                if (pb := plan_badge(p.account.provider, p.account.plan)[0])
            ),
            default=0,
        )
        active_width = 8 if any(p.account.active for p in peers) else 0
        reserved = (plan_width + 2 if plan_width else 0) + (active_width + 2 if active_width else 0) + 10
        name_width = min(
            max(
                Text(f"○ #{p.account.slot} {display_name(p.account.label, density)}").cell_len for p in peers
            ),
            max(8, width - reserved),
        )
        line = fit(name, name_width)
        if plan_width:
            line.append("  ")
            # A span, not the base style: the padding up to the widest peer badge must stay uncoloured.
            badge = Text().append(f" {b_text} ", style=b_style) if b_text else Text("")
            line.append_text(fit(badge, plan_width))
        if active_width:
            line.append("  ")
            active = Text(" ACTIVE ", style=f"bold {BG} on {color}") if a.active else Text("")
            line.append_text(fit(active, active_width))
        for text, style in flags:
            line.append("  ")
            line.append(text, style=style)
        return fit(line, width)

    def left_part(with_plan: bool, min_name: int | None = None) -> Text:
        eff_name = min(name.cell_len, max(8, min_name)) if min_name is not None else name.cell_len
        tail = Text()
        if b_text and with_plan:
            tail.append("  ")
            tail.append(f" {b_text} ", style=b_style)
        if a.active:
            tail.append("  ")
            tail.append(" ACTIVE ", style=f"bold {BG} on {color}")
        for text, style in flags:
            if tail.cell_len + eff_name + 2 + Text(text).cell_len > width:
                break
            tail.append("  ")
            tail.append(text, style=style)
        name_width = min(eff_name, max(8, width - tail.cell_len))
        return fit(name, name_width) + tail

    left = left_part(True)
    parts = brief_parts(a.benefits) if density in {"compact", "dense"} else []
    if parts:
        # Trim long email domains first while keeping the compact plan badge (`Pro`, `Pro+`, `Edu`);
        # only drop the plan badge when even a 10-cell name cannot fit the primary credit/coupon fact (`<= 35` cols).
        variants = (
            [(True, None), (True, 22), (True, 18), (True, 14), (True, 10), (False, None), (False, 8)]
            if b_text
            else [(True, None), (True, 14), (True, 8)]
        )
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
                    best = (score, candidate, brief_text(a, " · ".join(shown)))
        if best is not None:
            _score, candidate, right = best
            return fit(candidate, width - right.cell_len - 2) + Text("  ") + right
    return fit(left, width)


@dataclass(frozen=True)
class QuotaColumns:
    label: int
    bar: int
    decimals: bool
    trend: int = 0
    reset: int = 0
    forecast: int = 0


def quota_columns(peers, width, density, now) -> QuotaColumns:
    """One grid for every account/window in a provider, including blank status/ETA cells."""
    dense, full = density == "dense", density == "full"
    windows = [w for data in peers for w in data.account.windows]
    if dense:
        label = min(6, max((Text(window_label(w, dense=True)).cell_len for w in windows), default=0))
    else:
        limit = 18 if full else max(6, min(18, width - 30))
        label = min(limit, max((label_column(data.account, density) for data in peers), default=0))
    pct_width, minimum_bar, gap = 4, (2 if dense else 4), (1 if dense else 2)
    label = min(label, max(0, width - pct_width - 4 - minimum_bar))
    fixed = label + 2 + pct_width + 2  # label/bar gaps, percentage, space + status
    reset_width = max(7, max((reset_text(w, now).cell_len for w in windows), default=0))
    forecast_width = max(
        7,
        max(
            (
                forecast_text(current_forecast(data, i, now), used=w.used).cell_len
                for data in peers
                for i, w in enumerate(data.account.windows)
            ),
            default=0,
        ),
    )
    rate_width = 3
    reset = forecast = rate = 0
    if fixed + minimum_bar + gap + reset_width <= width:
        reset = reset_width
        fixed += gap + reset
    if not dense and fixed + minimum_bar + gap + forecast_width <= width:
        forecast = forecast_width
        fixed += gap + forecast
    if not dense and fixed + minimum_bar + gap + rate_width <= width:
        rate = rate_width
        fixed += gap + rate
    bar_width = max(2, min(24 if dense else 40 if full else 36, width - fixed))
    return QuotaColumns(label, bar_width, False, rate, reset, forecast)


def time_cell(text, width):
    """Keep the ASCII marker at the left and the time at the right of its column."""
    if text.plain.startswith(("@ ", "~ ")):
        return text[:2] + fit(text[2:], width - 2, "right")
    return fit(text, width)


def window_line(data: CardData, index, width, density, now, columns=None):
    a, w = data.account, data.account.windows[index]
    columns = columns or quota_columns((data,), width, density, now)
    line = fit(Text(window_label(w), style=MUTED), columns.label)
    line.append(" ")
    line.append_text(bar(w.used, columns.bar, pace(a, w, now)))
    line.append(" ")
    line.append_text(percent(w.used, decimals=columns.decimals))
    marker = warning_marker(a, w, now)
    line.append(" ")
    line.append(marker or " ", style=WARN if marker == "!" else BAD)
    if columns.trend:
        line.append("  ")
        line.append_text(
            window_trend_text(w, data.samples[index], now, columns.trend)
            if a.fresh(now)
            else fit(Text(""), columns.trend, "right")
        )
    if columns.reset:
        line.append("  ")
        line.append_text(time_cell(reset_text(w, now), columns.reset))
    if columns.forecast:
        line.append("  ")
        line.append_text(
            time_cell(forecast_text(current_forecast(data, index, now), used=w.used), columns.forecast)
        )
    return fit(line, width)


def dense_chunk(data: CardData, index, width, now, columns=None):
    a, w = data.account, data.account.windows[index]
    columns = columns or quota_columns((data,), width, "dense", now)
    chunk = fit(Text(window_label(w, dense=True), style=MUTED), columns.label)
    chunk.append(" ")
    chunk.append_text(bar(w.used, columns.bar, pace(a, w, now)))
    chunk.append(" ")
    chunk.append_text(percent(w.used))
    marker = warning_marker(a, w, now)
    chunk.append(" ")
    chunk.append(marker or " ", style=WARN if marker == "!" else BAD)
    if columns.reset:
        chunk.append(" ")
        chunk.append_text(time_cell(reset_text(w, now), columns.reset))
    return fit(chunk, width)


def micro_lines(data: CardData, width, now, peers=None) -> list[Text]:
    """One line per account when the terminal is tiny: marker, slot, name, then `5h 92% 7d 71%` with the
    usage colours and the !/x status marks doing the work the bars do elsewhere. Active is the filled marker, stale the
    dotted one, API keys the diamond; the plan badge and countdowns live in account details."""
    a, color = data.account, data.color
    fresh = a.fresh(now)
    marker = "●" if a.active else "◇" if a.api_key else "◌" if not fresh else "○"
    name = Text(f"{marker} ", style=color if a.active else MUTED)
    name.append(f"#{a.slot} {display_name(a.label, 'micro')}", style=f"bold {color}" if a.active else FG)

    def chunk(i: int) -> Text:
        w = a.windows[i]
        t = Text(micro_label(w) + " ", style=MUTED)
        t.append(micro_pct(w), style=MUTED if w.used is None else usage_color(w.used, for_bar=True))
        marker = warning_marker(a, w, now)
        t.append(marker or " ", style=BAD if marker == "x" else WARN)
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
    first_width = max(
        (
            sum(Text(micro_label(peer.account.windows[i])).cell_len + 6 for i in indices)
            + max(0, len(indices) - 1)
            for peer in (peers or (data,))
            for indices in [micro_rows(peer.account, width)[0]]
        ),
        default=first.cell_len,
    )
    parts = brief_parts(a.benefits)  # `¤ 126`: the Codex balance rides along whenever a slot is left
    if rows[0]:
        line = fit(name, max(0, width - first_width - 1)) + Text(" ") + first
        if parts and width - line.cell_len >= Text(parts[0]).cell_len + 2:
            line.append("  ")
            line.append_text(brief_text(a, parts[0]))
    else:
        tail = Text()
        if not a.windows:
            tail.append("API key" if a.api_key else "no quota data", style=MUTED)
        if parts and name.cell_len + 2 + Text(parts[0]).cell_len <= width:
            tail = brief_text(a, parts[0])
        line = fit(name, width - tail.cell_len - (1 if tail.cell_len else 0))
        if tail.cell_len:
            line.append(" ")
            line.append_text(tail)
    lines = [fit(line, width)]
    lines.extend(fit(row(indices), width) for indices in rows[1:])
    return lines


def card_lines(data: CardData, width, density, now, peers=None) -> list[Text]:
    a = data.account
    width = max(8, width)
    peers = peers or (data,)
    if density == "micro":
        return micro_lines(data, width, now, peers)
    lines = [header_line(data, width, density, now, peers)]
    if density == "dense":
        if not dense_pairs(width):
            columns = quota_columns(peers, width, density, now)
            lines.extend(dense_chunk(data, i, width, now, columns) for i in range(len(a.windows)))
            return lines
        half = (width - 1) // 2
        columns = quota_columns(peers, half, density, now)
        for i in range(0, len(a.windows), 2):
            if i + 1 < len(a.windows):
                lines.append(
                    dense_chunk(data, i, half, now, columns)
                    + Text(" ")
                    + dense_chunk(data, i + 1, width - half - 1, now, columns)
                )
            else:
                lines.append(fit(dense_chunk(data, i, half, now, columns), width))
        return lines
    if a.windows:
        columns = quota_columns(peers, width, density, now)
        lines.extend(window_line(data, i, width, density, now, columns) for i in range(len(a.windows)))
    else:
        note = "No subscription quota · API key account" if a.api_key else "Waiting for quota data"
        lines.append(fit(Text(note, style=MUTED), width))
    if shows_benefit_rows(density):
        columns = quota_columns(peers, width, density, now)
        now_spent = spending(a, now)
        for b in card_benefits(a):
            lines.append(benefit_line(b, columns.label, width, density, columns, b.label == now_spent))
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

    def __init__(self, data: CardData, peers=None):
        super().__init__(classes="card")
        self.data = data
        self.peers = peers or (data,)
        self._render_cache: tuple | None = None

    def render(self):
        width = self.content_size.width or self.size.width or 40
        density = getattr(self.parent, "density", None) or self.app.density
        now = time.time()
        bucket = int(now // 15)
        c = self._render_cache
        if (
            c is not None
            and c[0] is self.data
            and c[1] is self.peers
            and c[2] is self.data.rhythm
            and c[3] == width
            and c[4] == density
            and c[5] == bucket
        ):
            return c[6]
        rendered = join_lines(card_lines(self.data, width, density, now, self.peers))
        self._render_cache = (self.data, self.peers, self.data.rhythm, width, density, bucket, rendered)
        return rendered

    def on_click(self):
        if clean_selected_text(self.screen.get_selected_text()):
            return
        self.app.select(self.data.account.key)


# ── one-shot rendering for `rota list` ────────────────────────────────
LEGEND = (
    "@ reset",
    "~ rough time to 100%",
    "> @ safe past reset",
    "▸/▸▸/▸▸▸ activity",
    "┃ time passed",
    "! >=95%",
    "x 100%",
)


def legend_lines(width: int) -> list[str]:
    """The legend, broken only between entries so that a symbol stays beside its meaning."""
    lines = [LEGEND[0]]
    for entry in LEGEND[1:]:
        longer = f"{lines[-1]} · {entry}"
        if Text(longer).cell_len <= width:
            lines[-1] = longer
        else:
            lines.append(entry)
    return lines


def render_board(states, history, width=None, pool="all"):
    width = width or Console().width
    inner = width - 4
    density = (
        "full" if inner >= MIN_INNER["full"] else "compact" if inner >= MIN_INNER["compact"] else "dense"
    )
    now = time.time()
    samples_map = getattr(history, "samples_map", None)
    preloaded = samples_map(now) if samples_map is not None else None
    header = Text("◆ ROTA", style=f"bold {FG}")
    header.append("   Claude · Codex · Antigravity", style=MUTED)
    parts = [header]
    for state in states:
        color, full = provider_color(state.provider), []
        if state.error:
            body = Text(state.error, style=WARN)
        elif not state.accounts:
            body = Text("No accounts registered", style=MUTED)
        else:
            lines = []
            peers = [build_card(shown(a, pool), history, now, preloaded=preloaded) for a in state.accounts]
            full = [build_card(a, history, now, preloaded=preloaded) for a in state.accounts]
            for i, data in enumerate(peers):
                if i and density == "full":
                    lines.append(Text(""))
                lines.extend(card_lines(data, inner, density, now, peers))
            body = join_lines(lines)
        decision = decide(state, Policy(pool=pool), now, history.last_switch(state.provider))
        title = Text(f" {state.title} ", style=f"bold {color}")
        if hidden := hidden_usage(state.accounts, pool):
            title.append(f" {hidden} ", style=WARN)
        parts.append(
            Panel(
                body,
                title=title,
                title_align="left",
                subtitle=panel_footer(full, decision, now, inner - 4),
                subtitle_align="right",
                border_style=color,
                box=box.ROUNDED,
                padding=(0, 1),
            )
        )
    parts.append(Text("\n".join(legend_lines(width)), style=MUTED))
    return Group(*parts)
