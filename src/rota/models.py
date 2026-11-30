"""Public plugin surface: the normalised models (documented in docs/providers.md). Lives in rota.domain.models."""

from rota.domain.models import (
    SHORT_WINDOW_KEYS,
    WEEKLY_WINDOW_KEYS,
    Account,
    Benefit,
    ProviderState,
    SwitchResult,
    Window,
    empty_ultra_window,
    is_short_key,
    is_weekly_key,
    number,
    state_from_dict,
    timestamp,
)

__all__ = [
    "Account",
    "Benefit",
    "ProviderState",
    "SHORT_WINDOW_KEYS",
    "SwitchResult",
    "WEEKLY_WINDOW_KEYS",
    "Window",
    "empty_ultra_window",
    "is_short_key",
    "is_weekly_key",
    "number",
    "state_from_dict",
    "timestamp",
]
