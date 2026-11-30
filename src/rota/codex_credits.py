"""Universal Codex monthly credit cap, reset-cycle inference, and local overage reconciliation."""

from __future__ import annotations

import calendar
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from .models import Account, Benefit, ProviderState, number, timestamp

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
        offset_cycle = int(oc_raw) if isinstance(oc_raw, (int, float)) and not isinstance(oc_raw, bool) else None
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


def load_codex_credit_prefs(history) -> tuple[dict[str, CreditCapConfig], dict[str, int]]:
    """Batch-load `(caps_by_digest, observed_reset_day_by_digest)` in a single SQLite query."""
    caps: dict[str, CreditCapConfig] = {}
    observed: dict[str, int] = {}
    if history is None:
        return caps, observed
    with history.connect() as db:
        rows = db.execute(
            "SELECT key, value FROM prefs WHERE key LIKE 'codex_cap:%' OR key LIKE 'codex_reset_obs:%'"
        ).fetchall()
    for key, val in rows:
        if key.startswith(CAP_PREF_PREFIX):
            cfg = CreditCapConfig.from_json(val)
            if cfg is not None:
                caps[key[len(CAP_PREF_PREFIX) :]] = cfg
        elif key.startswith(RESET_OBS_PREFIX):
            try:
                data = json.loads(val)
                day = data.get("day") if isinstance(data, dict) else None
                if isinstance(day, int) and not isinstance(day, bool) and 1 <= day <= 31:
                    observed[key[len(RESET_OBS_PREFIX) :]] = day
            except (TypeError, ValueError):
                pass
    return caps, observed


def load_cap(history, account: Account) -> CreditCapConfig | None:
    if history is None:
        return None
    return CreditCapConfig.from_json(history.get_pref(cap_pref_key(account.identity)))


def save_cap(history, account: Account, config: CreditCapConfig | None) -> None:
    key = cap_pref_key(account.identity)
    with history.connect() as db:
        if config is None:
            db.execute("DELETE FROM prefs WHERE key=?", (key,))
        else:
            db.execute("INSERT OR REPLACE INTO prefs VALUES (?, ?)", (key, config.to_json()))


def observe_codex_reset_state(history, accounts: list[Account] | tuple[Account, ...], now: float) -> None:
    """Detect `limit reached -> clear` transitions across polls to learn an organization's monthly reset day."""
    if history is None or not accounts:
        return
    codex_ok = [
        a
        for a in accounts
        if a.provider == "codex"
        and not a.api_key
        and a.status == "ok"
        and a.observed_at is not None
        and a.observed_at > 0
    ]
    if not codex_ok:
        return
    with history.connect() as db:
        existing = {
            row[0]: row[1]
            for row in db.execute("SELECT key, value FROM prefs WHERE key LIKE 'codex_limit_state:%'").fetchall()
        }
        writes: list[tuple[str, str]] = []
        for a in codex_ok:
            obs_at = float(a.observed_at)
            skey = limit_state_key(a.identity)
            reached = any(b.label == "Credit status" and b.value == "limit reached" for b in a.benefits)
            prev_known = skey in existing
            prev_reached = False
            prev_at = 0.0
            if prev_known:
                try:
                    pdata = json.loads(existing[skey])
                    prev_reached = bool(pdata.get("reached"))
                    prev_at = float(pdata.get("at") or 0.0)
                except (TypeError, ValueError):
                    prev_known = False
            if prev_reached and not reached and 0 < obs_at - prev_at <= 6 * 3600:
                prev_dt = datetime.fromtimestamp(prev_at, tz=timezone.utc)
                obs_dt = datetime.fromtimestamp(obs_at, tz=timezone.utc)
                if 0 <= (obs_dt.date() - prev_dt.date()).days <= 1:
                    obs_payload = json.dumps({"day": obs_dt.day, "observed_at": obs_at}, separators=(",", ":"))
                    writes.append((reset_obs_key(a.identity), obs_payload))
            if not prev_known or prev_reached != reached or (reached and obs_at > prev_at):
                new_payload = json.dumps({"reached": reached, "at": obs_at}, separators=(",", ":"))
                writes.append((skey, new_payload))
        if writes:
            db.executemany("INSERT OR REPLACE INTO prefs VALUES (?, ?)", writes)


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
        and not (b.source == "meta" and b.label == "Plan source" and "inferred from advertised Ultrafast" in b.value)
    )


def enrich_codex_state(state: ProviderState, history, ledger, now: float) -> ProviderState:
    """Attach synthesized `Included credits` & cycle metadata to Codex accounts with user-configured caps."""
    if state.provider != "codex" or not state.accounts or history is None:
        return state
    caps, observed = load_codex_credit_prefs(history)
    scanned = False
    updated: list[Account] = []
    changed = False
    for a in state.accounts:
        had_inferred_pro500 = any(
            b.source == "meta" and b.label == "Plan source" and "inferred from advertised Ultrafast" in b.value
            for b in a.benefits
        )
        norm_plan = a.plan
        if norm_plan == "Education":
            norm_plan = "Edu"
        elif had_inferred_pro500 and norm_plan == "Pro $500":
            norm_plan = "Pro"
        base_benefits = _strip_synthesized(a.benefits)
        if a.api_key:
            if base_benefits != a.benefits or norm_plan != a.plan:
                a = replace(a, plan=norm_plan, benefits=base_benefits)
                changed = True
            updated.append(a)
            continue
        digest = identity_digest(a.identity)
        cap = caps.get(digest)
        obs_day = observed.get(digest)
        if cap is None and obs_day is None:
            if base_benefits != a.benefits or norm_plan != a.plan:
                a = replace(a, plan=norm_plan, benefits=base_benefits)
                changed = True
            updated.append(a)
            continue
        if norm_plan != a.plan:
            a = replace(a, plan=norm_plan)
        cycle = infer_credit_cycle(a, now, cap=cap, observed_day=obs_day)
        has_provider_allowance = any(b.label == "Included credits" for b in base_benefits)
        limit_reached = any(b.label == "Credit status" and b.value == "limit reached" for b in base_benefits)
        extra: list[Benefit] = [Benefit("Cap reset", cycle.source, "meta")]
        if cap is not None and not has_provider_allowance:
            if not scanned and ledger is not None:
                try:
                    ledger.scan(now)
                except Exception:
                    pass
                scanned = True
            overage_usd = (
                ledger.codex_overage_usd(a.account_id, cycle.cycle_start)
                if ledger is not None and a.account_id and hasattr(ledger, "codex_overage_usd")
                else 0.0
            )
            overage_cr = overage_usd * CODEX_CREDITS_PER_USD
            eff_offset = cap.offset if cap.offset_cycle == int(cycle.cycle_start) else 0.0
            total_used = max(0.0, overage_cr + eff_offset)
            extra.insert(
                0,
                Benefit(
                    "Included credits",
                    format_local_cap_benefit(total_used, cap.limit, cycle.resets_at, limit_reached=limit_reached),
                    "saved",
                ),
            )
            if eff_offset:
                sign = "+" if eff_offset > 0 else ""
                extra.append(Benefit("Cap offset", f"{sign}{_fmt_num(eff_offset)} cr manual", "meta"))
        updated.append(replace(a, benefits=base_benefits + tuple(extra)))
        changed = True
    return ProviderState(state.provider, state.title, updated, state.error) if changed else state
