"""Text formatting helpers: durations, countdowns, bars, percentages, trends, sparklines and money."""

from __future__ import annotations

from rich.text import Text
from textual.color import Color

from ..domain import insights as insight_rules
from ..domain.forecast import Estimate
from ..domain.models import is_short_key
from .theme import (
    ACCENT,
    BAD,
    BLOCKS,
    CAP,
    COLORS,
    FG,
    LABELS,
    MUTED,
    OK,
    OK_BAR,
    PANEL,
    PROVIDER_TITLES,
    RHYTHM_TICK,
    SOFT,
    TRACK,
    WARN,
)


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


LOGIN_STATUS = {
    "token_expired": "login expired",
    "relogin_required": "sign in again",
    "dead_login": "sign in again",
    "quarantined": "sign in again",
    "no_credentials": "no login",
    "no_login": "no login",
    "keychain_unavailable": "keychain locked",
    "foreign_credential": "wrong login",
}
LOGIN_ERROR = {
    "http-401": "login expired",
    "auth": "login expired",
    "invalid_grant": "sign in again",
    "no_refresh_token": "sign in again",
}


def status_label(a, now):
    """Short header words for an account whose reading is not fresh: what is wrong, not the raw status."""
    if a.status in LOGIN_STATUS:
        return LOGIN_STATUS[a.status]
    if a.error in LOGIN_ERROR:
        return LOGIN_ERROR[a.error]
    waiting = a.retry_at is not None and a.retry_at > now
    if a.error == "http-429":
        return f"backing off · retry {countdown(a.retry_at - now)}" if waiting else "rate limited · retrying"
    if a.status == "ok":
        return "stale"
    if waiting:
        return f"lookup failed · retry {countdown(a.retry_at - now)}"
    return "lookup failed" if a.status == "unavailable" else a.status.replace("_", " ")


def ago(seconds):
    s = max(0, int(seconds))
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60}m ago"
    return f"{s // 3600}h {s % 3600 // 60:02d}m ago"


def provider_color(provider):
    return COLORS.get(provider, ACCENT)


def model_provider(model: str) -> str:
    low = (model or "").lower()
    if low.startswith("claude"):
        return "claude"
    if low.startswith(("gpt", "codex", "o1", "o3", "o4")):
        return "codex"
    if low.startswith(("gemini", "codeium")):
        return "agy"
    return ""


def usage_color(used, *, for_bar: bool = False):
    if used >= 90:
        return BAD
    if used >= 70:
        return WARN
    return OK_BAR if for_bar else OK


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


def activity_level(rate: float | None, short: bool = True) -> int:
    """Coarse 0..3 burn-intensity step (idle / light / moderate / heavy), scaled to 5h vs weekly windows."""
    if rate is None or rate <= 0:
        return 0
    low, mid, high = (1.0, 15.0, 35.0) if short else (0.15, 1.5, 4.0)
    if rate < low:
        return 0
    if rate < mid:
        return 1
    if rate < high:
        return 2
    return 3


def trend_text(rate, width=3, idle=False, short=True):
    """Step-symbol burn intensity (`▸` / `▸▸` / `▸▸▸`); never shows extrapolated rates or negative numbers."""
    level = activity_level(rate, short=short)
    if level == 3:
        t = Text("▸▸▸", style=WARN)
    elif level == 2:
        t = Text("▸▸", style=FG)
    elif level == 1:
        t = Text("▸", style=SOFT)
    elif idle and rate is not None:
        t = Text("idle", style=MUTED)
    else:
        t = Text("")
    return t if width is None else fit(t, width, "right")


def _is_short_window(window) -> bool:
    return is_short_key(window.key)


def window_trend_text(window, samples, now, width=3, idle=False):
    short = _is_short_window(window)
    rate = trend(samples, now, idle_s=1800.0 if short else 3600.0)
    return trend_text(rate, width=width, idle=idle, short=short)


def bar(used, width, mark=None, rhythm=None):
    """Usage bar with CVD-safe color AND redundant glyph texture (`━` <70%, `═` 70–89%, `▓` ≥90%).
    `mark` (0..1) is the linear pace tick `┃`; `rhythm` (0..1) is your personal weekly rhythm `╎`."""
    width = max(2, width)
    span = width - 1  # last cell is the cap
    if used is None:
        return Text("┄" * span, style=TRACK) + Text("┤", style=CAP)
    fill = round(min(100, max(0, used)) / 100 * span)
    glyph = "▓" if used >= 90 else "═" if used >= 70 else "━"
    fill_style = f"bold {BAD}" if used >= 90 else WARN if used >= 70 else OK_BAR
    t = Text(glyph * fill, style=fill_style)
    t.append("┄" * (span - fill), style=TRACK)
    if rhythm is not None and span >= 8:
        index = min(span - 1, max(0, round(rhythm * span) - 1))
        t = t[:index] + Text("╎", style=RHYTHM_TICK) + t[index + 1 :]
    if mark is not None and span >= 5:
        index = min(span - 1, max(0, round(mark * span) - 1))
        tick = Text("┃", style=f"bold {FG}")
        t = t[:index] + tick + t[index + 1 :]
    t.append("┫" if fill >= span else "┤", style=usage_color(used, for_bar=True) if fill >= span else CAP)
    return t


def _int_pct(used: float) -> int:
    val = round(used)
    return 99 if val >= 100 and used < 100 else val


def percent(used, decimals=False):
    if used is None:
        return Text("   n/a" if decimals else " n/a", style=MUTED)
    pct_style = f"bold underline {BAD}" if used >= 90 else f"bold {WARN}" if used >= 70 else OK_BAR
    return Text(f"{used:5.1f}%" if decimals else f"{_int_pct(used):3d}%", style=pct_style)


def forecast_text(result: Estimate | None, used=None):
    """One forecast: time to 100% used. Current warning state belongs beside the percentage."""
    if result is not None:
        if result.minutes == 0 and used is not None and used >= 100:
            return Text("")  # already marked x beside the percentage
        if result.minutes is not None:
            value = "<1m" if result.minutes == 0 else countdown(result.minutes * 60)
            return Text(f"~ {value}", style=WARN)
        if result.reset_first:
            return Text("> @", style=SOFT)
    return Text("~ ?", style=MUTED)


def sparkline(values, width=24):
    values = values[-width:]
    if len(values) < 2:
        return Text("")
    t = Text()
    for v in values:
        t.append(BLOCKS[min(7, max(0, int(v / 100 * 8)))], style=usage_color(v))
    return t


def split_bar(total, generation, peak, width, color, dim_color: str | None = None):
    """Bar whose solid part is generation $ (`━`) and whose dim part is cache-read $ (`╍`), scaled against `peak`."""
    width = max(2, width)
    fill = round(total / peak * width) if peak else 0
    gen_fill = min(fill, round(generation / peak * width)) if peak else 0
    t = Text("━" * gen_fill, style=color)
    cache_style = dim_color or Color.parse(PANEL).blend(Color.parse(color), 0.55).hex
    t.append("╍" * (fill - gen_fill), style=cache_style)
    t.append("┄" * (width - fill), style=TRACK)
    return t


def money(value):
    if value >= 10_000:
        return f"${value / 1000:,.1f}k"
    return f"${value:,.0f}" if value >= 10 else f"${value:,.1f}"


def tok_count(value: float) -> str:
    if value >= 1_000_000_000:
        return f"{value / 1_000_000_000:.2f}B" if value < 10_000_000_000 else f"{value / 1_000_000_000:.1f}B"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return f"{value:.0f}"
