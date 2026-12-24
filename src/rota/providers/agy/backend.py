"""The AGY surface rota uses: inventory, registration and verified switching."""

import time
from pathlib import Path

from .credentials import CredentialError, FileBackend
from .files import locked
from .manager import Manager, with_registry
from .quota import windows
from .store import Registry, load_cred


class AgyBackend:
    def __init__(self, manager: Manager | None = None):
        self.manager = manager or Manager()
        # What the last snapshot did about a login changed outside rota: (kind, account, other, when) or None.
        self.last_reconcile = None

    def snapshot(self, force: bool = False) -> list[dict]:
        mgr = self.manager
        with locked():
            reg = Registry.load()
            try:
                outcome = mgr.reconcile(reg)
                self.last_reconcile = (*outcome, time.time()) if outcome else None
                active = mgr.capture_active(reg)
                for account in reg.ordered():
                    if not account.disabled:
                        mgr.refresh_usage(
                            reg,
                            account,
                            force=force,
                            active=active,
                            max_age=min(50, mgr.settings.get("usage.max_age_seconds")),
                        )
                rows = []
                now = time.time()
                for account in reg.ordered():
                    rec = mgr.cached(account)
                    reading = rec.get("reading") or {}
                    cred = load_cred(account.slot)
                    rows.append(
                        {
                            "number": account.slot,
                            "email": account.email,
                            "alias": account.alias,
                            "active": bool(active and active.slot == account.slot),
                            "disabled": account.disabled,
                            "quarantined": account.quarantined,
                            "limitedUntil": account.limited_until if account.is_limited(now) else None,
                            "switchable": cred is not None,
                            "accessExpiresAt": cred.expiry if cred else None,
                            "usageError": rec.get("error"),
                            "usageStatus": rec.get("status") or "unavailable",
                            "usageFetchedAt": reading.get("ts"),
                            "usage": {
                                key: {"usedPct": value["used"], "resetsAt": value["resets_at"]}
                                for key, value in windows(reading).items()
                            }
                            | ({"resetCredits": banked} if (banked := reading.get("banked_resets")) else {}),
                        }
                    )
                return rows
            finally:
                reg.save()

    def register(self, workdir: Path | None = None) -> str:
        def add(reg):
            account, action = self.manager.add(reg, from_dir=workdir)
            return f"{action.capitalize()} account {account.slot}: {account.label}"

        return with_registry(add)

    def check_enrollment(self):
        if not isinstance(self.manager.backend, FileBackend):
            raise CredentialError(
                "Isolated AGY enrollment requires the file backend on this platform. "
                "Register an existing login with rota add agy instead."
            )

    def switch(self, slot: str) -> dict:
        def switch(reg):
            account = reg.resolve(slot)
            if account.disabled:
                raise CredentialError(f"account {account.slot} is disabled")
            return self.manager.switch(reg, account).as_json()

        return with_registry(switch)
