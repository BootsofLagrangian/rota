"""Codex credit prefs in rota's history database: saved caps, reset observations and their enrichment.

The rules (cycle inference, cap config, benefit formatting) live in :mod:`rota.domain.credits`; this module
is the part that reads and writes the history ``prefs`` table and runs the ledger scan for local overage.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone

from ..domain.credits import (
    CAP_PREF_PREFIX,
    CODEX_CREDITS_PER_USD,
    RESET_OBS_PREFIX,
    CreditCapConfig,
    _fmt_num,
    _strip_synthesized,
    cap_pref_key,
    format_local_cap_benefit,
    identity_digest,
    infer_credit_cycle,
    limit_state_key,
    reset_obs_key,
)
from ..domain.models import Account, Benefit, ProviderState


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
            for row in db.execute(
                "SELECT key, value FROM prefs WHERE key LIKE 'codex_limit_state:%'"
            ).fetchall()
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
                    obs_payload = json.dumps(
                        {"day": obs_dt.day, "observed_at": obs_at}, separators=(",", ":")
                    )
                    writes.append((reset_obs_key(a.identity), obs_payload))
            if not prev_known or prev_reached != reached or (reached and obs_at > prev_at):
                new_payload = json.dumps({"reached": reached, "at": obs_at}, separators=(",", ":"))
                writes.append((skey, new_payload))
        if writes:
            db.executemany("INSERT OR REPLACE INTO prefs VALUES (?, ?)", writes)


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
            b.source == "meta"
            and b.label == "Plan source"
            and "inferred from advertised Ultrafast" in b.value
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
                    format_local_cap_benefit(
                        total_used, cap.limit, cycle.resets_at, limit_reached=limit_reached
                    ),
                    "saved",
                ),
            )
            if eff_offset:
                sign = "+" if eff_offset > 0 else ""
                extra.append(Benefit("Cap offset", f"{sign}{_fmt_num(eff_offset)} cr manual", "meta"))
        updated.append(replace(a, benefits=base_benefits + tuple(extra)))
        changed = True
    return ProviderState(state.provider, state.title, updated, state.error) if changed else state
