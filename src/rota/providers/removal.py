"""Remove saved accounts under their store locks; running CLI logins stay intact."""

from contextlib import nullcontext

from ..domain.models import Account


def account_key(provider, slot, email, org="", api=False):
    return Account(provider, str(slot), "", f"{email}|{org}|{api}").key


def remove_coding(provider, slot, expected_key):
    from .errors import AccountNotFoundError, ValidationError
    from .locks import FileLock

    backend = provider.backend
    consume = (
        FileLock(backend.credentials_dir / f".consume-{slot}.lock")
        if provider.id == "claude"
        else nullcontext()
    )
    with consume, FileLock(backend.lock_file):
        data = (backend._get_sequence_data() if provider.id == "claude" else backend._read_sequence()) or {}
        row = data.get("accounts", {}).get(slot)
        if row is None:
            raise AccountNotFoundError("Account list changed; refresh and select again")
        email = row.get("email", "")
        org = row.get("organizationUuid", "") if provider.id == "claude" else row.get("accountId", "")
        api = (
            backend._account_kind(slot) == "api_key"
            if provider.id == "claude"
            else row.get("authMode") == "api_key"
        )
        if account_key(provider.id, slot, email, org or "", api) != expected_key:
            raise ValidationError("Account list changed; refresh and select again")
        if provider.id == "claude":
            backend._refuse_session_shell()
            backend._ensure_no_live_session(slot, email, "remove account")
            from pathlib import Path

            from ..system.profiles import getenv
            from .claude.paths import get_claude_config_home, get_default_claude_config_home

            secure = getenv("CLAUDE_SECURESTORAGE_CONFIG_DIR")
            secure_home = (
                (Path(secure) if secure else get_default_claude_config_home())
                if secure is not None
                else get_claude_config_home()
            )
            session = backend._session_dir(slot, email)
            session_is_current = session.resolve() in {
                get_claude_config_home().resolve(),
                secure_home.resolve(),
            }
        # The atomic roster write commits unregistration before cleanup. Failed writes
        # leave all credential copies intact; cleanup failures remain visible to the user.
        del data["accounts"][slot]
        if "sequence" in data:
            data["sequence"] = [n for n in data["sequence"] if str(n) != slot]
        if str(data.get("activeAccountNumber")) == slot:
            data["activeAccountNumber"] = None
        if provider.id == "claude":
            from .claude.snapshot import get_timestamp

            data["lastUpdated"] = get_timestamp()
            backend._write_json(backend.sequence_file, data)
        else:
            backend._write_sequence(data)
        try:
            if provider.id == "claude":
                backend._store.delete_account_credentials_strict(slot, email)
                (backend.configs_dir / f".claude-config-{slot}-{email}.json").unlink(missing_ok=True)
                from ..system import keychain as macos_keychain
                from .claude.credentials.kinds import keychain_service_name
                from .claude.session import clear_session_stale
                from .claude.snapshot import Platform

                # Cleanup must report failures that the older best-effort helpers swallow.
                for number in (slot, "None"):
                    backend._store._backup_enc_path(number, email).unlink(missing_ok=True)
                    backend._store._prev_backup_path(number, email).unlink(missing_ok=True)
                    if backend.platform == Platform.MACOS:
                        backend._store._kc_delete_backup(number, email)
                        backend._store._kc_delete_backup_prev(number, email)
                if not session_is_current:
                    if backend.platform == Platform.MACOS:
                        macos_keychain.delete_password(
                            keychain_service_name(session), macos_keychain.keychain_account_name()
                        )
                    (session / ".credentials.json").unlink(missing_ok=True)
                    clear_session_stale(session)
                backend._prune_mappings(email, org or "")
                backend._usage_store.remove(slot)
                for entry, meta in backend._store._list_unclaimed_credentials().items():
                    if str(meta.get("configSlot")) == slot:
                        backend._store._stash_entry_path(entry).unlink(missing_ok=True)
                        backend._store._remove_unclaimed_credential(entry)
            else:
                backend._credential_path(slot).unlink(missing_ok=True)
                backend._usage_cache.pop(slot, None)
                backend._usage_identities.pop(slot, None)
        except Exception:
            return f"Removed saved account #{slot}; some saved files could not be cleaned up. Current CLI login unchanged."
    return f"Removed saved account #{slot}. Current CLI login unchanged."


def remove_agy(backend, slot, expected_key):
    from .agy import paths
    from .agy.credentials import FileBackend
    from .agy.files import locked
    from .agy.store import Registry, StoreError, cred_path, usage_path

    with locked():
        reg = Registry.load()
        account = reg.get(int(slot))
        if account is None or account_key("agy", slot, account.email) != expected_key:
            raise StoreError("Account list changed; refresh and select again")
        reg.accounts = [a for a in reg.accounts if str(a.slot) != slot]
        reg.mappings = {k: v for k, v in reg.mappings.items() if str(v) != slot}
        reg.save()
        try:
            current = backend.manager.backend
            live_file = current.path.resolve() if isinstance(current, FileBackend) else None
            for saved in (cred_path(int(slot)), FileBackend(paths.session_dir(int(slot))).path):
                if saved.resolve() != live_file:
                    saved.unlink(missing_ok=True)
            usage_path(int(slot)).unlink(missing_ok=True)
        except OSError:
            return f"Removed saved account #{slot}; some saved files could not be cleaned up. Current CLI login unchanged."
    return f"Removed saved account #{slot}. Current CLI login unchanged."
