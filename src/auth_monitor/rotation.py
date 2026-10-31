from dataclasses import dataclass

from .models import Account, ProviderState


@dataclass(frozen=True)
class Policy:
    threshold: float = 90
    margin: float = 10
    cooldown: float = 300
    pool: str = "all"

    def __post_init__(self):
        if not (
            1 <= self.threshold <= 100
            and 0 <= self.margin < self.threshold
            and self.cooldown >= 60
            and self.pool in {"all", "gemini", "3p"}
        ):
            raise ValueError("Invalid rotation policy")


@dataclass(frozen=True)
class Decision:
    target: str | None
    reason: str
    identity: str | None = None


def relevant(account: Account, pool: str):
    return [w for w in account.windows if account.provider != "agy" or pool == "all" or w.pool == pool]


def score(account: Account, policy: Policy, now: float, required: set[str]) -> float | None:
    if (
        not account.fresh(now)
        or account.disabled
        or not account.switchable
        or account.api_key
        or (account.limited_until is not None and account.limited_until > now)
    ):
        return None
    windows = relevant(account, policy.pool)
    if not windows or not required.issubset({w.key for w in windows}):
        return None
    if any(w.used is None or w.resets_at is None or w.resets_at <= now for w in windows):
        return None
    return max(w.used for w in windows)


def decide(state: ProviderState, policy: Policy, now: float, last_switch: float = 0) -> Decision:
    if state.error:
        return Decision(None, "Lookup failed · rotation on hold")
    active = [a for a in state.accounts if a.active]
    if len(active) != 1:
        return Decision(None, "Active account is ambiguous")
    current = active[0]
    required = {w.key for w in relevant(current, policy.pool)}
    baseline = {"claude": {"fiveHour", "sevenDay"}, "codex": {"weekly"}}
    required |= baseline.get(state.provider, set())
    if state.provider == "agy":
        # Antigravity exposes different quota pools per account (the quota summary lists Claude/GPT buckets,
        # the model list carries the Gemini pool), so require a reading for every pool the policy covers
        # rather than fixed bucket ids.
        needed = {"gemini", "3p"} if policy.pool == "all" else {policy.pool}
        if not all(any(w.pool == pool for w in current.windows) for pool in needed):
            return Decision(None, "Active account has no quota reading for the selected AGY pool")
    used = score(current, policy, now, required)
    if used is None:
        return Decision(None, "Active account needs a fresh quota reading · API/paid accounts excluded")
    if now - last_switch < policy.cooldown:
        return Decision(None, "Rotation cooldown")
    if used < policy.threshold:
        return Decision(None, f"Usage {used:.0f}% · below the {policy.threshold:g}% threshold")
    candidates = []
    for account in state.accounts:
        if account.active:
            continue
        value = score(account, policy, now, required)
        if value is not None and value <= policy.threshold - policy.margin and value < used:
            candidates.append((value, account.slot, account.key))
    if not candidates:
        return Decision(None, "No account is safe to switch to")
    value, slot, identity = min(candidates)
    return Decision(slot, f"{used:.0f}% → {value:.0f}% · most headroom", identity)
