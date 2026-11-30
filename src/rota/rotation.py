from dataclasses import dataclass

from .models import Account, ProviderState, Window, empty_ultra_window, is_short_key

BUILTIN_BASELINE = {"claude": {"sevenDay"}, "codex": {"weekly"}}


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
    return [
        w
        for w in account.windows
        if not empty_ultra_window(account, w)
        and (account.provider != "agy" or pool == "all" or w.pool == pool)
    ]


def _dormant_short(window: Window) -> bool:
    return (
        window.used is not None
        and window.used <= 0
        and window.resets_at is None
        and is_short_key(window.key)
    )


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
    if account.provider == "agy":
        needed_pool = "3p" if policy.pool == "3p" else "gemini"
        if not any(w.pool == needed_pool for w in windows):
            return None
    active_windows = [w for w in windows if not _dormant_short(w)]
    if not active_windows or any(w.used is None for w in windows):
        return None
    if any(w.resets_at is None or w.resets_at <= now for w in active_windows):
        return None
    return max(w.used for w in windows)


def _unscored_reason(account: Account, now: float) -> str:
    if account.api_key:
        return "Active account uses an API key · excluded from rotation"
    if account.disabled or not account.switchable:
        return "Active account is excluded from rotation"
    if account.limited_until is not None and account.limited_until > now:
        return "Active account is temporarily rate-limited"
    if not account.fresh(now):
        return "Active account needs a fresh quota reading"
    return "Active account has incomplete or expired quota windows"


def decide(state: ProviderState, policy: Policy, now: float, last_switch: float = 0) -> Decision:
    if state.error:
        return Decision(None, "Lookup failed · rotation on hold")
    active = [a for a in state.accounts if a.active]
    if len(active) != 1:
        return Decision(None, "Active account is ambiguous")
    current = active[0]
    if state.provider in BUILTIN_BASELINE:
        required = set(BUILTIN_BASELINE[state.provider])
    elif state.provider == "agy":
        required = set()
    else:
        required = {w.key for w in relevant(current, policy.pool)}
    if state.provider == "agy":
        # Gemini is the primary AGY pool; 3p is secondary unless explicitly selected via pool == "3p".
        needed = {"3p"} if policy.pool == "3p" else {"gemini"}
        if not all(any(w.pool == pool for w in current.windows) for pool in needed):
            return Decision(None, "Active account has no quota reading for the selected AGY pool")
    used = score(current, policy, now, required)
    if used is None:
        return Decision(None, _unscored_reason(current, now))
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
