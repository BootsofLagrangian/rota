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

    @property
    def key(self) -> str:
        digest = hashlib.sha256(self.identity.encode()).hexdigest()[:24]
        return f"{self.provider}:{self.slot}:{digest}"

    def fresh(self, now: float, max_age: float = 300) -> bool:
        return (
            self.status == "ok" and self.observed_at is not None and -5 <= now - self.observed_at <= max_age
        )


@dataclass
class ProviderState:
    provider: str
    title: str
    accounts: list[Account] = field(default_factory=list)
    error: str | None = None


def state_from_dict(data: dict) -> ProviderState:
    """Inverse of dataclasses.asdict for a ProviderState (used by the start-up snapshot cache)."""
    accounts = []
    for a in data.get("accounts") or []:
        windows = tuple(Window(**w) for w in a.get("windows") or ())
        benefits = tuple(Benefit(**b) for b in a.get("benefits") or ())
        fields = {k: v for k, v in a.items() if k not in {"windows", "benefits"}}
        accounts.append(Account(**fields, windows=windows, benefits=benefits))
    return ProviderState(data["provider"], data["title"], accounts, data.get("error"))


@dataclass(frozen=True)
class SwitchResult:
    switched: bool
    message: str
