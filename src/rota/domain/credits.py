"""Universal Codex monthly credit cap and reset-cycle rules (pure; the prefs-table I/O is in rota.records.credits)."""

from __future__ import annotations

import calendar
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone

from .models import Account, Benefit, number, timestamp

CODEX_CREDITS_PER_USD = 25.0  # OpenAI Rate Card: 1,000 credits = $40 API list ($0.04/cr)
CAP_PREF_PREFIX = "codex_cap:"
RESET_OBS_PREFIX = "codex_reset_obs:"
LIMIT_STATE_PREFIX = "codex_limit_state:"
POOLED_PLANS = frozenset({"education", "edu", "team", "business", "enterprise"})


def identity_digest(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def cap_pref_key(identity: str) -> str:
    return f"{CAP_PREF_PREFIX}{identity_digest(identity)}"


def reset_obs_key(identity: str) -> str:
    return f"{RESET_OBS_PREFIX}{identity_digest(identity)}"


def limit_state_key(identity: str) -> str:
    return f"{LIMIT_STATE_PREFIX}{identity_digest(identity)}"


@dataclass(frozen=True)
class CreditCapConfig:
    limit: float
    reset_day: int | None = None  # None = auto-infer, or 1..31 UTC day of month
    offset: float = 0.0  # manual cycle adjustment (+N cr spent on web/other machines)
    offset_cycle: int | None = None  # epoch seconds of cycle_start when `offset` was recorded

    def to_json(self) -> str:
        payload: dict[str, float | int | None] = {
            "limit": float(self.limit),
            "reset_day": self.reset_day,
        }
        if self.offset:
            payload["offset"] = float(self.offset)
            payload["offset_cycle"] = self.offset_cycle
        return json.dumps(payload, separators=(",", ":"))

    @staticmethod
    def from_json(raw: str | None) -> CreditCapConfig | None:
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        limit = number(data.get("limit"))
        if limit is None or limit <= 0:
            return None
        rday_raw = data.get("reset_day")
        reset_day: int | None = None
        if isinstance(rday_raw, int) and not isinstance(rday_raw, bool) and 1 <= rday_raw <= 31:
            reset_day = rday_raw
        offset = number(data.get("offset")) or 0.0
        oc_raw = data.get("offset_cycle")
        offset_cycle = (
            int(oc_raw) if isinstance(oc_raw, (int, float)) and not isinstance(oc_raw, bool) else None
        )
        return CreditCapConfig(limit=limit, reset_day=reset_day, offset=offset, offset_cycle=offset_cycle)


@dataclass(frozen=True)
class CreditCycle:
    cycle_start: float
    resets_at: float
    reset_day: int
    source: str
    billing_day: int | None = None


def _utc_month_anchor(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    last_day = calendar.monthrange(year, month)[1]
    return datetime(year, month, min(max(1, day), last_day), hour, minute, tzinfo=timezone.utc)


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = (year * 12 + (month - 1)) + delta
    return total // 12, (total % 12) + 1


def cycle_for_utc_day(now: float, reset_day: int) -> tuple[float, float]:
    """Return `(cycle_start_ts, next_reset_ts)` for a monthly `00:00 UTC` anchor on `reset_day` (1..31)."""
    cur = datetime.fromtimestamp(now, tz=timezone.utc)
    this_anchor = _utc_month_anchor(cur.year, cur.month, reset_day)
    if now >= this_anchor.timestamp():
        ny, nm = _shift_month(cur.year, cur.month, 1)
        next_anchor = _utc_month_anchor(ny, nm, reset_day)
        return this_anchor.timestamp(), next_anchor.timestamp()
    py, pm = _shift_month(cur.year, cur.month, -1)
    prev_anchor = _utc_month_anchor(py, pm, reset_day)
    return prev_anchor.timestamp(), this_anchor.timestamp()


def extract_billing_day(account: Account) -> int | None:
    """UTC day-of-month from JWT `chatgpt_subscription_active_start` (`Benefit('Subscription start', ..., 'meta')`)."""
    for b in account.benefits:
        if b.source == "meta" and b.label == "Subscription start":
            ts = timestamp(b.value)
            if ts is not None:
                return datetime.fromtimestamp(ts, tz=timezone.utc).day
    return None


def extract_provider_allowance_reset(account: Account) -> float | None:
    for b in account.benefits:
        if b.source == "meta" and b.label == "Allow reset":
            ts = timestamp(b.value)
            if ts is not None:
                return ts
    return None


def infer_credit_cycle(
    account: Account,
    now: float,
    cap: CreditCapConfig | None = None,
    observed_day: int | None = None,
) -> CreditCycle:
    """Determine `(cycle_start, resets_at, reset_day, source, billing_day)` universally for any Codex account.

    Priority:
    1. Upstream `spend_control.individual_limit.reset_at` when OpenAI discloses it.
    2. Explicit user-saved `reset_day` (`1..31` at `00:00 UTC`).
    3. Observed `limit_reached -> False` transition day recorded by `History`.
    4. OpenAI Enterprise/Edu default (`1st of month 00:00 UTC`), cross-checked against the
       JWT `chatgpt_subscription_active_start` billing-cycle anchor day.
    """
    billing_day = extract_billing_day(account)
    provider_reset = extract_provider_allowance_reset(account)
    if provider_reset is not None and provider_reset > 0:
        dt = datetime.fromtimestamp(provider_reset, tz=timezone.utc)
        if provider_reset > now:
            py, pm = _shift_month(dt.year, dt.month, -1)
            prev_dt = _utc_month_anchor(py, pm, dt.day, dt.hour, dt.minute)
            return CreditCycle(
                cycle_start=prev_dt.timestamp(),
                resets_at=provider_reset,
                reset_day=dt.day,
                source="provider",
                billing_day=billing_day,
            )
        ry, rm = dt.year, dt.month
        reset_dt = _utc_month_anchor(ry, rm, dt.day, dt.hour, dt.minute)
        while reset_dt.timestamp() <= now:
            ry, rm = _shift_month(ry, rm, 1)
            reset_dt = _utc_month_anchor(ry, rm, dt.day, dt.hour, dt.minute)
        py, pm = _shift_month(ry, rm, -1)
        prev_dt = _utc_month_anchor(py, pm, dt.day, dt.hour, dt.minute)
        return CreditCycle(
            cycle_start=prev_dt.timestamp(),
            resets_at=reset_dt.timestamp(),
            reset_day=dt.day,
            source="provider",
            billing_day=billing_day,
        )
    if cap is not None and cap.reset_day is not None:
        start, reset = cycle_for_utc_day(now, cap.reset_day)
        return CreditCycle(
            cycle_start=start,
            resets_at=reset,
            reset_day=cap.reset_day,
            source=f"saved · day {cap.reset_day} UTC",
            billing_day=billing_day,
        )
    if observed_day is not None and 1 <= observed_day <= 31:
        start, reset = cycle_for_utc_day(now, observed_day)
        return CreditCycle(
            cycle_start=start,
            resets_at=reset,
            reset_day=observed_day,
            source=f"observed · day {observed_day} UTC",
            billing_day=billing_day,
        )
    start, reset = cycle_for_utc_day(now, 1)
    if billing_day == 1:
        source = "auto · day 1 UTC (matches contract)"
    elif billing_day is not None:
        source = f"auto · day 1 UTC default (contract day {billing_day})"
    else:
        source = "auto · day 1 UTC"
    return CreditCycle(
        cycle_start=start,
        resets_at=reset,
        reset_day=1,
        source=source,
        billing_day=billing_day,
    )


def _fmt_num(val: float) -> str:
    if abs(val - round(val)) < 0.05:
        return f"{int(round(val))}"
    return f"{val:.1f}".rstrip("0").rstrip(".")


def format_local_cap_benefit(
    used: float,
    limit: float,
    resets_at: float,
    *,
    limit_reached: bool = False,
) -> str:
    """Format `Included credits` concisely (`<= 22 chars`) so 68-col cards show `used / limit · @ MM/DD` untruncated."""
    eff_used = max(used, limit) if limit_reached else max(0.0, used)
    reset_str = f"{datetime.fromtimestamp(resets_at):%m/%d}"
    return f"{_fmt_num(eff_used)} / {_fmt_num(limit)} · @ {reset_str}"


def _strip_synthesized(benefits: tuple[Benefit, ...]) -> tuple[Benefit, ...]:
    return tuple(
        b
        for b in benefits
        if not (b.source == "saved" and b.label == "Included credits")
        and not (b.source == "meta" and b.label in {"Cap reset", "Cap offset"})
        and not (b.source == "meta" and b.label == "Speed" and b.value == "Ultrafast available")
        and not (
            b.source == "meta"
            and b.label == "Plan source"
            and "inferred from advertised Ultrafast" in b.value
        )
    )
