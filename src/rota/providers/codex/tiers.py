"""Codex Pro price tiers saved per account in the Codex store (`rotaProTierUsd`)."""

from ...domain.models import Benefit
from ...domain.plans import PRO_TIERS, is_pro_plan_label
from ..errors import ValidationError
from ..locks import FileLock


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
