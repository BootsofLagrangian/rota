"""Modal dialogs: switch, remove, account details, Codex credit cap and enrollment."""

from __future__ import annotations

import math
import re
import time
from datetime import datetime

from rich.text import Text
from textual.app import SkipAction
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static

from ..domain import credits as codex_credits
from ..domain import plans as codex_plans
from ..domain.models import Account, is_short_key, is_weekly_key
from .benefits import INTERNAL_META_LABELS, append_codex_credit_guide
from .cards import _inactive_ultra_five_hour, current_forecast, early_mark, idle_window_clock, reset_clock
from .clipboard import clean_selected_text
from .text import (
    countdown,
    forecast_text,
    pace,
    provider_color,
    rhythm_mark,
    sparkline,
    status_label,
    trend_text,
    window_trend_text,
)
from .theme import (
    ACCENT,
    BENEFIT_LABEL,
    BG,
    COLORS,
    FG,
    LINE,
    MUTED,
    OK,
    PANEL,
    RAISED,
    SOFT,
    WARN,
    plan_badge,
)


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

    def __init__(self, account, data=None, pulse=None, notes=()):
        super().__init__()
        self.account = account
        self.data = data
        self._pulse = pulse
        self.notes = list(notes)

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
        status_text = "ok" if fresh and a.status == "ok" else status_label(a, time.time())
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
                body.append(
                    "5 hour: no active reset window reported (0% placeholder on Ultra).\n", style=MUTED
                )
                continue
            used = f"{window.used:g}% used" if window.used is not None else "unknown"
            reset = f" · resets {reset_clock(window.resets_at)}" if window.resets_at else ""
            idle_note = " (idle · starts on use)" if idle_window_clock(a, window, now) else ""
            if window.resets_at and window.resets_at <= now:
                idle_note = " (passed)"
            body.append(f"{window.label}: {used}{reset}{idle_note}\n", style=SOFT)
            frac = pace(a, window, now)
            if frac is not None and window.used is not None:
                gap = window.used - frac * 100
                body.append(
                    f"  pace {frac * 100:.0f}% ({round(gap) or 0:+d} points",
                    style=WARN if gap > 10 else MUTED,
                )
                mine = rhythm_mark(a, window, now, self.data.rhythm) if self.data is not None else None
                if mine is not None and abs(mine - frac) >= 0.03:
                    body.append(f" · your rhythm {mine * 100:.0f}%", style=MUTED)
                body.append(")\n", style=WARN if gap > 10 else MUTED)
            if self.data is not None:
                result = current_forecast(self.data, index, now)
                body.append("  ")
                body.append_text(forecast_text(result, used=window.used))
                body.append(f"  {result.reason}", style=MUTED)
                if result.intervals:
                    body.append(f" · {result.intervals} intervals", style=MUTED)
                body.append("\n")
                if len(self.data.samples[index]) >= 2:
                    body.append("  ")
                    body.append_text(sparkline([used for _, used in self.data.samples[index]], width=24))
                    body.append("  usage in the samples kept\n", style=MUTED)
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
        weekly_only = any(is_weekly_key(w.key) for w in a.windows) and not any(
            is_short_key(w.key) for w in a.windows
        )
        if weekly_only and a.plan == "Ultra":
            body.append(
                "5 hour: no 5-hour window reported · not capped on Ultra (weekly limits govern)\n",
                style=MUTED,
            )
        elif weekly_only:
            body.append("5 hour: no 5-hour window reported · weekly limits shown", style=MUTED)
            if a.provider == "claude" and not a.plan:
                body.append(" · Ultra verification is not established by this response", style=MUTED)
            body.append("\n")
        if a.provider == "agy" and pulse is not None and any(w.pool == "gemini" for w in a.windows):
            recent = sorted(
                ((m, c) for m, c in pulse.by_model.items() if m.startswith("gemini")), key=lambda kv: -kv[1]
            )
            body.append("Gemini: one pool shared across Google models · ", style=MUTED)
            names = ", ".join(m for m, _ in recent)
            body.append(f"recent: {names}\n" if names else "no local usage recorded yet\n", style=SOFT)
        if self.notes:
            body.append("\nLogin and rotation\n", style="bold")
            for note in self.notes:
                body.append_text(note)
                body.append("\n")

        ins = getattr(pulse, "insights", None)
        b_ins = ins.bindings.get(a.key) if ins is not None else None
        bo_ins = ins.blackouts.get(a.provider) if ins is not None else None
        if b_ins is not None or bo_ins is not None:
            body.append("\nOperational insights\n", style="bold")
            if b_ins is not None:
                body.append("Binding: ", style=MUTED)
                body.append(
                    f"{b_ins.binding} window · one full 5h window uses {b_ins.weekly_per_burst:.0f}% of the weekly window"
                    f" · {b_ins.bursts_left:.1f} full 5h windows left",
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
                    step = trend_text(bo_ins.rate, width=None, idle=True, short=True).plain
                    if step:
                        body.append(f" ({step})", style=SOFT)
                    if bo_ins.uncapped:
                        slots = ", ".join(f"#{s}" for s in bo_ins.uncapped)
                        body.append(f" · no blackout ({slots} uncapped)", style=OK)
                    elif bo_ins.first_reset_s is not None:
                        body.append(f" · first 5h reset in {countdown(bo_ins.first_reset_s)}", style=MUTED)
                        body.append(
                            f" · blackout {countdown(bo_ins.gap_s)}"
                            if bo_ins.gap_s > 0
                            else " · no blackout",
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
        if (
            self.account.provider == "codex"
            and not self.account.api_key
            and hasattr(self.app, "action_credit_cap")
        ):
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
            box.border_title = (
                " Codex Pro tier & credit cap " if self.is_pro else " Codex monthly credit cap "
            )
            yield Static(intro)
            if self.is_pro:
                cur_tier = (
                    str(self.current_pro_tier) if self.current_pro_tier in codex_plans.PRO_TIERS else "auto"
                )
                yield Static(
                    "Pro tier override ($/mo: auto, or 100 [Pro-] / 200 [Pro] / 500 [Pro+])",
                    classes="cap-label",
                )
                yield Input(
                    value=cur_tier,
                    placeholder="auto, 100 (Pro-), 200 (Pro), or 500 (Pro+)",
                    id="cap-pro-tier",
                )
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
