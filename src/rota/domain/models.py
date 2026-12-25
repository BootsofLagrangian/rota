from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import datetime


def number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def timestamp(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return number(value)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.timestamp() if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class Window:
    key: str
    label: str
    used: float | None
    resets_at: float | None
    pool: str = "all"


@dataclass(frozen=True)
class Benefit:
    label: str
    value: str
    source: str = "provider"
    expires_at: float | None = None  # when (the first of) it is lost, for facts that expire


@dataclass(frozen=True)
class Account:
    provider: str
    slot: str
    label: str
    identity: str
    active: bool = False
    status: str = "unavailable"
    observed_at: float | None = None
    windows: tuple[Window, ...] = ()
    benefits: tuple[Benefit, ...] = ()
    disabled: bool = False
    switchable: bool = True
    limited_until: float | None = None
    api_key: bool = False
    plan: str = ""  # subscription tier for the header badge: "Ultra", "Max", "Pro", …
    account_id: str = ""  # the login's id as transcripts record it (Codex: chatgpt account id); "" if unknown

    diagnostic: str = ""
    error: str = ""  # last usage-fetch failure kind ("http-429", "http-401", ...), "" when none
    access_expires_at: float | None = None
    login_expires_at: float | None = None
    retry_at: float | None = None
    fresh_until: float | None = None

    @property
    def key(self) -> str:
        digest = hashlib.sha256(self.identity.encode()).hexdigest()[:24]
        return f"{self.provider}:{self.slot}:{digest}"

    def fresh(self, now: float, max_age: float = 300) -> bool:
        if self.status != "ok" or self.observed_at is None or now - self.observed_at < -5:
            return False
        if now - self.observed_at <= max_age:
            return True
        return self.fresh_until is not None and now <= min(self.fresh_until, self.observed_at + 3600)


SHORT_WINDOW_KEYS = {"fiveHour", "gemini-5h", "3p-5h", "gemini-models"}
WEEKLY_WINDOW_KEYS = {"sevenDay", "weekly", "gemini-weekly", "3p-weekly"}


def is_short_key(key: str) -> bool:
    if key.startswith("scoped:"):
        return False
    return key in SHORT_WINDOW_KEYS or key.endswith("5h") or key.startswith("gemini-models:")


def is_weekly_key(key: str) -> bool:
    if key.startswith("scoped:"):
        return False
    return key in WEEKLY_WINDOW_KEYS or key.endswith("weekly")


def empty_ultra_window(account: Account, window: Window) -> bool:
    """A returned zero-usage session placeholder on Claude Ultra is not an active reset window."""
    return (
        account.provider == "claude"
        and account.plan == "Ultra"
        and window.key == "fiveHour"
        and window.used is not None
        and window.used <= 0
        and any(w.key != "fiveHour" for w in account.windows)
    )


@dataclass
class ProviderState:
    provider: str
    title: str
    accounts: list[Account] = field(default_factory=list)
    error: str | None = None
    notice: str | None = None  # one status-line note from this lookup (e.g. a login changed outside rota)
    switched_at: float | None = None  # the active login changed outside rota at this time


def state_from_dict(data: dict) -> ProviderState:
    """Inverse of dataclasses.asdict for a ProviderState (used by the start-up snapshot cache)."""
    known = set(Account.__dataclass_fields__) - {"windows", "benefits"}
    window_keys = set(Window.__dataclass_fields__)
    benefit_keys = set(Benefit.__dataclass_fields__)
    accounts = []
    for a in data.get("accounts") or []:
        windows = tuple(
            Window(**{k: v for k, v in w.items() if k in window_keys}) for w in a.get("windows") or ()
        )
        benefits = tuple(
            Benefit(**{k: v for k, v in b.items() if k in benefit_keys}) for b in a.get("benefits") or ()
        )
        fields = {k: v for k, v in a.items() if k in known}
        accounts.append(Account(**fields, windows=windows, benefits=benefits))
    return ProviderState(data["provider"], data["title"], accounts, data.get("error"))


@dataclass(frozen=True)
class SwitchResult:
    switched: bool
    message: str


def model_provider(model: str) -> str:
    """The provider whose family a model belongs to, "" when the name does not say."""
    low = (model or "").lower()
    if low.startswith("claude"):
        return "claude"
    if low.startswith(("gpt", "codex", "o1", "o3", "o4")):
        return "codex"
    if low.startswith(("gemini", "codeium")):
        return "agy"
    return ""
