"""Coupon, credit and plan facts on cards: Codex credit pools, benefit rows and header briefs."""

from __future__ import annotations

import re

from rich.text import Text

from ..domain import credits as codex_credits
from ..domain.models import Account, Benefit
from .text import fit, money
from .theme import ACCENT, FG, GLYPH, MUTED, OK, RATIO, SOFT, WARN

POOLED_CODEX_PLANS = frozenset({"education", "edu", "team", "business", "enterprise"})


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
        row1.append(
            f"monthly credit cap reached{cap_note} · included 5h/Weekly windows only until reset", style=WARN
        )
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
            is_saved_cap = any(
                b.label == "Included credits" and b.source == "saved" for b in account.benefits
            )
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
        sess_cnt, mtd_usd = (
            stats.account_mtd.get(account.account_id, (0, 0.0)) if account.account_id else (0, 0.0)
        )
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
        body.append(
            "Monthly credit cap is currently reached; usage relies on 5h/Weekly windows.\n", style=WARN
        )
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
    sess_cnt, mtd_usd = (
        stats.account_mtd.get(account.account_id, (0, 0.0)) if account.account_id else (0, 0.0)
    )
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
                cap_part = (
                    f"{rem_allow:,.0f} cr left ≈ {s_rem} sessions · 1,000 cr ≈ {int(1000 // med_cr)} sessions"
                )
            else:
                cap_part = (
                    f"500 cr ≈ {int(500 // med_cr)} sessions · 1,000 cr ≈ {int(1000 // med_cr)} sessions"
                )
            body.append(
                f"  • {model} (n={count}): ~{_credit_amount(med_cr)} / session ({money(med_usd)}) → {cap_part}\n",
                style=SOFT,
            )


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
