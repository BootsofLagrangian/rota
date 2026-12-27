from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from filelock import FileLock

from ..domain.contract import Provider
from ..domain.models import ProviderState, SwitchResult
from ..domain.rotation import Policy, decide
from ..records.history import History

CALLER_WAIT_S = 60  # what the caller did until this long after the start has to be in the token counts


def explain(exc: Exception) -> str:
    """Internal lifecycle exceptions carry user-facing text with no credential material; keep it.

    Anything else is reduced to its type name, as before.
    """
    module = type(exc).__module__ or ""
    # The Claude/Codex/agy lifecycles, their OS primitives and the agy token reader (formerly rota.cc.*,
    # rota.agy.* and rota.agy_usage).
    if module.startswith(("rota.providers.", "rota.system.", "rota.records.agy_tokens")):
        text = " ".join(str(exc).split())
        return f"{type(exc).__name__}: {text[:240]}"
    return type(exc).__name__


class Monitor:
    def __init__(
        self, providers: dict[str, Provider], directory: Path, ledger: bool = True, aftercare: bool = True
    ):
        self.providers = providers
        self.aftercare = aftercare  # restart the Codex daemon etc. after a switch (off in the demo)
        self.history = History(directory)
        from ..records.ledger import Ledger
        from ..records.prices import PriceBook

        # Rates: built-in table, overridden by a fetched snapshot and local edits in the data directory.
        self.prices = PriceBook.load(directory if ledger else None)
        # Reads local Claude Code / Codex / Antigravity transcripts for token counts; the demo seeds rows instead.
        self.ledger = Ledger(self.history, roots={} if not ledger else None, prices=self.prices)
        self.directory = directory
        self.mutex = threading.RLock()
        self._models = (0.0, None)  # (read at, which model each session ran on)
        self._transcripts = {}  # what `sessions.started` learned from each Claude Code transcript
        self.devices = None  # an engine.devices.Devices while a board adds other machines to this one
        self.demo_running = None  # the demo's synthetic call tree; real processes never appear in it
        self.demo_call = None  # and the calls that keep coming there

    def _collect(self, provider: Provider, force: bool = False) -> ProviderState:
        try:
            if force:
                try:
                    state = provider.collect(force=True)
                except TypeError:
                    state = provider.collect()
            else:
                state = provider.collect()
            now = time.time()
            if (
                state.switched_at
            ):  # the login changed outside rota: cooldown and stale-process checks follow it
                self.history.mark_switch(state.provider, state.switched_at)
            self.history.record(state.accounts, now)
            if state.provider == "codex":
                from ..records.credits import enrich_codex_state, observe_codex_reset_state

                observe_codex_reset_state(self.history, state.accounts, now)
                state = enrich_codex_state(state, self.history, self.ledger, now)
            return state
        except Exception as exc:
            # Deliberately omit arbitrary exception messages, stdout and stderr.
            return ProviderState(
                provider.id,
                provider.title,
                error=f"Lookup failed ({type(exc).__name__}) · check login/installation",
            )

    def refresh(self, force: bool = False) -> list[ProviderState]:
        """Collect every provider concurrently; one slow upstream no longer delays the others."""
        with self.mutex:
            providers = list(self.providers.values())
            if len(providers) <= 1:
                return [self._collect(provider, force=force) for provider in providers]
            with ThreadPoolExecutor(max_workers=len(providers), thread_name_prefix="collect") as pool:
                states = list(pool.map(lambda p: self._collect(p, force=force), providers))
            self.history.save_snapshot(states, time.time())
            return states

    def apply_codex_caps(self, states: list[ProviderState], now: float | None = None) -> list[ProviderState]:
        """Re-enrich Codex accounts in `states` with saved Pro tiers, monthly caps & local overage usage (no HTTP)."""
        from ..domain.plans import PRO_TIERS, apply_pro_tier_to_account, codex_plan, is_pro_plan_label
        from ..records.credits import enrich_codex_state

        ts = time.time() if now is None else now
        tier_by_identity: dict[str, tuple[int | None, str | None]] | None = None
        codex_prov = self.providers.get("codex")
        if (
            codex_prov is not None
            and hasattr(codex_prov, "backend")
            and hasattr(codex_prov.backend, "_read_sequence")
        ):
            try:
                backend = codex_prov.backend
                seq_accounts = backend._read_sequence().get("accounts", {})
                active_num = (
                    backend.current_account_number() if hasattr(backend, "current_account_number") else None
                )
                tier_by_identity = {}
                for num, row in seq_accounts.items():
                    if not isinstance(row, dict) or row.get("authMode") == "api_key":
                        continue
                    ident = f"{row.get('email', '')}|{row.get('accountId', '')}|False"
                    usd = row.get("rotaProTierUsd")
                    base_p = (
                        codex_plan(
                            backend._account_plan(str(num), row, str(active_num) if active_num else None)
                        )
                        if hasattr(backend, "_account_plan")
                        else None
                    )
                    tier_by_identity[ident] = (
                        usd if type(usd) is int and usd in PRO_TIERS else None,
                        base_p if is_pro_plan_label(base_p) else None,
                    )
            except Exception:
                tier_by_identity = None
        out: list[ProviderState] = []
        for s in states:
            if s.provider != "codex":
                out.append(s)
                continue
            if tier_by_identity is not None and s.accounts:
                synced_accts = [
                    apply_pro_tier_to_account(a, *tier_by_identity[a.identity])
                    if not a.api_key and is_pro_plan_label(a.plan) and a.identity in tier_by_identity
                    else a
                    for a in s.accounts
                ]
                if synced_accts != list(s.accounts):
                    s = ProviderState(s.provider, s.title, synced_accts, s.error)
            out.append(enrich_codex_state(s, self.history, self.ledger, ts))
        return out

    # The board's routes to Codex store writes, credit prefs, Pulse and process scans: ui never imports
    # providers, records or system directly.

    def credit_prefs(self) -> tuple[dict, dict]:
        """Saved Codex `(caps_by_digest, observed_reset_day_by_digest)` from the history prefs table."""
        from ..records.credits import load_codex_credit_prefs

        return load_codex_credit_prefs(self.history)

    def save_credit_cap(self, account, config) -> None:
        """Save (or with `config=None` clear) a Codex account's monthly credit cap."""
        from ..records.credits import save_cap

        save_cap(self.history, account, config)

    def set_pro_tier(self, slot: str, tier: int | None):
        """Write a saved Codex Pro account's price tier (`None` returns it to the automatic label)."""
        from ..providers.codex.tiers import set_pro_tier

        return set_pro_tier(self.providers["codex"].backend, slot, tier)

    def codex_tier_hint(
        self, slot: str, identity: str, current_pro_tier: int | None
    ) -> tuple[int | None, str | None]:
        """`(saved Pro tier, automatic Pro plan label)` for Codex slot `slot`, read from its saved-account row.

        `current_pro_tier` is returned unchanged unless it is None and the row (still `identity`) saved one.
        Best effort: any failure keeps what was found so far.
        """
        from ..domain.plans import PRO_TIERS, codex_plan

        base_pro_plan: str | None = None
        try:
            backend = self.providers["codex"].backend
            seq_row = backend._read_sequence().get("accounts", {}).get(slot, {})
            row_ident = f"{seq_row.get('email', '')}|{seq_row.get('accountId', '')}|False"
            if row_ident == identity:
                if current_pro_tier is None:
                    saved_usd = seq_row.get("rotaProTierUsd")
                    if type(saved_usd) is int and saved_usd in PRO_TIERS:
                        current_pro_tier = saved_usd
                if hasattr(backend, "_account_plan") and hasattr(backend, "current_account_number"):
                    active_num = backend.current_account_number()
                    bp = backend._account_plan(slot, seq_row, str(active_num) if active_num else None)
                    base_pro_plan = codex_plan(bp)
        except Exception:
            pass
        return current_pro_tier, base_pro_plan

    def pulse(self, states: list[ProviderState], now: float, days: int, with_ledger: bool, pool: str):
        """Pulse statistics for `states`; `with_ledger=False` is the instant quota-only first paint."""
        from ..domain import pulse as pulse_stats

        return pulse_stats.compute(
            states,
            self.history,
            now,
            days,
            self.ledger if with_ledger else None,
            self.prices,
            pool,
            credit_prefs=self.credit_prefs,
            more=self.devices.tokens() if self.devices else (),
        )

    @property
    def device_state(self) -> tuple:
        """Changes when a device was added, removed, replaced under its name, or told its first counts on a new
        connection, which can be much more than what was remembered of it."""
        known = self.devices.known.values() if self.devices else ()
        return tuple((d.name, d.added, (said := d.said) and said.connection) for d in known)

    @property
    def sees_agents(self) -> bool:
        from ..system import agents

        return agents.available() or bool(self.devices)

    def forget_models(self) -> None:
        """The next look reads again which subagents there are and which model each session ran on."""
        self._models = (0.0, None)

    def running(self, now: float, alone: bool = False):
        """The call tree of the agents running on this machine, or None where processes cannot be listed. Each
        look also records which agent started which."""
        from ..domain import running
        from ..system import agents

        found = agents.scan(now)
        if found is None:
            if not alone and not self.devices:
                return None
            found = []  # the calls that left a session behind still count
        self.history.note_calls(running.new_calls(found, now))
        spend = self.ledger.spend_since(now - running.SPEND_WINDOW_S)
        week = now - running.CALLS_WINDOW_S
        read_at, models = self._models
        if models is None or now - read_at >= 60:  # the ledger itself is read once a minute
            models = self._read_models(week)
            self._models = (now, models)
        dated = self.history.dated_calls(week)
        found = running.build(found, spend, [row[1:5] for row in dated], models)
        found = replace(found, tally=running.tally(dated, models, now))
        return found if alone or not self.devices else self.devices.merged(found, now)

    def _read_models(self, since: float):
        """Which model each session ran on, after the calls that only left a session behind were noted. Both come from
        the same state of the history: when another process wrote meanwhile, all of it is read again. What is left
        over after five times comes in a minute."""
        from ..domain.running import Models

        started = None
        for _ in range(5):
            version, counted = self.history.changes(), self.ledger.read_at
            models = Models(*self.ledger.models_since(since))
            try:
                started = self._started(since) if started is None else started
                if self._note_started(started, counted, models, version):
                    break
            except Exception:  # an extra: the calls seen as processes stay on the board without it
                break
        return models

    def _started(self, since: float) -> list:
        from ..system import sessions

        own_runs = str(
            Path.home() / ".cache" / "rota"
        )  # `rota doctor` starts agents too, but no agent called them
        found = sessions.started(self.ledger.roots, since, self._transcripts)
        return [s for s in found if not s.place.startswith(own_runs)]

    def _note_started(self, started, read_at: float, models, version: int) -> bool:
        """Also count the calls that no board saw as a process: what the CLIs list as started by a command or by
        another session. The caller of a command is looked for once the token counts are past its start, because
        they say who was at work then. `models` are from the counts read at `read_at` or later. False when another
        process has written since `version`: it may have used a command, or know more about a session."""
        from ..domain.running import session_of
        from ..system.sessions import Callers

        def family(provider: str, source: str) -> str:
            return models.of(provider, session_of(provider, source)[0])[0]

        known, rows, callers = self.history.started_sessions(), [], None
        for s in started:
            if s.session in known:
                continue
            if s.own:
                rows.append((s.session, s.at, s.provider, s.provider, s.parent, True, ""))
            elif s.at + CALLER_WAIT_S <= read_at:
                callers = callers or Callers(self.history.used_commands())
                at_work = self.ledger.at_work(s.at - 180, s.at + CALLER_WAIT_S)
                caller, source, command = callers.find(s, at_work, family) or ("", "", "")
                session = session_of(caller, source)[0]
                rows.append((s.session, s.at, caller, s.provider, session, False, command))
        return not rows or self.history.note_started(rows, version)

    def stale_holders(self, providers: list[str]):
        """`(last switch per provider, processes that predate it)` for the board's Running now panel and account details."""
        from . import aftercare

        switches = {p: self.history.last_switch(p) for p in providers}
        return switches, aftercare.holders(switches)

    def rotate(
        self,
        provider_id: str,
        policy: Policy,
        apply: bool = False,
        prefetched: ProviderState | None = None,
    ) -> SwitchResult:
        with self.mutex, FileLock(str(self.directory / "rotation.lock"), timeout=1):
            provider = self.providers[provider_id]
            state = prefetched if prefetched is not None else self._collect(provider)
            now = time.time()
            decision = decide(state, policy, now, self.history.last_switch(provider_id))
            if decision.target is None:
                return SwitchResult(False, decision.reason)
            if not apply:
                return SwitchResult(False, f"Dry run → #{decision.target}: {decision.reason}")
            # Re-read the inventory before the credential write; refuse stale slot identity.
            checked = self._collect(provider)
            again = decide(checked, policy, time.time(), self.history.last_switch(provider_id))
            if (again.target, again.identity) != (decision.target, decision.identity):
                return SwitchResult(False, "Accounts/quota changed during lookup · switch on hold")
            return self._switch(provider, decision.target)

    def manual_switch(self, provider_id: str, slot: str, expected_identity: str) -> SwitchResult:
        with self.mutex, FileLock(str(self.directory / "rotation.lock"), timeout=1):
            provider = self.providers[provider_id]
            state = self._collect(provider)
            target = next((a for a in state.accounts if a.slot == slot), None)
            if state.error or target is None or target.key != expected_identity:
                return SwitchResult(False, "Account list changed. Refresh and select again.")
            if target.active:
                return SwitchResult(False, f"#{slot} {target.label} is already active · no switch needed")
            if not target.switchable or target.status == "quarantined" or target.disabled:
                return SwitchResult(False, "Account is not switchable or excluded")
            return self._switch(provider, slot)

    def remove_account(self, provider_id: str, slot: str, expected_key: str) -> str:
        with self.mutex, FileLock(str(self.directory / "rotation.lock"), timeout=1):
            provider = self.providers[provider_id]
            if not hasattr(provider, "remove"):
                return "This provider does not support removing saved accounts."
            return provider.remove(slot, expected_key)

    def _switch(self, provider: Provider, slot: str) -> SwitchResult:
        # Cool down real switches and ambiguous exceptions (a timeout can occur AFTER credentials change),
        # never clean no-op returns (`switched=False`).
        now = time.time()
        try:
            result = provider.switch(slot)
        except Exception as exc:
            self.history.mark_switch(provider.id, now)
            return SwitchResult(False, f"Switch not completed · {explain(exc)}")
        if result.switched:
            self.history.mark_switch(provider.id, now)
        if result.switched and self.aftercare:
            from . import aftercare

            try:
                note = aftercare.run(provider.id, now).message
            except Exception as exc:  # never let cleanup turn a successful switch into an error
                note = f"cleanup skipped · {explain(exc)}"
            if note:
                result = SwitchResult(True, f"{result.message} {note}")
        return result
