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
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from rich import box
from rich.console import Console, Group
from rich.panel import Panel
from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult, SkipAction
from textual.binding import Binding
from textual.color import Color
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widget import Widget
from textual.widgets import Button, Footer, Input, Static

from . import codex_credits, codex_plans
from . import insights as insight_rules
from . import procs as proc_scan
from . import pulse as pulse_stats
from .forecast import Estimate, estimate
from .models import Account, Benefit, ProviderState, empty_ultra_window, is_short_key, is_weekly_key
from .rotation import Policy, decide
from .service import explain

# ── palette (4-layer semantic system · dual-verified for 24-bit Truecolor & tmux-256color) ─────────────
BG, PANEL, RAISED = "#0b0e14", "#10141b", "#171d27"
FG, SOFT, MUTED = "#e8edf4", "#b4bdcb", "#7d8799"
TRACK, LINE, CAP = "#303846", "#262e3b", "#455268"
# CVD-safe status scale (seafoam-teal carries strong blue S-cone signal for Deuteranopia/Protanopia):
OK_BAR, OK, WARN, BAD = "#2eb8ac", "#3ecf8e", "#f5be41", "#ff5964"
ACCENT, PULSE_GOLD, RHYTHM_TICK = "#8b95ff", "#f5d487", "#7dc4e4"
COLORS = {"claude": "#e0825a", "codex": "#4fd1b5", "agy": "#7fb3ff"}
FAMILY_DIM = {"claude": "#9c523e", "codex": "#165752", "agy": "#4a5378"}
ALERT_BAD = "bold #ffe4e6 on #87262c"
ALERT_WARN = "bold #fff0ad on #785c22"
ALERT_OK = "bold #d4fff3 on #1b7862"
ALERT_ROUTE = "bold #e3eeff on #295a96"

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
PULSE_MIN = 38
BLOCKS = "▁▂▃▄▅▆▇█"


# ── formatting & clipboard helpers ─────────────────────────────────────────────
POOLED_CODEX_PLANS = frozenset({"education", "edu", "team", "business", "enterprise"})
WSL_CLIP_PATHS = ("/mnt/c/Windows/System32/clip.exe", "/mnt/c/WINDOWS/system32/clip.exe")
_CLIP_LOCK = threading.Lock()
_clip_pending: str | None = None
_clip_worker_active = False


def clean_selected_text(raw: str | None) -> str:
    """Strip fixed-width right-padding spaces added by `fit()` while keeping line breaks and indentation."""
    if not raw:
        return ""
    cleaned = "\n".join(line.rstrip(" ") for line in raw.splitlines()).strip("\n")
    return cleaned if cleaned.strip() else ""


def _write_external_clipboard(text: str) -> None:
    """Best-effort sync to tmux paste buffer + OS clipboard (WSL clip.exe / macOS / Wayland / X11)."""
    utf8 = text.encode("utf-8")
    if os.environ.get("TMUX"):
        tmux_bin = shutil.which("tmux")
        if tmux_bin:
            try:
                subprocess.run(
                    [tmux_bin, "load-buffer", "-w", "-"],
                    input=utf8,
                    timeout=1.5,
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except (OSError, subprocess.SubprocessError):
                pass
    clip_exe = shutil.which("clip.exe") or next((p for p in WSL_CLIP_PATHS if os.path.isfile(p)), None)
    if clip_exe:
        try:
            # `utf-16` prepends the UTF-16LE BOM (FF FE) so clip.exe preserves Korean & Unicode glyphs.
            res = subprocess.run(
                [clip_exe],
                input=text.encode("utf-16"),
                timeout=1.5,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if res.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    candidates: list[list[str]] = []
    if sys.platform == "darwin" and (pbcopy := shutil.which("pbcopy")):
        candidates.append([pbcopy])
    if os.environ.get("WAYLAND_DISPLAY") and (wl_copy := shutil.which("wl-copy")):
        candidates.append([wl_copy])
    if os.environ.get("DISPLAY"):
        if xclip := shutil.which("xclip"):
            candidates.append([xclip, "-selection", "clipboard"])
        elif xsel := shutil.which("xsel"):
            candidates.append([xsel, "--clipboard", "--input"])
    for argv in candidates:
        try:
            res = subprocess.run(
                argv,
                input=utf8,
                timeout=1.5,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if res.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            continue


def _drain_external_clipboard() -> None:
    global _clip_pending, _clip_worker_active
    try:
        while True:
            with _CLIP_LOCK:
                text = _clip_pending
                _clip_pending = None
                if text is None:
                    _clip_worker_active = False
                    return
            try:
                _write_external_clipboard(text)
            except Exception:
                pass
    finally:
        with _CLIP_LOCK:
            _clip_worker_active = False


def copy_text_everywhere(app: App, text: str) -> None:
    """Copy via OSC 52 (`app.copy_to_clipboard`) and asynchronously mirror to tmux/OS clipboards."""
    global _clip_pending, _clip_worker_active
    app.copy_to_clipboard(text)
    if getattr(app, "is_headless", False):
        return
    with _CLIP_LOCK:
        _clip_pending = text
        if _clip_worker_active:
            return
        _clip_worker_active = True
    threading.Thread(target=_drain_external_clipboard, daemon=True).start()


def copy_preview_label(text: str) -> tuple[str, str]:
    """Return `(short_preview, meta)` for copy confirmation toasts and `#status`."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    first = re.sub(r"\s+", " ", lines[0]) if lines else text.strip()
    preview = f'"{first[:26]}…"' if len(first) > 27 else f'"{first}"'
    total_lines = text.count("\n") + 1
    meta = f"{total_lines} lines · {len(text)} chars" if total_lines > 1 else f"{len(text)} chars"
    return preview, meta


def is_pooled_codex_plan(account: Account) -> bool:
    return account.provider == "codex" and (account.plan or "").strip().lower() in POOLED_CODEX_PLANS


def _short_codex_labels(models: list[str]) -> list[str]:
    base = [re.sub(r"^gpt-\d+(?:\.\d+)?-", "", m) or m for m in models]
    out: list[str] = []
    for m, short in zip(models, base):
        if short == "codex" or base.count(short) > 1:
            out.append(re.sub(r"^gpt-", "", m) or m)
        else:
            out.append(short)
    return out


def _credit_amount(credits: float) -> str:
    if credits >= 1000:
        return f"{credits / 1000:.1f}k cr"
    return f"{round(credits):,.0f} cr"


def card_benefits(account: Account) -> list[Benefit]:
    """Benefits rendered as dedicated rows on roomy/full cards, with pooled Codex credits clarified."""
    pooled = is_pooled_codex_plan(account)
    edu = account.provider == "codex" and (account.plan or "").strip().lower() in {"education", "edu"}
    has_allowance = any(b.label == "Included credits" for b in account.benefits)
    out: list[Benefit] = []
    for b in account.benefits:
        if b.source == "meta":
            continue
        if pooled and b.label == "Reset coupons" and re.match(r"^\s*0\b", b.value):
            continue
        if account.provider == "codex" and b.label == "Credits" and "balance not disclosed" in b.value:
            if has_allowance:
                continue
            prefix = "monthly Edu pool" if edu else "overflow pool"
            extra = ""
            if "(" in b.value and b.value.endswith(")"):
                extra = " " + b.value[b.value.index("(") :]
            out.append(Benefit("Credits", f"{prefix} · used only after 5h/7d hit 100%{extra}", b.source))
            continue
        out.append(b)
    return out


def _codex_credit_context(account: Account):
    """Extract `(active, balance, undisclosed, limit_reached, allowance, no_credits)` for a Codex account."""
    if account.provider != "codex" or account.api_key:
        return False, None, False, False, None, False
    by_label = {b.label: b.value for b in account.benefits}
    cred_val = by_label.get("Credits")
    allowance = by_label.get("Included credits")
    limit_reached = by_label.get("Credit status") == "limit reached"
    balance: float | None = None
    undisclosed = False
    explicit_none = False
    if cred_val is not None:
        if "balance not disclosed" in cred_val:
            undisclosed = True
        elif cred_val.strip().lower() == "none":
            explicit_none = True
        elif cred_val.lower() != "unlimited (provider response)":
            head = cred_val.split(" (")[0].split(" · ")[0].strip()
            try:
                balance = float(head)
            except ValueError:
                pass
    no_credits = (
        (explicit_none or (balance is not None and balance <= 0 and not undisclosed))
        and allowance is None
        and not limit_reached
    )
    active_info = (
        is_pooled_codex_plan(account)
        or undisclosed
        or limit_reached
        or allowance is not None
        or (balance is not None and balance > 0)
    )
    return active_info, balance, undisclosed, limit_reached, allowance, no_credits


def _parse_allowance_remaining(allowance: str | None) -> float | None:
    if not allowance:
        return None
    for pat in (r"\((\d+(?:\.\d+)?)\s+left\b", r"\bremaining\s+(\d+(?:\.\d+)?)"):
        m = re.search(pat, allowance)
        if m:
            return float(m.group(1))
    rm = RATIO.match(allowance)
    if rm:
        return max(0.0, float(rm.group(2)) - float(rm.group(1)))
    return None


def _meta_benefit_map(account: Account) -> dict[str, str]:
    return {b.label: b.value for b in account.benefits if b.source == "meta"}


def codex_credit_detail_lines(account: Account, pulse, key_width: int, width: int) -> list[Text]:
    """Two high-signal inspector rows explaining Codex monthly/Edu credits & concrete session sizing."""
    active_info, balance, undisclosed, limit_reached, allowance, no_credits = _codex_credit_context(account)
    if not active_info:
        return []
    rate = codex_credits.CODEX_CREDITS_PER_USD
    meta_map = _meta_benefit_map(account)
    cap_reset = meta_map.get("Cap reset", "")
    cap_offset = meta_map.get("Cap offset", "")
    edu = (account.plan or "").strip().lower() in {"education", "edu"}
    pool_key = "Edu pool" if edu else "Credits"
    row1 = fit(Text(pool_key, style=MUTED), key_width) + Text("  ")
    if limit_reached:
        cap_note = f" ({allowance})" if allowance else ""
        row1.append(f"monthly credit cap reached{cap_note} · included 5h/Weekly windows only until reset", style=WARN)
    elif no_credits and not allowance:
        row1.append("5h & Weekly windows only · no overflow credits reported on this account", style=MUTED)
    elif balance is not None and balance > 0:
        cap_prefix = f"cap {allowance} · " if allowance else ""
        row1.append(
            f"{cap_prefix}{balance:,.0f} cr (≈ {money(balance / rate)} API) · spent only after 5h/Weekly hit 100%",
            style=SOFT,
        )
    elif allowance or is_pooled_codex_plan(account) or undisclosed:
        if allowance:
            rem_allow = _parse_allowance_remaining(allowance)
            is_saved_cap = any(b.label == "Included credits" and b.source == "saved" for b in account.benefits)
            row1.append(f"cap {allowance}", style=FG)
            if rem_allow is not None and is_saved_cap:
                row1.append(f" ({rem_allow:,.0f} cr left · local)", style=SOFT)
            if cap_reset and cap_reset != "provider":
                row1.append(f" [{cap_reset}]", style=MUTED)
            if cap_offset:
                row1.append(f" ({cap_offset})", style=WARN)
            row1.append(" · 5h/Weekly spend first (0 cr)", style=SOFT)
        else:
            row1.append("5h & Weekly spend first (0 cr) · monthly pool only after 100%", style=SOFT)
            row1.append(f" ({int(rate)} cr ≈ $1 API · press c to set cap)", style=MUTED)
    else:
        row1.append(f"{allowance} · spent after 5h/Weekly hit 100% ({int(rate)} cr ≈ $1 API)", style=SOFT)

    stats = getattr(pulse, "codex_credits", None)
    row2 = fit(Text("Estimate", style=MUTED), key_width) + Text("  ")
    if stats is not None:
        sess_cnt, mtd_usd = stats.account_mtd.get(account.account_id, (0, 0.0)) if account.account_id else (0, 0.0)
        ov_map = getattr(stats, "account_overage", None) or {}
        ov_sess, ov_usd = ov_map.get(account.account_id, (0, 0.0)) if account.account_id else (0, 0.0)
        if ov_usd > 0:
            row2.append(
                f"billed {_credit_amount(ov_usd * rate)} in {ov_sess} overage sess ({sess_cnt} sess total)",
                style=WARN,
            )
        elif sess_cnt > 0:
            row2.append(
                f"0 cr billed ({sess_cnt} sess / {money(mtd_usd)} absorbed by 5h/7d)",
                style=OK,
            )
        else:
            row2.append("0 cr billed (0 local sess this cycle)", style=MUTED)
        medians = list((getattr(stats, "model_medians", ()) or ())[:2])
        if medians:
            short_names = _short_codex_labels([m for m, _u, _n in medians])
            parts = [
                f"{sname} ~{_credit_amount(u * rate)} ({money(u)})"
                for sname, (_m, u, _n) in zip(short_names, medians)
            ]
            row2.append(" · median: " + ", ".join(parts), style=SOFT)
            rem_allow = _parse_allowance_remaining(allowance)
            if not no_credits and not limit_reached:
                if rem_allow is not None:
                    ref_cr, tag = rem_allow, f"{rem_allow:,.0f} cr left"
                elif balance is not None and balance > 0:
                    ref_cr, tag = balance, f"{balance:,.0f} cr"
                else:
                    ref_cr, tag = 500.0, "e.g. 500 cr"
                if ref_cr > 0:
                    fits = [
                        f"{max(0, int(ref_cr // max(1.0, u * rate)))} {sname}"
                        for sname, (_m, u, _n) in zip(short_names, medians)
                    ]
                    row2.append(f" · {tag} ≈ " + " / ".join(fits), style=ACCENT)
        else:
            row2.append(" · 1,000 cr = $40 API · typical session ~30–200 cr by model", style=SOFT)
    else:
        row2.append("1,000 cr = $40 API ($0.04/cr) · typical coding session ~30–200 cr by model", style=SOFT)
    return [fit(row1, width), fit(row2, width)]


def append_codex_credit_guide(body: Text, account: Account, pulse) -> None:
    """Detailed Codex credit & Education allowance guide for `AccountInfoDialog` (`i`)."""
    active_info, balance, undisclosed, limit_reached, allowance, no_credits = _codex_credit_context(account)
    if not active_info:
        return
    rate = codex_credits.CODEX_CREDITS_PER_USD
    meta_map = _meta_benefit_map(account)
    edu = (account.plan or "").strip().lower() in {"education", "edu"}
    title = "Codex Edu & monthly credits" if edu else "Codex credits & overage guide"
    body.append(f"\n{title}\n", style="bold")
    body.append("Billing order: ", style=MUTED)
    body.append(
        "Included 5-hour and Weekly windows spend first (0 credits). "
        "Monthly/workspace credits are drawn only after either window reaches 100%.\n",
        style=SOFT,
    )
    if limit_reached:
        body.append("Status: ", style=MUTED)
        body.append("Monthly credit cap is currently reached; usage relies on 5h/Weekly windows.\n", style=WARN)
    elif no_credits and not allowance:
        body.append("Status: ", style=MUTED)
        body.append("No overflow credits are currently reported for this account.\n", style=MUTED)
    else:
        if balance is not None and balance > 0:
            body.append("Available balance: ", style=MUTED)
            body.append(f"{balance:,.0f} credits (≈ {money(balance / rate)} at API rates)\n", style=FG)
        if undisclosed:
            body.append("Pool visibility: ", style=MUTED)
            body.append(
                "OpenAI reports credits available (`has_credits=true`) without disclosing your institution's "
                "balance. Press `c` to set your personal monthly cap & reset schedule for local overage tracking.\n",
                style=SOFT,
            )
        if allowance:
            body.append("Monthly cap: ", style=MUTED)
            body.append(f"{allowance}", style=FG)
            if meta_map.get("Cap reset"):
                body.append(f"  ({meta_map['Cap reset']})", style=MUTED)
            if meta_map.get("Cap offset"):
                body.append(f"  · {meta_map['Cap offset']}", style=WARN)
            body.append("\n")
    body.append("Credit unit: ", style=MUTED)
    body.append(
        f"1,000 credits = $40 at OpenAI API token rates ({int(rate)} credits ≈ $1.00; Fast mode 2×).\n",
        style=SOFT,
    )
    stats = getattr(pulse, "codex_credits", None)
    if stats is None:
        return
    sess_cnt, mtd_usd = stats.account_mtd.get(account.account_id, (0, 0.0)) if account.account_id else (0, 0.0)
    ov_map = getattr(stats, "account_overage", None) or {}
    ov_sess, ov_usd = ov_map.get(account.account_id, (0, 0.0)) if account.account_id else (0, 0.0)
    body.append("This cycle (local): ", style=MUTED)
    if ov_usd > 0:
        body.append(
            f"{_credit_amount(ov_usd * rate)} billed across {ov_sess} overage sessions "
            f"({sess_cnt} total sessions · {money(mtd_usd)} API-equiv)\n",
            style=WARN,
        )
    elif sess_cnt > 0:
        body.append(
            f"0 credits billed · {sess_cnt} local sessions ({money(mtd_usd)} API-equiv absorbed by 5h/Weekly)\n",
            style=OK,
        )
    else:
        body.append("0 local sessions recorded in the current cycle\n", style=MUTED)
    medians = getattr(stats, "model_medians", ()) or ()
    rem_allow = _parse_allowance_remaining(allowance)
    if medians:
        body.append("Your workload sizing (30d median per session on this machine):\n", style=MUTED)
        for model, med_usd, count in medians[:3]:
            med_cr = max(1.0, med_usd * rate)
            if rem_allow is not None and rem_allow > 0:
                s_rem = int(rem_allow // med_cr)
                cap_part = f"{rem_allow:,.0f} cr left ≈ {s_rem} sessions · 1,000 cr ≈ {int(1000 // med_cr)} sessions"
            else:
                cap_part = f"500 cr ≈ {int(500 // med_cr)} sessions · 1,000 cr ≈ {int(1000 // med_cr)} sessions"
            body.append(
                f"  • {model} (n={count}): ~{_credit_amount(med_cr)} / session ({money(med_usd)}) → {cap_part}\n",
                style=SOFT,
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
    pct_style = (
        f"bold underline {BAD}"
        if used >= 90
        else f"bold {WARN}"
        if used >= 70
        else OK_BAR
    )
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
    rows = len(card_benefits(account))  # plan/coverage facts live in the details pane
    return 1 + max(1, n) + rows  # roomy and full: one row per coupon / credit fact


def label_column(account, density):
    labels = [Text(window_label(w)).cell_len for w in account.windows]
    if shows_benefit_rows(density):
        labels += [Text(BENEFIT_LABEL.get(b.label, b.label)).cell_len for b in card_benefits(account)]
    return min(18, max(labels, default=0))


def benefit_line(benefit, label_width, width, density, columns=None):
    """A coupon / credit / plan fact rendered on the same grid as a quota window; `a / b` values get a bar."""
    line = fit(Text(BENEFIT_LABEL.get(benefit.label, benefit.label), style=MUTED), label_width)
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
INTERNAL_META_LABELS = frozenset({"Subscription start", "Allow reset", "Cap reset", "Cap offset"})


def brief_parts(benefits) -> list[str]:
    """Each coupon/credit fact as glyph + value ("¤ 41,851", "⟲ 2"), most important first (credits before
    coupons), for the header of a compact or dense card where no benefit rows exist."""
    has_allowance = any(b.label == "Included credits" for b in benefits)
    facts = sorted(
        (b for b in benefits if b.label != "Auth" and b.source != "meta"),
        key=lambda b: BRIEF_ORDER.get(b.label, 9),
    )
    parts = []
    for b in facts:
        raw_head = b.value.split(" · ")[0].strip()
        if b.label == "Credits":
            if raw_head.lower() == "none":
                continue
            if "balance not disclosed" in b.value or raw_head.lower() == "available":
                if has_allowance:
                    continue
                value = "pool"
            else:
                num_head = raw_head.split(" (")[0].strip()
                try:
                    num_val = float(num_head)
                    if num_val <= 0:
                        continue
                    value = f"{num_val:,.0f}"
                except ValueError:
                    value = raw_head
        elif b.label == "Included credits":
            rem = _parse_allowance_remaining(b.value)
            value = f"{rem:,.0f}" if rem is not None else raw_head
        elif b.label == "Reset coupons":
            match = re.match(r"\s*(\d+)", raw_head)
            if match and int(match.group(1)) == 0:
                continue
            value = match.group(1) if match else raw_head
        else:
            value = raw_head
        parts.append(f"{GLYPH.get(b.label, b.label.lower())} {value}")
    return parts


# Two-level family badge scales (1 hue per provider stepped by tier + single antique gold crown for `$500 Pro+`):
# Dual-verified in 24-bit Truecolor AND `tmux-256color` (`bg` 8-bit indices: 95, 131, 23, 29, 60, 24, 136).
BADGE_CLAUDE_LITE = "#f0c7b4 on #7d4a44"  # Claude Pro / Max / Plus (warm rose-clay; 256-idx 217 on 95)
BADGE_CLAUDE_HIGH = "bold #ffe8dc on #9c523e"  # Claude Ultra (rich terracotta; 256-idx 224 on 131)
BADGE_CODEX_LITE = "#a6e3d6 on #165752"  # Codex Edu / Team / Plus / Pro- (deep pine-teal; 256-idx 152 on 23)
BADGE_CODEX_HIGH = "#d4fff3 on #1b7862"  # Codex Pro (crisp viridian; 256-idx 194 on 29)
BADGE_AGY_LITE = "#b8ccf0 on #4a5378"  # AGY Ultra- / Pro / Plus (dusk slate-indigo; 256-idx 153 on 60)
BADGE_AGY_HIGH = "bold #e3eeff on #295a96"  # AGY Ultra (deep celestial cobalt; 256-idx 195 on 24)
BADGE_APEX = "bold #fff0ad on #9e7316"  # $500 Pro+ crown (warm champagne on antique gold; 256-idx 229 on 136)
BADGE_STD = "#e4e4e4 on #3b3e45"  # Fallback neutral pill (256-idx 254 on 237)
BADGE_HIGH = BADGE_AGY_HIGH
BADGE_LITE = BADGE_CODEX_LITE


def plan_badge(provider: str, plan: str | None) -> tuple[str, str]:
    """Return `(compact_label, rich_style)` using each provider family's tinted pill scale (`Pro+` = crown gold)."""
    raw = (plan or "").strip()
    if not raw:
        return "", ""
    short_map = {
        "Pro $500": "Pro+",
        "Pro+": "Pro+",
        "Pro $200": "Pro",
        "Pro $100": "Pro-",
        "Pro-": "Pro-",
        "Ultra Lite": "Ultra-",
        "Ultra-": "Ultra-",
        "Max 20x": "Ultra",
        "Max 5x": "Max",
        "Education": "Edu",
        "Enterprise": "Ent",
        "Business": "Biz",
    }
    label = short_map.get(raw, raw)
    if label == "Pro+":
        return label, BADGE_APEX
    if provider == "claude":
        return label, BADGE_CLAUDE_HIGH if label == "Ultra" else BADGE_CLAUDE_LITE
    if provider == "codex":
        return label, BADGE_CODEX_HIGH if label == "Pro" else BADGE_CODEX_LITE
    if provider == "agy":
        return label, BADGE_AGY_HIGH if label == "Ultra" else BADGE_AGY_LITE
    return label, BADGE_STD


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
        status_label = "stale" if a.status == "ok" else a.status
        flags.append((f"{status_label} · {when}", WARN))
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
            badge = Text(f" {b_text} ", style=b_style) if b_text else Text("")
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
                    best = (score, candidate, Text(" · ".join(shown), style=MUTED))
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
    line.append_text(bar(w.used, columns.bar, pace(a, w, now), rhythm_mark(a, w, now, data.rhythm)))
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
    chunk.append_text(bar(w.used, columns.bar, pace(a, w, now), rhythm_mark(a, w, now, data.rhythm)))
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
    dotted one, API keys the diamond; the plan badge and countdowns live in the details pane."""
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
        lines.extend(
            benefit_line(b, columns.label, width, density, columns) for b in card_benefits(a)
        )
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
                cost,
                data.gen_cost.get(provider, 0.0),
                peak,
                bar_width,
                provider_color(provider),
                dim_color=FAMILY_DIM.get(provider),
            )
            lines.append(fit(label + Text(" ") + chart + Text("  ") + amount, width))
        total = Text("≈ ", style=MUTED)
        total.append(money(data.api_total), style=f"bold {FG}")
        if data.plan_total:
            total.append(f" vs {money(data.plan_total)}/mo paid · ", style=MUTED)
            total.append(f"{data.api_total / data.plan_total:.1f}×", style=f"bold {OK}")
        total.append(" · today ", style=MUTED)
        total.append(f"+{money(data.today_cost)}", style=f"bold {OK}" if data.today_cost > 0 else SOFT)
        if not compact and data.month_elapsed < 0.97:
            total.append(f" · month pace {money(data.projected)}", style=MUTED)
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
                    tline.append(" · cache hit ", style=MUTED)
                    tline.append(f"{hit:.0f}%", style=OK if hit >= 70 else SOFT)
                tline.append(" · out ", style=MUTED)
                tline.append(tok_count(out_tok), style=SOFT)
                lines.append(fit(tline, width))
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
            detail = Text()
            for idx_m, (m, c) in enumerate(top):
                if idx_m:
                    detail.append("  ·  ", style=MUTED)
                mp = model_provider(m)
                if mp:
                    detail.append("● ", style=provider_color(mp))
                short_m = m.replace("claude-", "").replace("gemini-", "gem-")
                detail.append(f"{short_m} ", style=SOFT)
                detail.append(money(c), style=FG)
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
            t = Text(" STOP? ", style=ALERT_BAD)
            t.append(f" {ins.stop.reason} · {ins.stop.ratio:,.0f} read tok per output tok", style=SOFT)
            if ins.stop.recover_at:
                t.append(f" · 5h back {clock(ins.stop.recover_at)}", style=MUTED)
            rows.append(t)
        for provider, bo in ins.blackouts.items():
            if bo.gap_s > 0 and bo.first_reset_s is not None:
                t = Text(" BLACKOUT ", style=ALERT_WARN)
                t.append(f" {name(provider)} ", style=provider_color(provider))
                t.append(
                    f"{clock(now + bo.runway_s)}–{clock(now + bo.first_reset_s)} ({countdown(bo.gap_s)})",
                    style=WARN,
                )
                t.append(f" · every account locked in {countdown(bo.runway_s)}", style=SOFT)
                rows.append(t)
        if ins.failover is not None:
            f = ins.failover
            t = Text(" ROUTE ", style=ALERT_ROUTE)
            t.append(f" {name(f.hot)} +{f.hot_dev:.0f} pt, {name(f.cool)} {f.cool_dev:.0f} pt", style=SOFT)
            if f.minutes:
                t.append(f" → {name(f.cool)} for ~{countdown(f.minutes * 60)}", style=MUTED)
            rows.append(t)
        for provider, pw in ins.prewarms.items():
            t = Text(" PRE-WARM ", style=ALERT_OK)
            t.append(f" {name(provider)} active out in {countdown(pw.active_exhaust_s)} → ping #{pw.slot} now", style=SOFT)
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
        ticks = ((0, "0h"), (6, "6h"), (12, "12h"), (18, "18h"), (22, "23h")) if cells == 24 else ((0, "0h"), (3, "6h"), (6, "12h"), (9, "18h"))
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
        caption = Text(f"peak {peak_hour:02d}–{(peak_hour + 1) % 24:02d}h", style=PULSE_GOLD)
        if use_cost:
            caption.append(f" · {money(values[peak_hour])} in 7d · ▲ now", style=MUTED)
        else:
            points = f"{data.total_points:,.1f}" if data.total_points < 10 else f"{data.total_points:,.0f}"
            caption.append(f" · {points} pt in 7d · ▲ now", style=MUTED)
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
        span_label = f"Last {len(shown_series)} days" if 0 < len(shown_series) < len(series) else "Last 7 days"
        lines = [
            Text(
                f"{span_label} · API $ per day" if use_cost else f"{span_label} · quota points per day",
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
                    split_bar(value, splits.get(label, (value, 0.0))[0], peak, bar_width, colour, dim_color=dim_c)
                )
            else:
                fill = round(value / peak * bar_width)
                line.append("━" * fill, style=colour)
                line.append("┄" * (bar_width - fill), style=TRACK)
            line.append(
                f" {money(value) if use_cost else f'{value:4.0f}':>7}",
                style=f"bold {FG}" if is_today else MUTED,
            )
            if show_gen:
                line.append(f"  gen {money(splits.get(label, (0.0, 0.0))[0])}", style=SOFT if is_today else MUTED)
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


def _toolbar_button(*args, **kwargs) -> Button:
    btn = Button(*args, **kwargs)
    btn.can_focus = False
    return btn


class _CopyScreenMixin:
    """Ensure `Ctrl+C` / `Cmd+C` (`screen.copy_text`) strips `fit()` padding and triggers toast + OS clipboard."""

    def action_copy_text(self) -> None:
        text = clean_selected_text(self.get_selected_text())
        if not text:
            raise SkipAction()
        if hasattr(self.app, "copy_and_announce"):
            self.app.copy_and_announce(text)
        else:
            self.app.copy_to_clipboard(text)


class SwitchDialog(_CopyScreenMixin, ModalScreen[bool]):
    CSS = f"""
    SwitchDialog {{ align: center middle; background: {BG} 70%; }}
    #dialog {{ width: 90%; max-width: 66; height: auto; padding: 1 2; background: {PANEL}; border: round {ACCENT};
              border-title-style: bold; }}
    #dialog Horizontal {{ height: 3; margin-top: 1; align-horizontal: right; }}
    #dialog Button {{ margin-left: 2; min-width: 10; }}
    """
    BINDINGS = [
        Binding("escape,q", "cancel", "Cancel", show=False),
        Binding("left,h,up,k", "focus_prev", "Previous", show=False),
        Binding("right,l,down,j", "focus_next", "Next", show=False),
    ]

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

    default_focus_id = "#confirm"

    def on_mount(self):
        self.query_one(self.default_focus_id, Button).focus()

    def on_button_pressed(self, event):
        self.dismiss(event.button.id == "confirm")

    def action_cancel(self):
        self.dismiss(False)

    def action_focus_prev(self):
        self.focus_previous()

    def action_focus_next(self):
        self.focus_next()


class RemoveDialog(SwitchDialog):
    CSS = SwitchDialog.CSS.replace("SwitchDialog", "RemoveDialog")
    default_focus_id = "#cancel"

    def compose(self):
        account = self.account
        body = Text(
            f"Remove saved {account.provider.upper()} account #{account.slot} {account.label}?\n\n", style=FG
        )
        body.append(
            "This removes its saved credentials and account entry. Current CLI login and conversation history are kept.\n",
            style=MUTED,
        )
        if account.active:
            body.append(
                "\nThis is the active account. Its current CLI login will remain unmanaged.\n", style=WARN
            )
        with Vertical(id="dialog") as dialog:
            dialog.border_title = " Remove saved account "
            yield Static(body)
            with Horizontal():
                yield Button("Cancel", id="cancel")
                yield Button("Remove", id="confirm", variant="error")


class AccountInfoDialog(_CopyScreenMixin, ModalScreen):
    CSS = f"""
    AccountInfoDialog {{ align: center middle; background: {BG} 70%; }}
    #account-info {{ width: 90%; max-width: 80; height: 85%; padding: 1 2; background: {PANEL};
                     border: round {ACCENT}; }}
    #account-info VerticalScroll {{ height: 1fr; }}
    #account-info Horizontal {{ height: 3; align-horizontal: right; }}
    """
    BINDINGS = [
        ("escape,i,q", "close", "Close"),
        Binding("y", "yank", "Copy", show=False),
        Binding("c", "edit_cap", "Cap", show=False),
    ]

    def __init__(self, account, data=None, pulse=None):
        super().__init__()
        self.account = account
        self.data = data
        self._pulse = pulse

    def body_text(self):
        a = self.account
        now = time.time()
        fresh = a.fresh(now)
        pulse = self._pulse
        if pulse is None:
            try:
                pulse = getattr(self.app, "pulse", None)
            except Exception:
                pulse = None
        body = Text(
            f"{a.provider.upper()}  #{a.slot} {a.label}\n", style=f"bold {provider_color(a.provider)}"
        )
        status_text = f"{a.status} (stale)" if a.status == "ok" and not fresh else a.status
        body.append(f"Usage status: {status_text}\n", style=OK if fresh else WARN)
        if a.diagnostic:
            body.append(a.diagnostic + "\n", style=WARN)
        if a.plan:
            body.append(f"Plan: {a.plan}", style=SOFT)
            b_short, _ = plan_badge(a.provider, a.plan)
            has_plan_source = any(b.label == "Plan source" for b in a.benefits)
            if a.provider == "codex" and not a.api_key and not has_plan_source:
                if a.plan == "Pro $500":
                    body.append("  (badge Pro+ · $500/mo OpenAI Pro Max)", style=MUTED)
                elif a.plan == "Pro $100":
                    body.append("  (badge Pro- · $100/mo)", style=MUTED)
                elif a.plan == "Pro":
                    body.append("  ($200/mo default · press c to override 100 / 200 / 500)", style=MUTED)
            elif b_short and b_short != a.plan:
                body.append(f"  (card badge {b_short})", style=MUTED)
            body.append("\n")
        body.append(
            f"Active: {'yes' if a.active else 'no'} · Excluded: {'yes' if a.disabled else 'no'}\n",
            style=MUTED,
        )
        for label, value in (
            ("Last successful usage reading", a.observed_at),
            ("Saved access token expires", a.access_expires_at),
            ("Saved login expires", a.login_expires_at),
            ("Next usage retry", a.retry_at),
        ):
            if value:
                suffix = " (past)" if "expires" in label and value <= now else ""
                body.append(
                    f"{label}: {datetime.fromtimestamp(value):%Y-%m-%d %H:%M:%S %Z}{suffix}\n", style=SOFT
                )
        visible_benefits = [
            b for b in a.benefits if not (b.source == "meta" and b.label in INTERNAL_META_LABELS)
        ]
        if visible_benefits:
            body.append("\nBenefits & coverage\n", style="bold")
            for b in visible_benefits:
                body.append(f"{BENEFIT_LABEL.get(b.label, b.label)}: ", style=MUTED)
                body.append(f"{b.value}\n", style=SOFT)
        append_codex_credit_guide(body, a, pulse)
        body.append(f"\nUsage windows ({datetime.now().astimezone().tzname()})\n", style="bold")
        if not a.windows:
            body.append("No successful reading is available.\n", style=MUTED)
        for index, window in enumerate(a.windows):
            if _inactive_ultra_five_hour(a, window):
                body.append("5 hour: no active reset window reported (0% placeholder on Ultra).\n", style=MUTED)
                continue
            used = f"{window.used:g}% used" if window.used is not None else "unknown"
            reset = f" · resets {reset_clock(window.resets_at)}" if window.resets_at else ""
            idle_note = " (idle · starts on use)" if idle_window_clock(a, window, now) else ""
            body.append(f"{window.label}: {used}{reset}{idle_note}\n", style=SOFT)
            if self.data is not None:
                result = current_forecast(self.data, index, now)
                body.append("  ")
                body.append_text(forecast_text(result, used=window.used))
                body.append(f"  {result.reason}\n", style=MUTED)
                if fresh:
                    step = window_trend_text(window, self.data.samples[index], now, None, idle=True)
                    if step.plain:
                        body.append("  ")
                        body.append_text(step)
                        body.append("  recent quota activity\n", style=MUTED)
                event = early_mark(
                    window, self.data.early[index] if index < len(self.data.early) else None, now
                )
                if event:
                    body.append(
                        f"  past: early usage drop observed {datetime.fromtimestamp(event[0]):%m/%d %H:%M}"
                        f" · reset was due {datetime.fromtimestamp(event[1]):%m/%d %H:%M}"
                        f" · was {event[2]:.0f}% used · historical observation\n",
                        style=MUTED,
                    )

        ins = getattr(pulse, "insights", None)
        b_ins = ins.bindings.get(a.key) if ins is not None else None
        bo_ins = ins.blackouts.get(a.provider) if ins is not None else None
        if b_ins is not None or bo_ins is not None:
            body.append("\nOperational insights\n", style="bold")
            if b_ins is not None:
                body.append("Binding: ", style=MUTED)
                body.append(
                    f"{b_ins.binding} window · one full 5h burst costs {b_ins.weekly_per_burst:.0f} weekly pt"
                    f" · {b_ins.bursts_left:.1f} full bursts left",
                    style=SOFT,
                )
                if b_ins.per_day is not None:
                    body.append(f" ({b_ins.per_day:.1f}/day until weekly reset)", style=MUTED)
                body.append("\n")
            if bo_ins is not None:
                body.append("Chain: ", style=MUTED)
                if bo_ins.runway_s <= 0 and bo_ins.uncapped:
                    slots = ", ".join(f"#{s}" for s in bo_ins.uncapped)
                    body.append(f"no 5-hour cap on {slots} · weekly headroom governs\n", style=OK)
                else:
                    body.append(f"rotating every account lasts {countdown(bo_ins.runway_s)}", style=SOFT)
                    if bo_ins.uncapped:
                        slots = ", ".join(f"#{s}" for s in bo_ins.uncapped)
                        body.append(f" · no blackout ({slots} uncapped)", style=OK)
                    elif bo_ins.first_reset_s is not None:
                        body.append(f" · first 5h reset in {countdown(bo_ins.first_reset_s)}", style=MUTED)
                        body.append(
                            f" · blackout {countdown(bo_ins.gap_s)}" if bo_ins.gap_s > 0 else " · no blackout",
                            style=WARN if bo_ins.gap_s > 0 else OK,
                        )
                    body.append("\n")

        if not fresh and a.windows:
            body.append(
                "These are the last successful readings; this account is held out of automatic rotation.\n",
                style=WARN,
            )
        body.append("\n@ next reset · ! >=95% warning · x 100% used · ~ burn ETA · ? unknown\n", style=MUTED)
        body.append("▸ / ▸▸ / ▸▸▸ show recent quota activity (light / moderate / heavy).\n", style=MUTED)
        body.append(
            "~ estimates time to 100% if the recent pace continues; > @ means reset arrives before burnout.\n",
            style=MUTED,
        )
        body.append("\nClose, then press n to sign in again or d to remove the saved account.", style=MUTED)
        return body

    def compose(self):
        with Vertical(id="account-info") as panel:
            panel.border_title = " Account details "
            with VerticalScroll():
                yield Static(self.body_text(), id="account-info-body")
            with Horizontal():
                yield Button("Close", id="close-info")

    def on_mount(self):
        self.set_interval(5, self.update_body)

    def update_body(self):
        if getattr(self, "_selecting", False):
            return
        self.query_one("#account-info-body", Static).update(self.body_text())

    def on_button_pressed(self, event):
        self.dismiss()

    def action_close(self):
        self.dismiss()

    def action_yank(self):
        text = clean_selected_text(self.get_selected_text()) or self.account.label
        if text and hasattr(self.app, "copy_and_announce"):
            self.app.copy_and_announce(text)

    def action_edit_cap(self):
        if self.account.provider == "codex" and not self.account.api_key and hasattr(self.app, "action_credit_cap"):
            self.dismiss()
            self.app.action_credit_cap(from_modal=True)


def _saved_pro_tier(account: Account) -> int | None:
    if not codex_plans.is_pro_plan_label(account.plan):
        return None
    if not any(b.label == "Plan source" and "saved by you" in b.value for b in account.benefits):
        return None
    m = re.match(r"^Pro \$(100|200|500)$", (account.plan or "").strip())
    return int(m.group(1)) if m else None


class CreditCapDialog(
    _CopyScreenMixin,
    ModalScreen[tuple[str, codex_credits.CreditCapConfig | None, int | None] | None],
):
    """Configure a Codex account's Pro price tier ($100/$200/$500) and/or monthly credit cap & reset schedule."""

    CSS = f"""
    CreditCapDialog {{ align: center middle; background: {BG} 70%; }}
    #cap-dialog {{ width: 92%; max-width: 72; height: auto; max-height: 95%; overflow-y: auto;
                   padding: 1 2; background: {PANEL}; border: round {COLORS["codex"]};
                   border-title-style: bold; border-title-color: {COLORS["codex"]}; }}
    .cap-label {{ height: 1; color: {MUTED}; margin-top: 1; }}
    #cap-dialog Input {{ margin-top: 0; background: {RAISED}; border: tall {LINE}; color: {FG}; }}
    #cap-dialog Input:focus {{ border: tall {COLORS["codex"]}; }}
    #cap-error {{ height: auto; color: {WARN}; margin-top: 1; }}
    #cap-dialog Horizontal {{ height: 3; margin-top: 1; align-horizontal: right; }}
    #cap-dialog Button {{ margin-left: 1; min-width: 10; }}
    """
    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(
        self,
        account: Account,
        current: codex_credits.CreditCapConfig | None,
        auto_cycle: codex_credits.CreditCycle,
        observed_day: int | None = None,
        current_pro_tier: int | None = None,
    ):
        super().__init__()
        self.account = account
        self.current = current
        self.auto_cycle = auto_cycle
        self.observed_day = observed_day
        self.is_pro = not account.api_key and codex_plans.is_pro_plan_label(account.plan)
        self.current_pro_tier = current_pro_tier

    def compose(self):
        a = self.account
        intro = Text()
        intro.append(f"CODEX  #{a.slot} {a.label}", style=f"bold {COLORS['codex']}")
        if a.plan:
            intro.append(f"  ·  {a.plan}", style=SOFT)
        intro.append(
            "\n5h & Weekly windows spend first (0 credits). Local overage turns (100% window) are tracked "
            "automatically at OpenAI Rate Card rates (25 cr = $1 API).",
            style=MUTED,
        )
        auto_local = datetime.fromtimestamp(self.auto_cycle.resets_at).strftime("%m/%d %H:%M")
        reset_hint = f"Reset day UTC (auto → day {self.auto_cycle.reset_day} · next {auto_local}"
        if self.auto_cycle.billing_day and self.auto_cycle.billing_day != self.auto_cycle.reset_day:
            reset_hint += f" · contract day {self.auto_cycle.billing_day}"
        reset_hint += ")"
        cur_limit = f"{self.current.limit:g}" if self.current is not None else ""
        cur_reset = (
            str(self.current.reset_day)
            if self.current is not None and self.current.reset_day is not None
            else "auto"
        )
        cur_cycle = (
            codex_credits.infer_credit_cycle(a, time.time(), cap=self.current, observed_day=self.observed_day)
            if self.current is not None
            else self.auto_cycle
        )
        eff_offset = (
            self.current.offset
            if self.current is not None and self.current.offset_cycle == int(cur_cycle.cycle_start)
            else 0.0
        )
        cur_offset = f"{eff_offset:g}" if eff_offset else "0"
        with Vertical(id="cap-dialog") as box:
            box.border_title = " Codex Pro tier & credit cap " if self.is_pro else " Codex monthly credit cap "
            yield Static(intro)
            if self.is_pro:
                cur_tier = str(self.current_pro_tier) if self.current_pro_tier in codex_plans.PRO_TIERS else "auto"
                yield Static(
                    "Pro tier override ($/mo: auto, or 100 [Pro-] / 200 [Pro] / 500 [Pro+])",
                    classes="cap-label",
                )
                yield Input(value=cur_tier, placeholder="auto, 100 (Pro-), 200 (Pro), or 500 (Pro+)", id="cap-pro-tier")
            cap_lbl = (
                "Monthly credit cap (optional · blank = none)"
                if self.is_pro
                else "Monthly credit cap (e.g. 7000 for an Edu plan · leave blank to clear)"
            )
            yield Static(cap_lbl, classes="cap-label")
            yield Input(value=cur_limit, placeholder="e.g. 7000", id="cap-limit")
            yield Static(reset_hint, classes="cap-label")
            yield Input(value=cur_reset, placeholder="auto or 1..31", id="cap-reset")
            yield Static(
                "External usage offset this cycle (+N cr spent on ChatGPT Web / Cloud / other PCs)",
                classes="cap-label",
            )
            yield Input(value=cur_offset, placeholder="0", id="cap-offset")
            yield Static("", id="cap-error")
            with Horizontal():
                yield Button("Cancel", id="cancel")
                if self.current is not None or self.current_pro_tier is not None:
                    yield Button("Clear", id="clear", variant="warning")
                yield Button("Save", id="save", variant="success")

    def on_mount(self):
        target = "#cap-pro-tier" if (self.is_pro and self.current is None) else "#cap-limit"
        self.query_one(target, Input).focus()

    def _submit(self) -> None:
        raw_limit = self.query_one("#cap-limit", Input).value.strip().replace(",", "")
        raw_reset = self.query_one("#cap-reset", Input).value.strip().lower()
        raw_offset = self.query_one("#cap-offset", Input).value.strip().replace(",", "")
        err = self.query_one("#cap-error", Static)
        pro_tier: int | None = None
        if self.is_pro:
            raw_tier = self.query_one("#cap-pro-tier", Input).value.strip().lower().lstrip("$")
            tier_alias = {"pro+": "500", "pro-": "100", "pro": "200"}.get(raw_tier, raw_tier)
            if tier_alias and tier_alias != "auto":
                if not tier_alias.isdigit() or int(tier_alias) not in codex_plans.PRO_TIERS:
                    err.update("Pro tier must be 'auto', 100 (Pro-), 200 (Pro), or 500 (Pro+).")
                    return
                pro_tier = int(tier_alias)
        if not raw_limit:
            if self.is_pro:
                self.dismiss(("save", None, pro_tier))
            else:
                self.dismiss(("clear", None, None))
            return
        try:
            limit_val = float(raw_limit)
        except ValueError:
            err.update("Monthly credit cap must be a positive number (e.g. 7000).")
            return
        if not math.isfinite(limit_val) or limit_val <= 0:
            err.update("Monthly credit cap must be greater than 0.")
            return
        reset_day: int | None = None
        if raw_reset and raw_reset != "auto":
            if not raw_reset.isdigit() or not (1 <= int(raw_reset) <= 31):
                err.update("Reset day must be 'auto' or an integer from 1 to 31 (UTC).")
                return
            reset_day = int(raw_reset)
        offset_val = 0.0
        if raw_offset:
            try:
                offset_val = float(raw_offset)
            except ValueError:
                err.update("External usage offset must be a number (e.g. 0 or 250).")
                return
            if not math.isfinite(offset_val):
                err.update("External usage offset must be finite.")
                return
        target_cycle = codex_credits.infer_credit_cycle(
            self.account,
            time.time(),
            cap=codex_credits.CreditCapConfig(limit=limit_val, reset_day=reset_day),
            observed_day=self.observed_day,
        )
        cfg = codex_credits.CreditCapConfig(
            limit=limit_val,
            reset_day=reset_day,
            offset=offset_val,
            offset_cycle=int(target_cycle.cycle_start) if offset_val else None,
        )
        self.dismiss(("save", cfg, pro_tier))

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "cancel":
            self.dismiss(None)
        elif bid == "clear":
            self.dismiss(("clear", None, None))
        elif bid == "save":
            self._submit()

    def action_cancel(self) -> None:
        self.dismiss(None)


class EnrollDialog(_CopyScreenMixin, ModalScreen[str | None]):
    """Pick the provider to add an account for."""

    CSS = f"""
    EnrollDialog {{ align: center middle; background: {BG} 70%; }}
    #enroll {{ width: 90%; max-width: 70; height: auto; max-height: 95%; overflow-y: auto; padding: 1 2; background: {PANEL}; border: round {ACCENT};
              border-title-style: bold; border-title-color: {ACCENT}; }}
    #enroll Horizontal {{ height: 3; margin-top: 1; }}
    #enroll Button {{ margin-right: 1; min-width: 9; }}
    .enroll-label {{ height: 1; color: {MUTED}; margin-top: 1; }}
    """
    BINDINGS = [
        Binding("escape,q", "cancel", "Cancel", show=False),
        Binding("left,h,up,k", "focus_prev", "Previous", show=False),
        Binding("right,l,down,j", "focus_next", "Next", show=False),
    ]

    def __init__(self, providers, demo=False):
        super().__init__()
        self.providers = providers
        self.demo = demo

    def compose(self):
        body = Text("Save this shell's current CLI login, or sign in to another account.\n", style=FG)
        body.append(
            "Saving the current login uses its existing profile. A new sign-in uses a temporary profile.",
            style=MUTED,
        )
        if self.demo:
            body.append("\nDEMO · synthetic accounts only.", style=WARN)
        with Vertical(id="enroll") as box:
            box.border_title = " Add account "
            yield Static(body)
            yield Static("Save current login", classes="enroll-label")
            with Horizontal():
                for provider in self.providers.values():
                    yield Button(
                        {"claude": "Claude", "codex": "Codex", "agy": "AGY"}.get(provider.id, provider.title),
                        id=f"current-{provider.id}",
                    )
            yield Static("Sign in to another account", classes="enroll-label")
            with Horizontal():
                for provider in self.providers.values():
                    yield Button(
                        {"claude": "Claude", "codex": "Codex", "agy": "AGY"}.get(provider.id, provider.title),
                        id=f"enroll-{provider.id}",
                    )
            yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event):
        bid = event.button.id or ""
        self.dismiss(
            "current:" + bid[8:]
            if bid.startswith("current-")
            else bid[7:]
            if bid.startswith("enroll-")
            else None
        )

    def action_cancel(self):
        self.dismiss(None)

    def action_focus_prev(self):
        self.focus_previous()

    def action_focus_next(self):
        self.focus_next()


class BoardScreen(_CopyScreenMixin, Screen):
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
        self.stale: dict[str, proc_scan.Stale] = {}  # provider → processes that predate its last switch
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
        self.update_details()

    def copy_and_announce(self, text: str) -> None:
        if not text:
            return
        copy_text_everywhere(self, text)
        preview, meta = copy_preview_label(text)
        self.clear_notifications()
        self.notify(f"복사됨 · {preview} ({meta})", timeout=2.2, markup=False)
        self.status(f"복사됨 · {preview} ({meta})")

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
            messages = []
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
            self.pulse.insights.rhythm
            if self.pulse is not None and self.pulse.insights is not None
            else None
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
        states, history, ledger = self.states, self.monitor.history, self.monitor.ledger
        pool = self.policy.pool
        try:
            if self.pulse is None:  # first paint only: quota-based statistics are instant
                self.pulse = await asyncio.to_thread(
                    pulse_stats.compute, states, history, now, 7, None, self.monitor.prices, pool
                )
                if self.pulse_panel is not None:
                    self.pulse_panel.refresh()
                self.update_top()
            # Later refreshes keep showing the previous Pulse until the complete one is ready: swapping in an
            # interim quota-only version made the panel shrink for a frame on every refresh.
            self.pulse = await asyncio.to_thread(
                pulse_stats.compute, states, history, now, 7, ledger, self.monitor.prices, pool
            )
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
        self.update_details()  # Binding / Chain / my-rhythm lines come from the insights

    async def scan_processes(self, now):
        """Processes that predate each provider's last switch; shown in the details pane, never as a toast."""
        history = self.monitor.history
        providers = [s.provider for s in self.states]

        def _scan():
            switches = {p: history.last_switch(p) for p in providers}
            return switches, proc_scan.stale_all(switches)

        try:
            switches, stale = await asyncio.to_thread(_scan)
            self._last_switches.update(switches)
            self.stale = stale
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
        if self.pulse_view:
            chrome = 4 if height >= 10 else 2
            avail = max(3, height - chrome)
            return Plan(
                1,
                "compact",
                avail,
                0,
                (),
                (),
                max(20, width - 4),
                avail,
                max(20, width),
                0,
                chrome,
                True,
                True,
            )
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
            variants = [((width - (cols - 1)) // cols - sides, 0, 0)]
            surplus = width - cols * (PANEL_MAX + 1)
            if surplus >= PULSE_MIN:  # panels capped at PANEL_MAX, the rest becomes the Pulse column
                variants.append((PANEL_MAX - sides, surplus, PANEL_MAX))
            elif cols >= 2:
                for tight_cap in (60, 58):
                    surplus_tight = width - cols * (tight_cap + 1)
                    if surplus_tight >= PULSE_MIN:
                        variants.append((tight_cap - sides, surplus_tight, tight_cap))
                        break
            for inner, pulse_width, col_cap in variants:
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
                            col_cap,
                        )
                    )
                    if total <= avail:
                        break
        fitting = [c for c in candidates if c[0]]
        if any(c[2] != "micro" for c in fitting):
            fitting = [c for c in fitting if c[2] != "micro"]  # micro is the floor, never a tidier choice
        if fitting:
            # Avoid layouts that leave more than a quarter of the board empty when a tidier one exists,
            # then prefer full-bar cards with side-by-side Pulse on >=2 columns, then richest density.
            tidy = [c for c in fitting if c[1] <= (0.25 if c[7] and len(c[4]) >= 2 else 0.2)] or fitting
            chosen = min(
                tidy,
                key=lambda c: (
                    0 if c[2] in {"full", "roomy", "compact"} else DENSITIES.index(c[2]),
                    c[8],
                    -min(1, c[7]) if len(c[4]) >= 2 else 0,
                    DENSITIES.index(c[2]),
                    -min(1, c[7]),
                    -len(c[4]),
                    c[1],
                ),
            )
        else:  # nothing fits: the shortest board scrolls the least
            chosen = min(candidates, key=lambda c: (c[5], DENSITIES.index(c[2])))
        fits, _, density, heights, columns, total, inner, pulse_width, _wrapped, col_cap = chosen
        cols = len(columns)
        spare = avail - min(total, avail)
        windows = max((len(a.windows) for s in states for a in s.accounts), default=0)
        details = min(spare, 10 + max(1, windows)) if spare >= 5 else 0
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
            col_cap if pulse_width else 0,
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
            self.pulse_view,
            plan.columns,
            bool(plan.pulse),
            self.filter,
            tuple(d.account.key for cards in self.data.values() for d in cards),
        )
        if key == self.layout_key and (self.pulse_view or self.sync_cards()):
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
        fresh = {
            d.account.key: d
            for provider, cards in self.data.items()
            if self.filter in {"all", provider}
            for d in cards
        }
        if set(fresh) != set(self.cards):
            return False
        for key, card in self.cards.items():
            card.data = fresh[key]
            card.peers = self.data[card.data.account.provider]
            card._render_cache = None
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
                    peers = self.data[panel.provider_id]
                    cards = [AccountCard(d, peers) for d in peers]
                    for card in cards:
                        self.cards[card.data.account.key] = card
                    await panel.mount(*cards)
        self.apply_styles(plan, states)

    def _cached_last_switch(self, provider: str) -> float | None:
        if provider in self._last_switches:
            return self._last_switches[provider]
        val = self.monitor.history.last_switch(provider)
        self._last_switches[provider] = val
        return val

    def apply_styles(self, plan: Plan, states):
        width = self.size.width
        board = self.query_one("#board", Horizontal)
        board.styles.height = plan.board
        now = time.time()
        col_widgets = list(board.query(".column"))
        card_cols = col_widgets[:-1] if plan.pulse and col_widgets else col_widgets
        for col_w in card_cols:
            col_w.styles.width = plan.colw if plan.pulse else "1fr"
        if self.pulse_panel is not None:
            self.pulse_panel.styles.height = plan.board if self.pulse_view else plan.stack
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
                decision = decide(state, self.policy, now, self._cached_last_switch(pid))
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
        self.update_selection()
        details = self.query_one("#details", Static)
        details.display = plan.details > 0 and not self.pulse_view
        details.styles.height = plan.details
        for button in self.query("#toolbar Button"):
            if button.id == "all" or button.id.startswith("filter-"):
                button.set_class(
                    not self.pulse_view
                    and button.id == ("all" if self.filter == "all" else f"filter-{self.filter}"),
                    "-on",
                )
        narrow = width < 100
        self.query_one("#all", Button).label = "All"
        for provider in self.monitor.providers.values():
            short = {"claude": "Claude", "codex": "Codex", "agy": "AGY"}.get(provider.id, provider.title[:6])
            self.query_one(f"#filter-{provider.id}", Button).label = short if narrow else provider.title
        pulse_btn = self.query_one("#pulse", Button)
        pulse_btn.label = "Pulse"
        pulse_btn.set_class(bool(self.pulse_view or plan.pulse), "-on")
        auto = self.query_one("#auto", Button)
        auto.label = f"auto {'ON' if self.auto else 'OFF'}"
        auto.set_class(self.auto, "-live")
        pool_btn = self.query_one("#pool", Button)
        pool_btn.display = self.filter in {"all", "agy"}
        pool_btn.label = f"{'pool' if narrow else 'AGY pool'} {self.policy.pool.upper()}"
        self.update_top()
        self.update_details()
        self.update_status()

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
                alert = (" STOP? ", ALERT_BAD)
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
        elif (has_cost or has_alert_pill) and left.cell_len + subtitle.cell_len + short_right.cell_len + 2 <= width:
            left.append_text(subtitle)
            right = short_right
        elif compact_subtitle.cell_len and left.cell_len + compact_subtitle.cell_len + short_right.cell_len + 2 <= width:
            left.append_text(compact_subtitle)
            right = short_right
        elif left.cell_len + right.cell_len + 2 > width:
            right = short_right
        gap = max(1, width - left.cell_len - right.cell_len)
        self.query_one("#top", Static).update(fit(left + Text(" " * gap) + right, width))

    def update_status(self):
        width = self.size.width - 2
        msg_low = self.message.lower()
        copied = self.message.startswith("복사됨") or msg_low.startswith("copied")
        warn = not copied and any(
            word in msg_low
            for word in ("held", "hold", "failed", "timeout", "unverified", "not switch")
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
                right = Text(f"#{data.account.slot} {data.account.status} · i details · d remove", style=WARN)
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
        status_tag = f"{a.status} (stale)" if a.status == "ok" and not fresh else a.status
        age_tag = ago(now - a.observed_at) if a.observed_at else "never"
        plan_part = f" · {a.plan}" if a.plan else ""
        details.border_title = f" {a.provider.upper()} · #{a.slot} {a.label}{plan_part} · {status_tag} {age_tag} "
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
                        Text("5 hour: no active reset window reported (0% placeholder on Ultra)", style=MUTED),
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
                    line.append(f" ({sign} pt", style=WARN if gap > 10 else MUTED)
                    line.append(f" · rhythm {mine * 100:.0f}%", style=ACCENT)
                    line.append(")", style=WARN if gap > 10 else MUTED)
                else:
                    line.append(f" ({sign} pt)", style=WARN if gap > 10 else MUTED)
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
                note.append("  no 5-hour window reported · not capped on Ultra (weekly limits govern)", style=SOFT)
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
                    f" · one full 5h burst costs {b.weekly_per_burst:.0f} weekly pt"
                    f" · {b.bursts_left:.1f} full bursts left",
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
        self.update_details()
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
        self.update_details()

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
            self.push_screen(AccountInfoDialog(account, full_card, pulse=self.pulse))

    @work
    async def action_credit_cap(self, from_modal: bool = False):
        if isinstance(self.screen, ModalScreen) and not from_modal:
            return
        account = self.selected()
        if account is None:
            return
        account = next((a for s in self.states for a in s.accounts if a.key == account.key), account)
        if account.provider != "codex" or account.api_key:
            self.status("Monthly credit cap applies to Codex subscription / Edu accounts · select a Codex slot")
            return
        is_pro = codex_plans.is_pro_plan_label(account.plan)
        current_pro_tier = _saved_pro_tier(account)
        base_pro_plan: str | None = None
        codex_prov = self.monitor.providers.get("codex")
        if is_pro and not self.demo and codex_prov is not None and hasattr(codex_prov, "backend"):
            try:
                from .providers import codex_plan

                backend = codex_prov.backend
                seq_row = (await asyncio.to_thread(backend._read_sequence)).get("accounts", {}).get(account.slot, {})
                row_ident = f"{seq_row.get('email', '')}|{seq_row.get('accountId', '')}|False"
                if row_ident == account.identity:
                    if current_pro_tier is None:
                        saved_usd = seq_row.get("rotaProTierUsd")
                        if type(saved_usd) is int and saved_usd in codex_plans.PRO_TIERS:
                            current_pro_tier = saved_usd
                    if hasattr(backend, "_account_plan") and hasattr(backend, "current_account_number"):
                        active_num = await asyncio.to_thread(backend.current_account_number)
                        bp = await asyncio.to_thread(
                            backend._account_plan, account.slot, seq_row, str(active_num) if active_num else None
                        )
                        base_pro_plan = codex_plan(bp)
            except Exception:
                pass
        now = time.time()
        caps, observed = await asyncio.to_thread(
            codex_credits.load_codex_credit_prefs, self.monitor.history
        )
        digest = codex_credits.identity_digest(account.identity)
        current = caps.get(digest)
        obs_day = observed.get(digest)
        auto_cycle = codex_credits.infer_credit_cycle(
            account, now, cap=None, observed_day=obs_day
        )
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
                await asyncio.to_thread(codex_plans.set_pro_tier, codex_prov.backend, account.slot, target_tier)
            except Exception as exc:
                self.status(f"Pro tier update held · {explain(exc)}")
                return
        await asyncio.to_thread(
            codex_credits.save_cap, self.monitor.history, account, target_cap
        )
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


# ── one-shot rendering for `rota list` ────────────────────────────────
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
        color = provider_color(state.provider)
        if state.error:
            body = Text(state.error, style=WARN)
        elif not state.accounts:
            body = Text("No accounts registered", style=MUTED)
        else:
            lines = []
            peers = [build_card(shown(a, pool), history, now, preloaded=preloaded) for a in state.accounts]
            for i, data in enumerate(peers):
                if i and density == "full":
                    lines.append(Text(""))
                lines.extend(card_lines(data, inner, density, now, peers))
            body = join_lines(lines)
        decision = decide(state, Policy(pool=pool), now, history.last_switch(state.provider))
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
            "@ reset · ~ rough time to 100% · > @ safe past reset · ▸/▸▸/▸▸▸ activity · ! >=95% · x 100%",
            style=MUTED,
        )
    )
    return Group(*parts)
