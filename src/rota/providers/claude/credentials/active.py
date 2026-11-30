# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Active-credential half of ``CredentialStore``: Keychain routing and Claude Code's live store.

Holds the per-process Keychain capability learning (``_kc_call``,
``_use_keychain``, ``_pin_file_mode``, ``_keychain_unreadable``), the classified
read of Claude Code's active credential (OAuth Keychain item, plaintext
``.credentials.json``, managed API key), ``~/.claude.json`` reads and key-scoped
updates, and the single-auth-axis writes (OAuth vs managed key) with their
stale-Keychain-residual guards. Mixed into :class:`rota.providers.claude.credentials.store.CredentialStore`.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time

from rota.providers.claude.credentials.kinds import (
    _ACTIVE_READ_ATTEMPTS,
    _ACTIVE_READ_RETRY_DELAY,
    CLAUDE_CODE_KEYCHAIN_SERVICE,
    CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE,
    KEYCHAIN_RECHECK_COOLDOWN_S,
    ActiveCredentials,
    _active_oauth_keychain_services,
    _active_profile_is_default,
    _StoreHost,
    approved_form,
    looks_like_api_key,
)
from rota.providers.claude.paths import (
    get_claude_config_home,
    get_credentials_path,
    get_global_config_path,
)
from rota.providers.claude.snapshot import Platform
from rota.providers.errors import (
    CredentialWriteError,
)
from rota.system import keychain as macos_keychain
from rota.system.files import replace_with_retry


class ActiveStoreMixin:
    """Keychain routing plus reads/writes of Claude Code's active credential."""

    _host: _StoreHost

    def _kc_call(self, fn, *args):
        """Run a ``macos_keychain`` wrapper call, learning Keychain usability.

        A success (including ``get_password`` returning ``None`` for a missing
        item) marks the Keychain usable — but only flips the cache ``None -> True``,
        never ``False -> True``: once a call has failed this run we stay in file
        mode so one invocation can't split-brain between backends. A
        ``KeychainError`` / ``TimeoutExpired`` / ``OSError`` (binary missing) marks
        it unusable and re-raises so the caller can fall back. Only those three are
        caught — a programming error propagates.

        Do NOT route ``item_exists`` through here: it returns ``False`` for both
        "absent" and "failed", so a timeout would be misread as a usable Keychain.
        """
        try:
            result = fn(*args)
        except macos_keychain.KEYCHAIN_ERRORS:
            # A Keychain op FAILED. Recorded separately from the capability
            # cache because that cache is a routing decision others overwrite —
            # `_pin_file_mode` clears it deliberately — while this is an
            # observation, and an observation cannot be undone by a later
            # choice. See `_keychain_unreadable`.
            self._keychain_op_failed = True
            self._keychain_usable_cache = False
            # Monotonic so a wall-clock jump can't expire the cooldown early/late.
            self._keychain_disabled_until = time.monotonic() + KEYCHAIN_RECHECK_COOLDOWN_S
            raise
        # A SUCCESS is an observation too, and it is the newer one. Recording
        # only failures made `_keychain_op_failed` monotone, and the cooldown
        # re-probe that normally masks a stale one is zeroed by
        # `_pin_file_mode` — so one transient timeout became permanent for the
        # process the moment any later write fell back. Measured: a read times
        # out, the Keychain recovers and the cooldown lapses (verified
        # `unreadable is False`), then a write pins and it is True forever,
        # with `degraded=True`, "keychain unavailable" on every usage pass, and
        # `rota add claude` refused.
        #
        # Cleared unconditionally rather than only when the cache was None: the
        # cache is a ROUTING decision (which backend to use, deliberately
        # sticky), this is a FACT about whether the Keychain answers. A call
        # that just returned is proof it does.
        self._keychain_op_failed = False
        if self._keychain_usable_cache is None:
            self._keychain_usable_cache = True
        return result

    def _use_keychain(self) -> bool:
        """Whether credential ops should target the macOS Keychain right now.

        ``False`` off macOS. On macOS, ``True`` until a Keychain op fails, which
        drops to file mode. That failure records a re-probe deadline
        (``KEYCHAIN_RECHECK_COOLDOWN_S``): within one CLI invocation the deadline
        never passes, so a command can't split-brain between backends, but a
        long-running daemon re-probes once the cooldown elapses so a transient
        ``security`` timeout self-heals instead of sticking for the whole process.
        A pinned file mode with no deadline (0.0) stays sticky — see
        :meth:`_pin_file_mode` for why a write fallback must never re-probe.
        """
        if self._host.platform != Platform.MACOS:
            return False
        if (
            self._keychain_usable_cache is False
            and self._keychain_disabled_until
            and time.monotonic() >= self._keychain_disabled_until
        ):
            self._keychain_usable_cache = None  # cooldown elapsed → re-probe
            self._keychain_disabled_until = 0.0
        return self._keychain_usable_cache is not False

    def _pin_file_mode(self, *, residual_cleared: bool) -> None:
        """Pin file mode for the rest of the process — no Keychain re-probe.

        A read timeout is safe to recover from (re-probe on cooldown), but an
        active-credential *write* that falls back to the file is not: its
        best-effort delete of the old Keychain item may have failed, leaving a
        stale entry. Re-probing later could read that residual and show the wrong
        account, so once a write falls back we never re-probe onto a Keychain we
        could not verify-clear. Clears any re-probe deadline a prior read
        scheduled, which could otherwise still be pending.

        ``residual_cleared`` is the caller's OBSERVATION of that delete. True:
        nothing can shadow the file, so it genuinely is the authority, and the
        two failure flags are settled — whatever failed before cannot bear on a
        file nothing can shadow. False: a residual may survive, and that stays
        true however many unrelated Keychain items answer afterwards. Required,
        with no default — every call site has just run the delete, and a default
        is how an observation gets dropped in favour of a flag.

        A True verdict settles the PAST, not the future.
        """
        self._keychain_usable_cache = False
        self._keychain_disabled_until = 0.0
        self._file_mode_is_ours = True
        self._residual_verdict = residual_cleared
        if residual_cleared:
            # Settle what happened before; later failures are the flags'
            # question again. `_kc_call` re-arms the cooldown on any failure
            # with no pin check, and backup reads reach it without consulting
            # `_use_keychain`, so the active read IS reachable after a pin.
            # Measured: a stored True made a genuine later failure read
            # degraded=False and disarmed the capture guard.
            self._keychain_op_failed = False
            self._active_read_failed = False

    @property
    def _keychain_unreadable(self) -> bool:
        """The Keychain cannot be asked — so an empty read proves nothing.

        True only when a Keychain op FAILED. A file mode :meth:`_pin_file_mode`
        chose is excluded: nothing failed there, we wrote the credential to the
        file deliberately, and that file is the authority — an empty read means
        the slot really is empty.

        One predicate, because the two facts have been conflated once per site
        that spelled them out separately: every caller that means "unreadable"
        must ask here rather than read ``_keychain_usable_cache`` raw. The
        platform check belongs here for the same reason — off macOS there is no
        Keychain to be unreadable, and only every call path being macOS-gated
        keeps the cache at ``None`` there today.

        Asks through :meth:`_use_keychain` rather than the raw cache, because
        the cooldown re-probe lives there and the BACKUP read path never calls
        it: ``_read_account_credentials`` goes straight to ``_kc_read_backup``.
        Reading the flag raw made a single transient failure permanent for the
        process on exactly the paths that matter — a genuinely empty slot kept
        reporting "unreadable, do not re-add" (a dead end) and the consume gate
        kept deferring ``transient`` long after the Keychain answered again.
        A pinned file mode is unaffected: its deadline is 0.0, so
        ``_use_keychain`` never re-probes it.
        """
        if self._host.platform != Platform.MACOS:
            return False
        if self._use_keychain():  # may clear a lapsed cooldown
            return False
        # THE QUESTION IS WHETHER AN OP FAILED AND HAS NOT SINCE SUCCEEDED.
        #
        # It used to be `not self._file_mode_is_ours` — a pinned file mode read
        # as "nothing failed". On macOS that inverts the fact: the pin is
        # reachable ONLY THROUGH a Keychain op that just failed, since both
        # `_pin_file_mode` call sites are in the fallback branch of a write that
        # raised. Measured, identical world, one fallback write apart:
        #
        #     state A   degraded=True   sentinel='keychain unavailable'
        #     state B   degraded=False  sentinel='no credentials'
        #
        # `degraded=False` disarms `_refuse_degraded_capture`, and the sentinel
        # sends the user to re-add a slot whose backup is alive but unread. The
        # pin's own best-effort `_delete_active_keychain_entry()` failed too, so
        # a residual survives and Claude Code reads Keychain-first: our file is
        # the superseded generation, POSTed with the guard off.
        #
        # `_file_mode_is_ours` is NOT part of the answer any more, and saying so
        # matters: on macOS it is True only where `_keychain_op_failed` is also
        # True (measured across every production route to the pin — the OAuth
        # write fallback and the managed-key write fallback, with and without a
        # prior read failure), so `or not self._file_mode_is_ours` was a
        # disjunct that could never fire. Dropping it changes no test. It stays
        # in `_read_active_credentials`, where it answers its own question —
        # WHY we are in file mode — for the deliberate non-macOS and API-key
        # paths where nothing failed and the file really is the authority.
        return self._keychain_op_failed

    def _read_credentials(self) -> str | None:
        """Read Claude Code's active credential — OAuth *or* managed API key (value).

        Thin wrapper over :meth:`_read_active_credentials` preserving the historic
        ``str | None`` contract the switch paths rely on: credential string if
        found, ``""`` if not found, ``None`` on a file read error.
        """
        return self._read_active_credentials().value

    def _read_active_oauth_keychain(self) -> tuple[str | None, bool]:
        """Read the active profile's OAuth Keychain item(s).

        Reads the item(s) :func:`_active_oauth_keychain_services` resolves for
        the current environment, in order, stopping at the first hit. Only the
        explicit-``CLAUDE_CONFIG_DIR``-names-the-default-profile case yields
        more than one; see that function for why.

        Returns ``(value, failed)`` exactly as before: ``value`` is the
        credential string, or ``None`` when every item was absent (rc-44) or the
        Keychain was unreadable. ``failed`` is True only for unreadable.

        An unreadable Keychain stops the walk. It is a property of the Keychain,
        not of the item, so a second service name cannot fare better — and
        ``_kc_call`` has already flipped routing to file mode by then.
        """
        for service in _active_oauth_keychain_services():
            value, failed = self._read_one_oauth_keychain(service)
            if value:
                return value, False
            if failed:
                return None, True
        return None, False

    def _read_one_oauth_keychain(self, service: str) -> tuple[str | None, bool]:
        """Read one OAuth Keychain item with a bounded retry.

        Returns ``(value, failed)``. ``value`` is the credential string, or
        ``None`` when the item is absent (rc-44) or unreadable. ``failed`` is True
        only when *every* attempt raised a KeychainError (locked / denied /
        timeout); a genuinely absent item (rc-44, returned as ``None`` without
        raising) reports ``failed=False`` and is not retried. The retry rides out
        a transient lock/contention — it does not paper over an internal race.
        """
        last_error: Exception | None = None
        for attempt in range(_ACTIVE_READ_ATTEMPTS):
            try:
                value = self._kc_call(
                    macos_keychain.get_password,
                    service,
                    macos_keychain.keychain_account_name(),
                )
                return value, False
            except macos_keychain.KEYCHAIN_ERRORS as e:
                last_error = e
                if attempt + 1 < _ACTIVE_READ_ATTEMPTS:
                    time.sleep(_ACTIVE_READ_RETRY_DELAY)
        # Every attempt failed: _kc_call has flipped routing to file mode.
        self._host._logger.warning(
            f"Keychain read failed after {_ACTIVE_READ_ATTEMPTS} attempt(s), trying file: {last_error}"
        )
        return None, True

    def _read_active_credentials(self) -> ActiveCredentials:
        """Read Claude Code's active credential, classifying the outcome.

        Tries the OAuth credential first (Keychain "Claude Code-credentials" on
        macOS when usable — with a bounded retry to ride out a transient
        lock/contention — then the plaintext ``~/.claude/.credentials.json`` Claude
        Code also falls back to), and only then the managed-key locations (macOS
        Keychain "Claude Code", then ``~/.claude.json`` ``primaryApiKey``). Trying
        OAuth fully first means a macOS OAuth login that only has a file fallback
        (Keychain empty) is never misread as an API key. A returned managed key is a
        raw ``sk-ant-api…`` string — callers distinguish it via ``looks_like_api_key``.
        Non-mutating.

        Reports ``keychain_unavailable`` when the OAuth Keychain read failed and
        nothing else covered it, so the display layer can say "keychain unavailable"
        rather than "no credentials" for a merely-unreadable slot — which would
        otherwise nudge the user into an unnecessary re-login.
        """
        keychain_failed = False
        # 1. OAuth Keychain (macOS, when usable), with a bounded retry.
        #
        # READ THE ITEM FOR *THIS* PROFILE, NOT THE FIXED NAME.
        # CLAUDE_CODE_KEYCHAIN_SERVICE is a fixed name, but Claude Code stores
        # only the DEFAULT profile's credential under it: with CLAUDE_CONFIG_DIR
        # set it scopes the item to that config dir under a hashed service name.
        # Reading the fixed name from a custom profile therefore returns a
        # credential belonging to a different account, while the identity read
        # one layer up (paths.get_claude_config_home, which does honor
        # CLAUDE_CONFIG_DIR) reports the custom profile's. Pairing an identity
        # with another account's token is silent, and every consumer of this
        # read inherits it.
        #
        # REDIRECTED, NOT SKIPPED. Skipping the keychain under a custom profile
        # would leave macOS mostly blind: claude writes rotations keychain-only
        # there, so the step-2 plaintext file frequently does not exist at all
        # and a logged-in profile would render as "no credentials" — trading a
        # wrong answer for a missing one. The hashed name is not a guess in this
        # codebase either: session.keychain_service_name codifies claude's
        # derivation (pinned against its source) and the delete, session-read
        # and capture paths already depend on it.
        if self._use_keychain():
            val, keychain_failed = self._read_active_oauth_keychain()
            # THIS read's own verdict, kept so a later success on some OTHER
            # item cannot erase it. Sticky until this read succeeds again,
            # which is what makes it self-heal without being erasable.
            self._active_read_failed = keychain_failed
            if val:
                return ActiveCredentials(val, False)
        elif self._residual_verdict is False or (self._active_read_failed or self._keychain_unreadable):
            # Keychain already known unusable this process: if nothing is found
            # below, that absence is "keychain unavailable", not an empty slot.
            # An UNVERIFIED clear says so on its own — no later success on some
            # other item speaks for this one. A verified clear does not appear
            # here at all: it settled the flags at the pin, so anything they
            # say now happened AFTER it.
            keychain_failed = True

        # 2. OAuth plaintext file (Claude Code's own fallback; every platform).
        # After a FAILED keychain read this file may hold a stale generation
        # (CC writes rotations keychain-only on macOS) — the flag travels as
        # ``degraded`` so consume paths refuse these bytes.
        cred_file = get_credentials_path()
        if cred_file.exists():
            try:
                text = cred_file.read_text(encoding="utf-8")
            except Exception as e:
                self._host._logger.error(f"Failed to read credentials file: {e}")
                # `keychain_unavailable` is NOT False here. Keychain denied AND
                # the fallback file unreadable is the most unreadable state
                # there is; hardcoding False made it render as "no credentials"
                # and sent the user to a re-login that cannot help.
                return ActiveCredentials(None, keychain_failed, keychain_failed)
            if text.strip():
                return ActiveCredentials(text, False, keychain_failed)

        # 3. Managed API key (Keychain "Claude Code" on macOS, then primaryApiKey).
        key = self._read_managed_key()
        if key:
            return ActiveCredentials(key, False, keychain_failed)
        # Nothing anywhere. Flag a failed-and-uncovered OAuth Keychain read so the
        # UI distinguishes it from a real empty slot.
        return ActiveCredentials("", keychain_failed, keychain_failed)

    def _read_managed_key(self) -> str:
        """Read the active managed API key, or "" when absent. Non-mutating.

        macOS Keychain "Claude Code" (when usable) first, then ``~/.claude.json``
        ``primaryApiKey`` — mirroring Claude Code's
        ``getApiKeyFromConfigOrMacOSKeychain``.

        The Keychain half is default-profile-only. Unlike the OAuth item above
        this one is gated rather than redirected, because there is no codified
        derivation to redirect it *to*: ``session.keychain_service_name`` covers
        the credentials item, and claude's managed-key service name under a
        custom profile is not pinned anywhere in this repo. Guessing it is the
        thing the OAuth half can avoid and this half cannot.

        Gating matches what capture already does.
        ``_read_capture_credentials`` ends on "only this profile's own
        ``primaryApiKey`` — never the unsuffixed 'Claude Code' Keychain item,
        which belongs to the default profile and would answer for a login that
        is not the one being added". Same item, same conclusion; this makes the
        read side agree with the capture side instead of contradicting it.

        ``primaryApiKey`` below is read from the active profile's own config and
        stays, so a custom profile with a managed key is still found.
        """
        if _active_profile_is_default() and self._use_keychain():
            try:
                val = self._kc_call(
                    macos_keychain.get_password,
                    CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE,
                    macos_keychain.keychain_account_name(),
                )
            except macos_keychain.KEYCHAIN_ERRORS as e:
                self._host._logger.warning(f"Managed-key Keychain read failed: {e}")
                val = None
            if val:
                return val
        cfg = self._read_global_config()
        if cfg:
            key = cfg.get("primaryApiKey")
            if isinstance(key, str) and key:
                return key
        return ""

    def _read_global_config(self) -> dict | None:
        """Read and parse ``~/.claude.json``, or None when absent/unreadable."""
        path = get_global_config_path()
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            self._host._logger.warning(f"Failed to read global config: {e}")
            return None
        return data if isinstance(data, dict) else None

    def _update_global_config(self, mutator) -> None:
        """Atomically apply ``mutator(dict)`` to ``~/.claude.json``, key-scoped.

        Reads the current config, lets ``mutator`` change only the keys it owns
        (``primaryApiKey`` / ``customApiKeyResponses``), and writes it back
        atomically — preserving every other key (``oauthAccount``, projects,
        settings). 0o600 mirrors the switcher's ``_write_json``.
        """
        path = get_global_config_path()
        try:
            data = self._read_global_config()
        except Exception as e:  # pragma: no cover - defensive
            raise CredentialWriteError(f"Failed to read global config for update: {e}")
        if data is None and path.exists():
            # UNREADABLE, not absent — the same distinction `_clear_managed_key`
            # makes, on the file carrying the user's whole Claude Code state.
            # `or {}` collapsed the two and the atomic replace then wrote that
            # `{}` over a file it had never read. Measured against a torn config
            # (valid prefix, truncated tail — what a crash mid-write leaves):
            # `oauthAccount`, `projects` and `mcpServers` were gone.
            # An ABSENT config has nothing to preserve and is a genuine start.
            raise CredentialWriteError(
                f"{path} exists but could not be read — refusing to overwrite "
                "it. Move or repair the file, then retry."
            )
        data = data or {}
        mutator(data)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            os.write(fd, json.dumps(data, indent=2).encode("utf-8"))
            os.close(fd)
            fd = -1
            replace_with_retry(tmp_path, str(path))
            if sys.platform != "win32":
                os.chmod(str(path), 0o600)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _write_active_credentials_file(self, credentials: str) -> None:
        """Atomically write Claude Code's plaintext active-credentials file."""
        cred_dir = get_claude_config_home()
        cred_dir.mkdir(parents=True, exist_ok=True)
        cred_file = cred_dir / ".credentials.json"
        import tempfile

        fd, tmp_path = tempfile.mkstemp(dir=str(cred_dir), suffix=".tmp")
        try:
            os.write(fd, credentials.encode("utf-8"))
            os.close(fd)
            fd = -1
            replace_with_retry(tmp_path, str(cred_file))
            if sys.platform != "win32":
                os.chmod(str(cred_file), 0o600)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _delete_active_keychain_entry(self) -> bool:
        """Best-effort removal of the active-credential Keychain item (macOS only).

        Claude Code reads the Keychain before the plaintext file, so once we fall
        back to the file we must clear any stale Keychain entry or Claude Code would
        resurrect it (#30337). Best-effort: when the Keychain is down the delete
        can't run, which is the documented recovery residual.

        Returns whether no active item can shadow the file. ``delete_password``
        returns only on rc 0 or rc 44 (already absent) and raises otherwise, so
        a return is proof — which is the fact ``_pin_file_mode`` needs and used
        to discard. Off macOS there is no Keychain item, hence ``True``.
        """
        if self._host.platform != Platform.MACOS:
            return True
        try:
            macos_keychain.delete_password(
                CLAUDE_CODE_KEYCHAIN_SERVICE, macos_keychain.keychain_account_name()
            )
        except Exception:
            return False  # best-effort; a down Keychain can't be cleaned now
        return True

    def _write_credentials(self, credentials: str) -> None:
        """Write Claude Code's active credential, enforcing a single auth axis.

        Detects the kind from the payload (raw ``sk-ant-api…`` key vs OAuth JSON) and
        mirrors Claude Code's own ``saveApiKey``/``removeApiKey``: activating one axis
        clears the other so a stale credential can't shadow the switch.

        - **OAuth** → write the OAuth credential (see ``_write_oauth_credentials``),
          then clear any managed key (Keychain "Claude Code" + ``primaryApiKey``;
          ``approved`` left intact, as ``removeApiKey`` does).
        - **API key** → record ``key[-20:]`` in ``approved`` and store the key (macOS
          Keychain "Claude Code" when usable, else ``~/.claude.json`` ``primaryApiKey``),
          then clear the OAuth credential (Keychain item + ``.credentials.json``).

        Raises:
            CredentialWriteError: If writing credentials fails.
        """
        if looks_like_api_key(credentials):
            self._write_managed_credentials(credentials.strip())
        else:
            self._write_oauth_credentials(credentials)
            self._clear_managed_key()

    def _write_managed_credentials(self, api_key: str) -> None:
        """Activate a managed API key, then clear OAuth (mutual exclusion).

        Always records ``key[-20:]`` in ``customApiKeyResponses.approved`` (Claude
        Code does this on every platform, even on Keychain success — otherwise it
        re-prompts to approve the key). Stores the key in the macOS Keychain when
        usable, else ``~/.claude.json`` ``primaryApiKey`` (matching ``saveApiKey``'s
        keychain-then-config fallback). Finally clears the OAuth credential.

        Raises:
            CredentialWriteError: If persisting the key fails.
        """
        wrote_to_keychain = False
        if self._use_keychain():
            try:
                self._kc_call(
                    macos_keychain.set_password,
                    CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE,
                    macos_keychain.keychain_account_name(),
                    api_key,
                )
            except macos_keychain.KEYCHAIN_ERRORS as e:
                # _kc_call flipped routing to file mode; fall back to config below.
                self._host._logger.warning(f"Managed-key Keychain write failed, falling back to config: {e}")
            else:
                wrote_to_keychain = True

        approved = approved_form(api_key)

        def _mutate(cfg: dict) -> None:
            responses = cfg.get("customApiKeyResponses")
            if not isinstance(responses, dict):
                responses = {}
            approved_list = responses.get("approved")
            if not isinstance(approved_list, list):
                approved_list = []
            if approved not in approved_list:
                approved_list.append(approved)
            responses["approved"] = approved_list
            responses.setdefault("rejected", [])
            cfg["customApiKeyResponses"] = responses
            if wrote_to_keychain:
                # Keychain holds the key; keep it out of plaintext config.
                cfg.pop("primaryApiKey", None)
            else:
                cfg["primaryApiKey"] = api_key

        try:
            self._update_global_config(_mutate)
        except CredentialWriteError:
            raise
        except Exception as e:
            raise CredentialWriteError(f"Failed to write managed API key: {e}")

        # Mutual exclusion: drop the OAuth credential so it can't shadow the key.
        self._clear_oauth_credential()
        if self._host.platform == Platform.MACOS and not wrote_to_keychain:
            # Same stale-Keychain resurrection guard as the OAuth path: the key
            # fell back to plaintext ``primaryApiKey`` while a stale "Claude Code"
            # Keychain item may remain, and managed-key reads check the Keychain
            # before ``primaryApiKey``. Pin file mode so a cooldown re-probe can't
            # read that residual over the fresh fallback value.
            #
            # ``residual_cleared=False``: the item that would shadow here is the
            # MANAGED one, and nothing deleted it — ``_clear_oauth_credential``
            # above removes the OAuth item, a different service. Unverified, so
            # the conservative verdict is the true one.
            self._pin_file_mode(residual_cleared=False)
        self._last_active_credentials_backend = "keychain" if wrote_to_keychain else "file"

    def _clear_managed_key(self) -> None:
        """Clear any active managed API key (Claude Code ``removeApiKey`` semantics).

        Deletes the macOS Keychain "Claude Code" item (best-effort) and drops
        ``primaryApiKey`` from ``~/.claude.json``. Leaves
        ``customApiKeyResponses.approved`` untouched — ``removeApiKey`` doesn't clear
        it either, and removing it would force recovering ``key[-20:]`` from the
        Keychain for no benefit. A no-op (no config rewrite) when no key is present.

        I-2 (round 9): ``_read_global_config`` collapses ABSENT and UNREADABLE
        into the same ``None`` — without the distinction below, an unreadable
        config (permissions, mid-unmount) reads exactly like a genuinely
        keyless profile, so the clear is silently skipped. Best-effort stays
        best-effort here (never raises — the write path this feeds must not
        block on a transient read glitch), but a distinguishing warning
        matters: a stale ``primaryApiKey`` surviving alongside a freshly
        activated OAuth credential is a live cross-account key that bills
        per token while it lies, and a caller/log reader must be able to
        tell "nothing to clear" from "could not check".
        """
        if self._host.platform == Platform.MACOS:
            try:
                macos_keychain.delete_password(
                    CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE,
                    macos_keychain.keychain_account_name(),
                )
            except Exception:
                pass  # best-effort; a down Keychain can't be cleaned now
        cfg = self._read_global_config()
        if cfg is None and get_global_config_path().exists():
            self._host._logger.warning(
                "Could not clear primaryApiKey: the global config exists "
                "but could not be read (unreadable, not absent) — leaving "
                "it in place rather than overwriting it unread"
            )
            return
        if cfg is not None and cfg.get("primaryApiKey") is not None:

            def _drop(c: dict) -> None:
                c.pop("primaryApiKey", None)

            try:
                self._update_global_config(_drop)
            except Exception as e:
                self._host._logger.warning(f"Failed to clear primaryApiKey: {e}")

    def _clear_oauth_credential(self) -> None:
        """Clear the active OAuth credential — Keychain item and plaintext file.

        Best-effort: a down Keychain or missing file is fine. Removing
        ``.credentials.json`` stops Claude Code from falling back to a stale OAuth
        login over the just-activated API key.
        """
        self._delete_active_keychain_entry()
        cred_file = get_credentials_path()
        try:
            if cred_file.exists():
                cred_file.unlink()
        except OSError as e:
            self._host._logger.warning(f"Failed to remove credentials file: {e}")

    def _write_oauth_credentials(self, credentials: str) -> None:
        """Write Claude Code's active OAuth credentials.

        macOS writes the Keychain when usable (recording backend ``"keychain"``). On
        a successful Keychain write it then **rewrites an already-present**
        ``.credentials.json`` with the same fresh creds — never *creating* one when
        absent, never *deleting* one. This bumps the file's mtime so a running Claude
        Code session's disk-mtime cache invalidation fires and it hot-reloads the new
        account instead of serving its memoized token until restart (#86); it also
        keeps the file consistent for the container ``~/.claude`` sharing consumer
        (#1414) rather than stranding it on stale content. Keychain-only users keep
        their fileless posture — their absent-file path already hot-reloads via the
        ~30s Keychain TTL — and never gain a plaintext credential on disk. If the
        Keychain write fails — or the Keychain is already known unusable — it writes
        the plaintext file and best-effort clears any stale Keychain entry (#30337),
        recording backend ``"file"``. Linux/WSL/Windows always write the file.

        Raises:
            CredentialWriteError: If writing credentials fails.
        """
        if self._use_keychain():
            try:
                self._kc_call(
                    macos_keychain.set_password,
                    CLAUDE_CODE_KEYCHAIN_SERVICE,
                    macos_keychain.keychain_account_name(),
                    credentials,
                )
            except macos_keychain.KEYCHAIN_ERRORS as e:
                # _kc_call flipped routing to file mode; fall through to the file.
                # (A programming error is NOT caught here — it propagates.)
                self._host._logger.warning(f"Keychain write failed, falling back to file: {e}")
            else:
                # Keychain (primary) now holds the fresh credential. Bump an
                # already-present shadow file's mtime so running sessions hot-reload
                # (#86); best-effort, never creates one — see the helper.
                self._refresh_stale_credentials_file(credentials)
                self._last_active_credentials_backend = "keychain"
                return

        # File mode: non-macOS, macOS Keychain known unusable, or a Keychain write
        # that just failed. Write the plaintext file and (macOS) best-effort clear
        # any stale Keychain entry so Claude Code's keychain-first read can't shadow
        # it (#30337).
        try:
            self._write_active_credentials_file(credentials)
        except Exception as e:
            raise CredentialWriteError(f"Failed to write credentials: {e}")
        cleared = self._delete_active_keychain_entry()
        if self._host.platform == Platform.MACOS:
            # The delete above is best-effort; a stale Keychain item may remain.
            # Pin file mode so a later read-timeout cooldown can't re-probe onto
            # that residual and resurrect the wrong account (see _pin_file_mode).
            # Its outcome is also the answer to whether the file is now the
            # authority, so hand it over rather than re-deriving it from flags.
            self._pin_file_mode(residual_cleared=cleared)
        self._last_active_credentials_backend = "file"

    def _refresh_stale_credentials_file(self, credentials: str) -> None:
        """Bump an already-present ``.credentials.json``'s mtime after a Keychain write.

        Rewrite-when-present / never-create (#86). Claude Code invalidates its
        memoized OAuth token only when this file's mtime changes or the file is
        absent; a Keychain-only switch leaves a *stale* file's mtime frozen, so a
        running session serves the old token until restart. Rewriting the existing
        file with the same fresh creds bumps the mtime (atomic ``os.replace``, so it
        bumps even when the content is unchanged) and keeps a file-reading consumer
        (#1414 shared ``~/.claude``) consistent. We never *create* the file when
        absent — Keychain-only users keep their fileless posture and their absent-file
        (~30s Keychain-TTL) path already hot-reloads.

        Best-effort: the Keychain write is authoritative on macOS and already
        succeeded, so a failure here must not fail the switch — it only means a
        running session may lag until restart.
        """
        cred_file = get_credentials_path()
        if not cred_file.exists():
            return
        try:
            self._write_active_credentials_file(credentials)
        except Exception as e:
            self._host._logger.warning(
                f"Could not refresh .credentials.json after Keychain write ({e}); "
                "a running session may not hot-reload until restart"
            )
