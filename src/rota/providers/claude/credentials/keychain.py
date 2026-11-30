# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Keychain routing shared by every half of ``CredentialStore``.

Holds the per-process Keychain capability learning: ``_kc_call`` (run a
``macos_keychain`` call and learn usability from it), ``_use_keychain`` (where
ops are routed right now, with the cooldown re-probe), ``_pin_file_mode`` (a
write fallback pins file mode) and ``_keychain_unreadable`` (whether an op
failed and has not since succeeded). Both the active store and the per-account
backups route through these, so they live in their own mixin rather than in
either half. Mixed into :class:`rota.providers.claude.credentials.store.CredentialStore`.
"""

from __future__ import annotations

import time

from rota.providers.claude.credentials.kinds import (
    KEYCHAIN_RECHECK_COOLDOWN_S,
    _StoreHost,
)
from rota.providers.claude.snapshot import Platform
from rota.system import keychain as macos_keychain


class KeychainRoutingMixin:
    """Per-process Keychain capability cache and the routing decisions built on it."""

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
