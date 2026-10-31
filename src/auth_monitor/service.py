from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from filelock import FileLock

from .history import History
from .models import ProviderState, SwitchResult
from .providers import Provider
from .rotation import Policy, decide


def explain(exc: Exception) -> str:
    """Upstream switcher exceptions carry user-facing text with no credential material; keep it.

    Anything else is reduced to its type name, as before.
    """
    module = type(exc).__module__ or ""
    if module.startswith(("claude_swap", "antigravity_swap")):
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
        from .ledger import Ledger
        from .prices import PriceBook

        # Rates: built-in table, overridden by a fetched snapshot and local edits in the data directory.
        self.prices = PriceBook.load(directory if ledger else None)
        # Reads local Claude Code / Codex / Antigravity transcripts for token counts; the demo seeds rows instead.
        self.ledger = Ledger(self.history, roots={} if not ledger else None, prices=self.prices)
        self.directory = directory
        self.mutex = threading.RLock()

    def _collect(self, provider: Provider) -> ProviderState:
        try:
            state = provider.collect()
            self.history.record(state.accounts, time.time())
            return state
        except Exception as exc:
            # Deliberately omit arbitrary exception messages, stdout and stderr.
            return ProviderState(
                provider.id,
                provider.title,
                error=f"Lookup failed ({type(exc).__name__}) · check login/installation",
            )

    def refresh(self) -> list[ProviderState]:
        """Collect every provider concurrently; one slow upstream no longer delays the others."""
        with self.mutex:
            providers = list(self.providers.values())
            if len(providers) <= 1:
                return [self._collect(provider) for provider in providers]
            with ThreadPoolExecutor(max_workers=len(providers), thread_name_prefix="collect") as pool:
                states = list(pool.map(self._collect, providers))
            self.history.save_snapshot(states, time.time())
            return states

    def rotate(self, provider_id: str, policy: Policy, apply: bool = False) -> SwitchResult:
        with self.mutex, FileLock(str(self.directory / "rotation.lock"), timeout=1):
            provider = self.providers[provider_id]
            state = self._collect(provider)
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
            if not target.switchable or target.status == "quarantined" or target.disabled:
                return SwitchResult(False, "Account is not switchable or excluded")
            return self._switch(provider, slot)

    def _switch(self, provider: Provider, slot: str) -> SwitchResult:
        # Also cool down ambiguous failures: a timeout can occur AFTER credentials change.
        now = time.time()
        self.history.mark_switch(provider.id, now)
        try:
            result = provider.switch(slot)
        except Exception as exc:
            return SwitchResult(False, f"Switch not completed · {explain(exc)}")
        if result.switched and self.aftercare:
            from . import aftercare

            try:
                note = aftercare.run(provider.id, now).message
            except Exception as exc:  # never let cleanup turn a successful switch into an error
                note = f"cleanup skipped · {explain(exc)}"
            if note:
                result = SwitchResult(True, f"{result.message} {note}")
        return result
