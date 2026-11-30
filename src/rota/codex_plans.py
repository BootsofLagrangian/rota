"""Codex Pro tier labels from explicit per-account user settings (`rotaProTierUsd`)."""

from dataclasses import replace

from .cc.exceptions import ValidationError
from .cc.locking import FileLock
from .models import Account, Benefit

PRO_TIERS = (100, 200, 500)


def is_pro_plan_label(plan: str | None) -> bool:
    label = (plan or "").strip()
    return label in {"Pro", "Pro+", "Pro-"} or label.startswith("Pro $")


def apply_pro_tier_to_account(
    account: Account, tier: int | None, default_plan: str | None = None
) -> Account:
    """Update an in-memory/cached Codex Pro `Account` with `Pro $N` or revert to `default_plan`."""
    had_plan_source = any(b.source == "meta" and b.label == "Plan source" for b in account.benefits)
    cleaned = tuple(
        b
        for b in account.benefits
        if not (b.source == "meta" and b.label in {"Plan source", "Speed"})
    )
    if type(tier) is int and tier in PRO_TIERS:
        return replace(
            account,
            plan=f"Pro ${tier}",
            benefits=cleaned + (Benefit("Plan source", f"${tier}/month · saved by you", "meta"),),
        )
    if default_plan and is_pro_plan_label(default_plan):
        new_plan = default_plan
    else:
        new_plan = "Pro" if (account.plan == "Pro" or had_plan_source) else account.plan
    return replace(account, plan=new_plan, benefits=cleaned)


class PlanLabels:
    """Apply saved per-account Codex Pro price tiers (`100` / `200` / `500` USD/month).

    OpenAI does not expose individual Pro billing tiers in JWT claims or `/wham/usage`, and speed-tier
    flags (`ultrafast`) rolled out to `sol` models on standard Pro plans; tier overrides are explicit.
    """

    def label(self, backend, number, row, base_label, *, now=None):
        if not is_pro_plan_label(base_label) or row.get("authMode") == "api_key":
            return base_label, ()
        tier = row.get("rotaProTierUsd")
        if type(tier) is int and tier in PRO_TIERS:
            return f"Pro ${tier}", (Benefit("Plan source", f"${tier}/month · saved by you", "meta"),)
        return base_label, ()


def set_pro_tier(backend, identifier: str, tier: int | None):
    if tier is not None and (type(tier) is not int or tier not in PRO_TIERS):
        raise ValidationError("Pro tier must be 100, 200 or 500 USD/month")
    with FileLock(backend.lock_file):
        data = backend._read_sequence()
        number = backend._resolve(identifier, data)
        row = data["accounts"][number]
        plan = backend._account_plan(number, row, backend.current_account_number())
        if not plan.lower().startswith("pro") or row.get("authMode") == "api_key":
            raise ValidationError("A Pro price tier can only be assigned to a ChatGPT Pro account")
        if tier is None:
            row.pop("rotaProTierUsd", None)
        else:
            row["rotaProTierUsd"] = tier
        backend._write_sequence(data)
    return number
