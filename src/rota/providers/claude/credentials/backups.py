# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Per-account backup half of ``CredentialStore``: ``.enc`` files vs the macOS Keychain.

Holds backend selection for slot backups, the Keychain-only and file-only
primitives, the ``.enc``-wins read and post-Keychain-write reconciliation, slot
reads/writes/deletes (including the strict delete used by account removal), and
the retained ``.prev`` generation. Mixed into
:class:`rota.providers.claude.credentials.store.CredentialStore`.
"""

from __future__ import annotations

import base64
import os
import sys
from pathlib import Path

from rota.providers.claude.credentials.kinds import (
    SECURITY_SERVICE,
    _StoreHost,
)
from rota.providers.claude.snapshot import Platform
from rota.providers.errors import (
    CredentialError,
)
from rota.system import keychain as macos_keychain
from rota.system.files import replace_with_retry


class AccountBackupMixin:
    """Per-account backup storage, reconciliation and the retained ``.prev`` copy."""

    _host: _StoreHost

    def _uses_file_backup_backend(self) -> bool:
        """Whether per-account backup *writes* go to files vs. the Keychain.

        Linux/WSL/Windows always use base64 ``.enc`` files under ``credentials_dir``
        (Windows moved off the Credential Manager because it rejects entries over
        ~2,500 bytes, #45). macOS uses the Keychain while it's usable and falls back
        to ``.enc`` files when it isn't (headless/SSH/locked); UNKNOWN platforms have
        no Keychain, so they use files too. Backup *reads* are ``.enc``-wins
        regardless (see ``_read_account_credentials``).
        """
        return not self._use_keychain()

    # -- backup credential backends ---------------------------------------
    #
    # Two backends for per-account backups: base64 ``.enc`` files under
    # ``credentials_dir`` and the macOS Keychain (``SECURITY_SERVICE``). On macOS
    # reads are ``.enc``-wins: a fallback ``.enc`` (written while the Keychain was
    # unusable) is authoritative over a possibly-stale Keychain copy, so a Keychain
    # that recovers can't shadow a newer file. A successful Keychain write
    # therefore reconciles the ``.enc`` away (correctness-critical, not best-effort).

    def _backup_enc_path(self, account_num: str, email: str) -> Path:
        return self._host.credentials_dir / f".creds-{account_num}-{email}.enc"

    def _backup_username(self, account_num: str, email: str) -> str:
        return f"account-{account_num}-{email}"

    def _kc_read_backup(self, account_num: str, email: str) -> str:
        """Read a per-account backup from the Keychain only (no file fallback).

        Routes through ``_kc_call`` (so a failure flips the capability cache).
        Returns ``""`` when the item is absent; raises on a Keychain failure so
        the caller decides (normal reads swallow it; the migration defers).
        """
        creds = self._kc_call(
            macos_keychain.get_password,
            SECURITY_SERVICE,
            self._backup_username(account_num, email),
        )
        return creds or ""

    def _kc_write_backup(self, account_num: str, email: str, credentials: str) -> None:
        """Write a per-account backup to the Keychain only. Raises on failure."""
        self._kc_call(
            macos_keychain.set_password,
            SECURITY_SERVICE,
            self._backup_username(account_num, email),
            credentials,
        )

    def _kc_delete_backup(self, account_num: str, email: str) -> None:
        """Delete a per-account backup Keychain item only. Raises on failure."""
        self._kc_call(
            macos_keychain.delete_password,
            SECURITY_SERVICE,
            self._backup_username(account_num, email),
        )

    def _kc_delete_backup_prev(self, account_num: str, email: str) -> None:
        """Delete a slot's retained ``.prev`` Keychain item. Raises on failure."""
        self._kc_call(
            macos_keychain.delete_password,
            SECURITY_SERVICE,
            self._prev_backup_username(account_num, email),
        )

    def _delete_backup_keychain_quiet(self, account_num: str, email: str) -> None:
        """Best-effort backup Keychain delete (never raises)."""
        try:
            self._kc_delete_backup(account_num, email)
        except Exception as e:
            self._host._logger.warning(f"Failed to delete credentials from Keychain: {e}")

    def _write_backup_enc(self, account_num: str, email: str, credentials: str) -> None:
        """Atomically write a per-account backup ``.enc`` (base64) file."""
        self._atomic_b64_write(self._backup_enc_path(account_num, email), credentials)

    def _atomic_b64_write(self, target: Path, credentials: str) -> None:
        """Atomically write a base64-encoded credential file (0600)."""
        self._host.credentials_dir.mkdir(parents=True, exist_ok=True)
        enc_file = target
        encoded = base64.b64encode(credentials.encode("utf-8")).decode("utf-8")
        import tempfile

        fd, tmp_path = tempfile.mkstemp(dir=str(self._host.credentials_dir), suffix=".tmp")
        try:
            os.write(fd, encoded.encode("utf-8"))
            os.close(fd)
            fd = -1
            replace_with_retry(tmp_path, str(enc_file))
            if sys.platform != "win32":
                os.chmod(str(enc_file), 0o600)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _reconcile_enc_after_keychain_write(self, account_num: str, email: str, credentials: str) -> None:
        """Stop a leftover ``.enc`` from shadowing a just-written Keychain backup.

        ``.enc``-wins reads make this correctness-critical: delete the ``.enc``; if
        the delete fails, atomically rewrite it with the same fresh creds; if that
        also fails, raise so the inconsistency surfaces rather than serving stale.
        """
        enc_file = self._backup_enc_path(account_num, email)
        if not enc_file.exists():
            return
        try:
            enc_file.unlink()
            return
        except Exception as e:
            self._host._logger.warning(
                f"Could not delete .enc after Keychain backup write ({e}); "
                "rewriting it with the fresh credentials to keep both consistent"
            )
        self._write_backup_enc(account_num, email, credentials)

    def _read_account_credentials(self, account_num: str, email: str, failed: list | None = None) -> str:
        """Read account credentials from backup. ``""`` when missing.

        macOS is ``.enc``-wins (a fallback file beats a possibly-stale Keychain
        copy); only an absent or corrupt ``.enc`` falls through to the Keychain.
        Linux/WSL/Windows read the ``.enc`` only.
        """
        enc_file = self._backup_enc_path(account_num, email)
        try:
            # `stat`, NOT `exists`. `Path.exists()` SWALLOWS OSError from 3.13
            # on and answers False, so an unsearchable credentials/ dir became
            # byte-identical to a genuinely absent backup — on 3.12 the raise
            # reached the handler below and marked the read failed, on 3.13+
            # nothing did. The platform decided whether a read failure was
            # reported, and the fleet runs both (3.12 on two machines, 3.14 on
            # one). `stat` raises on every version, so the distinction the
            # handler below exists to draw survives on all of them.
            enc_file.stat()
        except FileNotFoundError:
            enc_present = False
        except OSError as e:
            # The directory itself could not be searched (permissions, a
            # mid-unmount, ...) — a real read failure, same as the arm below
            # that fires once the file is known to exist. Not marking
            # `failed` here makes an unsearchable dir byte-identical to a
            # genuinely absent backup, which is exactly what C1 fixed for
            # the file itself six lines below.
            if failed is not None:
                failed.append(True)
            self._host._logger.warning(f"Failed to read credentials file: {e}")
            enc_present = False
        else:
            enc_present = True
        if enc_present:
            try:
                encoded = enc_file.read_text(encoding="utf-8").strip()
            except OSError as e:
                # The .enc EXISTS but could not be read (permissions, a
                # mid-unmount, ...) — a real read failure, not "no backup".
                # Reported through the caller's list, the same as the
                # Keychain OSError arm below: this is the ONLY backend on
                # Linux/WSL/Windows, and it wins over the Keychain on macOS,
                # so masking it must not read as "absent" on any platform.
                if failed is not None:
                    failed.append(True)
                self._host._logger.warning(f"Failed to read credentials file: {e}")
            else:
                try:
                    # validate=True: reject non-alphabet junk (e.g. "!!!!") instead
                    # of silently discarding it to empty bytes, which would let a
                    # corrupt .enc shadow a valid Keychain copy.
                    decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
                except Exception as e:
                    # Corrupt/garbled .enc → on macOS fall through to the Keychain
                    # copy (documented recovery) — content-level, not a read
                    # failure, so this does NOT mark `failed`.
                    self._host._logger.warning(f"Failed to read credentials file: {e}")
                else:
                    if decoded:
                        return decoded
                    # Empty/whitespace .enc is not a real backup → try the Keychain.
        if self._host.platform == Platform.MACOS:
            try:
                return self._kc_read_backup(account_num, email)
            except macos_keychain.KEYCHAIN_ERRORS as e:
                # Reported through the caller's list, not an instance flag:
                # that flag was shared by every thread and its window spans a
                # ~10-50ms `security` subprocess. Measured with one sibling
                # reader, slot 2 genuinely denied: 2 of 60 reads came back
                # "readable", and the consume gate then POSTs a spent grant.
                if failed is not None:
                    failed.append(True)
                self._host._logger.warning(f"Failed to read credentials from Keychain: {e}")
        return ""

    def _read_account_credentials_ex(self, account_num: str, email: str) -> tuple[str, bool]:
        """Backup read with an unreadable-vs-absent verdict.

        Returns ``(value, unreadable)``. ``unreadable`` is True when the read
        that produced ``""`` actually FAILED rather than finding nothing: the
        ``.enc`` exists but raised an ``OSError`` (permissions, a mid-unmount
        — every platform), or the ``.enc`` had nothing and the macOS Keychain
        read itself *raised* (locked / denied / timeout). A genuinely absent
        backup (no .enc, keychain answered "not found") reads as
        ``("", False)``. Callers use the distinction to say "keychain
        unavailable — retry from a GUI session" instead of nudging the user
        into an unnecessary re-add/re-login. The ``.enc`` is the ONLY backend
        on Linux/WSL/Windows, so its own read failure must reach this verdict
        there too, not only on macOS.
        """
        failed: list = []
        value = self._read_account_credentials(account_num, email, failed)
        if value:
            return value, False
        if self._host.platform != Platform.MACOS:
            return "", bool(failed)
        # Whether THIS read reached the Keychain, observed at the read itself.
        #
        # This used to ask `_keychain_unreadable`, which answers a different
        # question: has any Keychain op failed and not been superseded. It gets
        # overwritten by an unrelated event. `_pin_file_mode` sets
        # `_file_mode_is_ours` and clears the re-probe deadline, and on macOS it
        # is only reachable THROUGH a Keychain op that just failed — both call
        # sites are in the fallback branch of a write that raised. So one
        # active-credential write fallback flipped this answer for the rest of
        # the process while the Keychain stayed locked:
        #
        #     state A   _read_account_credentials_ex('3') -> ('', True)
        #     ...one fallback write...
        #     state B   _read_account_credentials_ex('3') -> ('', False)
        #
        # The pin's premise ("we wrote the credential to the file, that file is
        # the authority") holds for the ACTIVE credential and says nothing about
        # the BACKUP, which is Keychain-only by design —
        # `_reconcile_enc_after_keychain_write` deletes the `.enc` after a
        # successful Keychain write. So the consume gate read "genuinely empty",
        # POSTed the caller's possibly-superseded snapshot, took invalid_grant,
        # and quarantined a slot whose live refresh token was sitting unread.
        #
        # Cleared above rather than trusted from a previous call: a caller that
        # substitutes `_read_account_credentials` never reaches the setter, and
        # a stale True there would defer forever.
        #
        # Swapping this for `_keychain_unreadable` was once believed to leave
        # the suite green on a single thread (the process flag supposedly
        # agreeing with `_kc_read_backup`'s own `_kc_call`-routed verdict on
        # every state one thread can reach) — re-measured directly (swap the
        # return value, run the full suite) and that does NOT reproduce:
        # `TestOurOwnFileModeIsNotAKeychainFailure::
        # test_two_concurrent_backup_reads_keep_their_own_verdicts` and
        # `TestEncPermissionDeniedIsUnreadable::
        # test_unreadable_enc_is_not_absent_on_macos` both fail on a single
        # thread. Concurrently it is wrong for the additional reason above
        # (the sentinel calls this seam unlocked while the consume gate holds
        # a per-slot lock, and the TUI runs three workers on one store) — but
        # the single-thread case was never actually safe either.
        return "", bool(failed)

    def _write_account_credentials(self, account_num: str, email: str, credentials: str) -> None:
        """Write account credentials to backup (pure I/O — no session invalidation).

        macOS writes the Keychain when usable, then reconciles the ``.enc`` away
        (see ``_reconcile_enc_after_keychain_write``). When the Keychain is unusable
        it writes the ``.enc`` atomically, then best-effort deletes any stale
        Keychain copy so a recovered Keychain can't shadow the fresh file.
        Linux/WSL/Windows write the ``.enc`` only.

        Raises on a file-write failure **before** returning, so the switcher wrapper
        runs ``_post_backup_write`` exactly once and only after a successful write.

        Before overwriting, the current generation is retained as a ``.prev`` file
        (one generation, best-effort): a refresh token exists in exactly one place,
        giving a misclassified overwrite a best-effort chance of recovery without
        a /login.
        """
        self._retain_previous_backup(account_num, email, credentials)
        if self._use_keychain():
            try:
                self._kc_write_backup(account_num, email, credentials)
            except macos_keychain.KEYCHAIN_ERRORS as e:
                # Keychain unusable; _kc_call flipped routing to file mode.
                # (A programming error is NOT caught here — it propagates.)
                self._host._logger.warning(f"Keychain backup write failed, falling back to file: {e}")
            else:
                self._reconcile_enc_after_keychain_write(account_num, email, credentials)
                return

        # File mode: write the .enc atomically, then (macOS) best-effort drop the
        # stale Keychain copy so a recovered Keychain can't shadow the fresh file.
        try:
            self._write_backup_enc(account_num, email, credentials)
        except Exception as e:
            self._host._logger.warning(f"Failed to write credentials file: {e}")
            raise
        if self._host.platform == Platform.MACOS:
            self._delete_backup_keychain_quiet(account_num, email)

    def _delete_account_credentials(self, account_num: str, email: str) -> None:
        """Delete account credentials from backup (both backends on macOS).

        Removes the ``.enc`` file(s) and, on macOS, the Keychain item(s). The
        Keychain delete is best-effort: if it's locked the item may linger as
        harmless unreferenced cruft (the slot is gone from sequence.json; a re-add
        overwrites it via ``-U``; purge sweeps it). Includes the legacy
        ``account-None-{email}`` alias.
        """
        nums = [account_num]
        if str(account_num) != "None":
            nums.append("None")
        for num in nums:
            enc_file = self._backup_enc_path(num, email)
            try:
                if enc_file.exists():
                    enc_file.unlink()
            except Exception as e:
                self._host._logger.warning(f"Failed to delete credentials file: {e}")
            if self._host.platform == Platform.MACOS:
                self._delete_backup_keychain_quiet(num, email)
            self.delete_previous_backup(num, email)

    def delete_account_credentials_strict(self, account_num: str, email: str) -> None:
        """Clear a slot key, failing closed: raise unless emptiness is assured.

        For transactional pre-commit clears (the swap/move write-or-clear
        step and rollback restoration): a destination that must be empty but
        may still serve material is exactly the wrong-credential state the
        transaction exists to prevent, so backend failures must abort the
        commit rather than be logged away. A read-back alone cannot provide
        this: the normal reader converts Keychain errors to ``""``, which
        conflates "absent" with "unreadable" — a locked Keychain holding a
        stale item would pass verification and resurface on unlock. So the
        served backends are deleted with errors propagating; absence itself
        counts as success on both (missing ``.enc``; Keychain rc 44). The
        Keychain delete runs even when routing says file mode, for the same
        reason. Legacy-alias and ``.prev`` sweeps stay best-effort — reads
        never serve them. The best-effort variant remains right for
        post-commit cleanup, where a failure only leaks an unreferenced file.
        """
        # Best-effort sweep first: same cruft cleanup (legacy alias, .prev,
        # quiet Keychain) a normal delete performs.
        self._delete_account_credentials(account_num, email)
        # Then assure the served key really is gone, propagating failures.
        # Unconditional unlink: exists() returns False on an inaccessible
        # directory, which would fail open here — missing is fine
        # (missing_ok), permission/I/O errors must abort the commit.
        try:
            self._backup_enc_path(account_num, email).unlink(missing_ok=True)
            if self._host.platform == Platform.MACOS:
                self._kc_delete_backup(account_num, email)
        except (OSError, *macos_keychain.KEYCHAIN_ERRORS) as e:
            raise CredentialError(
                f"Could not clear stored credentials for slot {account_num} "
                f"({email}) — aborting before commit: {e}"
            ) from e
        # Final belt: catches any backend view the deletes above missed. The
        # plain reader cannot serve this — it is the exact reader this
        # docstring says "conflates absent with unreadable" — so an
        # unreadable-but-present view (a locked Keychain, a permission
        # glitch on the .enc) would pass verification and resurface later.
        # `_ex` distinguishes the two; either a served value OR an
        # unreadable verdict aborts the commit.
        value, unreadable = self._read_account_credentials_ex(account_num, email)
        if value or unreadable:
            raise CredentialError(
                f"Could not clear stored credentials for slot {account_num} "
                f"({email}) — aborting before commit"
            )

    def delete_previous_backup(self, account_num: str, email: str) -> None:
        """Drop a slot key's retained ``.prev`` generation (both backends).

        Best-effort, like retention itself. Called from full-key deletion,
        and on its own when a key's history stops belonging to its account —
        a renumber (swap/move) writes another account's material through the
        key, and recovery must never resurrect the displaced generation onto
        the key's new owner.
        """
        prev_file = self._prev_backup_path(account_num, email)
        try:
            if prev_file.exists():
                prev_file.unlink()
        except Exception as e:
            self._host._logger.warning(f"Failed to delete .prev file: {e}")
        if self._host.platform == Platform.MACOS:
            try:
                self._kc_delete_backup_prev(account_num, email)
            except Exception as e:
                self._host._logger.warning(f"Failed to delete .prev from Keychain: {e}")

    # -- previous-generation retention -------------------------------------
    #
    # One retained generation per slot, routed by the same rule as the backup
    # itself: Keychain when the Keychain is in use, ``.enc.prev`` file
    # otherwise. Retention must not *weaken* the user's storage posture — a
    # Mac whose credentials live in the Keychain must not grow a plaintext
    # copy just for recovery. Best-effort by design: the *primary* safety
    # boundary is the switch-time provenance check + unclaimed stash (whose
    # failure aborts); ``.prev`` is defense in depth for writes that were
    # classified as safe but weren't.

    def _prev_backup_path(self, account_num: str, email: str) -> Path:
        return self._host.credentials_dir / f".creds-{account_num}-{email}.enc.prev"

    def _prev_backup_username(self, account_num: str, email: str) -> str:
        return f"{self._backup_username(account_num, email)}.prev"

    def _retain_previous_backup(self, account_num: str, email: str, new_credentials: str) -> None:
        """Retain the slot's current backup as ``.prev`` before it is replaced.

        C1: when the current generation can't be read (a locked Keychain, an
        unreadable ``.enc``), the caller's overwrite proceeds regardless — the
        write this retention protects is never conditional on retention
        succeeding. No ``.prev`` is written in that case (see the WITHDRAWN
        comment below for why a checkpoint of the incoming bytes was tried
        and reverted).
        """
        try:
            current, unreadable = self._read_account_credentials_ex(account_num, email)
        except Exception as e:  # pragma: no cover - _read swallows its own errors
            self._host._logger.warning(f"Could not read backup for retention: {e}")
            return
        if unreadable:
            # WITHDRAWN (round 10): rounds 8 and 9 tried to salvage this path by
            # checkpointing the INCOMING bytes as `.prev`. Both attempts shipped
            # a regression, each found by the next review:
            #
            #   r8  overwrote a real `.prev` holding a genuine previous
            #       generation with a duplicate of the incoming bytes.
            #   r9  guarded that with `_read_previous_backup`, which collapses
            #       absent / unreadable / corrupt to `""` -- so on a LOCKED
            #       Keychain (the very scenario this branch names) the guard
            #       reads "" and fires anyway, writing a plaintext `.enc.prev`
            #       that then WINS over the real Keychain `.prev` by the
            #       .enc-wins rule and shadows it even after the lock clears.
            #
            # Measured, r9 tree, controls first:
            #   readable + real .prev exists  -> wrote NOTHING  (guard works)
            #   readable + no prior .prev     -> wrote kc        (checkpoint)
            #   LOCKED   + real Keychain .prev-> wrote FILE      (SHADOWS IT)
            #
            # The honest position is that the true previous generation is
            # unrecoverable here, and a checkpoint that can silently outrank a
            # real one is worse than the absence it was meant to fill. Warn and
            # decline. `upstream/main` has no `.prev` at all, so this is no
            # worse there; what it is not is a cushion that lies.
            self._host._logger.warning(
                f"Could not retain previous credential generation for "
                f"account {account_num}: the current backup exists but "
                "could not be read (not absent) — no .prev recovery copy "
                "will exist for this write"
            )
            return
        if not current or current == new_credentials:
            return
        try:
            if self._use_keychain():
                self._kc_call(
                    macos_keychain.set_password,
                    SECURITY_SERVICE,
                    self._prev_backup_username(account_num, email),
                    current,
                )
            else:
                self._atomic_b64_write(self._prev_backup_path(account_num, email), current)
        except Exception as e:
            self._host._logger.warning(
                f"Failed to retain previous credential generation for account {account_num}: {e}"
            )

    def _read_previous_backup(self, account_num: str, email: str) -> str:
        """Read the retained previous generation. ``""`` when absent/corrupt.

        ``.enc.prev``-wins like the main backup read: a file written while the
        Keychain was unusable beats a possibly-stale Keychain copy.
        """
        prev_file = self._prev_backup_path(account_num, email)
        if prev_file.exists():
            try:
                encoded = prev_file.read_text(encoding="utf-8").strip()
                decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
                if decoded:
                    return decoded
            except Exception as e:
                self._host._logger.warning(f"Failed to read .prev file: {e}")
        if self._host.platform == Platform.MACOS:
            try:
                return (
                    self._kc_call(
                        macos_keychain.get_password,
                        SECURITY_SERVICE,
                        self._prev_backup_username(account_num, email),
                    )
                    or ""
                )
            except macos_keychain.KEYCHAIN_ERRORS as e:
                self._host._logger.warning(f"Failed to read .prev from Keychain: {e}")
        return ""
