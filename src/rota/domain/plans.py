"""Codex Pro tier labels from explicit per-account user settings (`rotaProTierUsd`)."""

from dataclasses import replace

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


def codex_plan(plan_type: str) -> str:
    known = {
        "pro": "Pro",
        "prolite": "Pro $100",
        "pro_lite": "Pro $100",
        "pro_100": "Pro $100",
        "pro100": "Pro $100",
        "pro_200": "Pro $200",
        "pro200": "Pro $200",
        "promax": "Pro $500",
        "pro_max": "Pro $500",
        "pro_500": "Pro $500",
        "pro500": "Pro $500",
        "plus": "Plus",
        "team": "Team",
        "business": "Business",
        "enterprise": "Enterprise",
        "edu": "Edu",
        "education": "Edu",
    }
    return known.get((plan_type or "").lower(), (plan_type or "").replace("_", " ").title())
