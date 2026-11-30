# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Credential storage layer for rota's Claude Code accounts.

Owns *where* credentials live and *how* they are read/written — the macOS
Keychain-vs-file routing, per-process capability detection and sticky fallback,
and the ``.enc``-wins backup reconciliation. Split out of ``switcher.py`` so the
switcher reads as account orchestration again.

This module assembles :class:`CredentialStore` (constructor and state) from
four mixins and re-exports the shared constants and helpers:

- :mod:`rota.providers.claude.credentials.kinds` — service names, retry/cooldown knobs,
  :class:`ActiveCredentials`, payload classification, ``_StoreHost``.
- :mod:`rota.providers.claude.credentials.keychain` — Keychain routing shared by every half
  (``_kc_call``, ``_use_keychain``, ``_pin_file_mode``, ``_keychain_unreadable``).
- :mod:`rota.providers.claude.credentials.active` — Claude Code's active credential (OAuth and
  managed API key), ``~/.claude.json`` updates.
- :mod:`rota.providers.claude.credentials.backups` — per-account ``.enc`` / Keychain backups,
  reconciliation and the retained ``.prev`` copy.
- :mod:`rota.providers.claude.credentials.stash` — unclaimed-credential safety copies.
- :mod:`rota.providers.claude.credentials.encfile` — the atomic base64 file write that backups and
  the stash share.

``CredentialStore`` is a leaf collaborator: it imports only the OS-primitive and
path helpers (``macos_keychain``, ``paths``) and never imports ``switcher``. It
reads its live configuration (``platform``, ``_logger``, ``credentials_dir``)
from a host *view* — a small data-only window onto the switcher that constructs
it — and must never call a switcher *method* through that host, or storage and
orchestration would re-couple. The store owns only its two pieces of state:
``_keychain_usable_cache`` (sticky, process-local) and
``_last_active_credentials_backend`` (for the post-switch follow-up message).
"""

from __future__ import annotations

from rota.providers.claude.credentials.active import ActiveStoreMixin

# Re-exported: the store's public surface stays importable from here.
from rota.providers.claude.credentials.backups import AccountBackupMixin
from rota.providers.claude.credentials.keychain import KeychainRoutingMixin
from rota.providers.claude.credentials.kinds import (  # noqa: F401
    _ACTIVE_READ_ATTEMPTS,
    _ACTIVE_READ_RETRY_DELAY,
    ACCOUNT_CREDENTIAL_KEYS,
    CLAUDE_CODE_KEYCHAIN_SERVICE,
    CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE,
    KEYCHAIN_RECHECK_COOLDOWN_S,
    SECURITY_SERVICE,
    SHARED_CREDENTIAL_KEYS,
    ActiveCredentials,
    _active_oauth_keychain_services,
    _active_profile_is_default,
    _credential_object,
    _logger,
    _StoreHost,
    approved_form,
    looks_like_api_key,
    merge_shared_credential_fields,
    shared_credential_fields,
)
from rota.providers.claude.credentials.stash import UnclaimedStashMixin


class CredentialStore(KeychainRoutingMixin, ActiveStoreMixin, AccountBackupMixin, UnclaimedStashMixin):
    """Owns the active and per-account backup credential stores.

    One store per switcher: the capability cache is per-process, learned from real
    ``security`` calls, and a fresh process re-evaluates from scratch.
    """

    def __init__(self, host: _StoreHost):
        self._host = host
        # macOS Keychain usability, learned per-process from real `security`
        # calls (see _kc_call / _use_keychain). None = not yet probed; True/False
        # once an op has run. _last_active_credentials_backend records where the
        # most recent active-credential write landed ("keychain" | "file"), for the
        # post-switch follow-up message.
        self._keychain_usable_cache: bool | None = None
        # When file mode was entered by a real failure, the epoch after which to
        # re-probe the Keychain (see KEYCHAIN_RECHECK_COOLDOWN_S). 0.0 = no
        # pending re-probe (never failed, or forced to file mode deliberately).
        self._keychain_disabled_until: float = 0.0
        # Whether file mode was CHOSEN by us (a write fell back and we
        # deleted the Keychain item) rather than forced by a failed read. Both
        # stick, but only the failure means the file may be behind Claude
        # Code's own writes — see _read_active_credentials.
        self._file_mode_is_ours: bool = False
        # Whether any Keychain op has actually FAILED this process. Distinct
        # from _keychain_usable_cache, which is where ops should be ROUTED and
        # which _pin_file_mode sets deliberately: a routing choice must not
        # erase an observation. See _keychain_unreadable.
        self._keychain_op_failed: bool = False
        # Set by the ACTIVE OAuth read when THAT read could not reach the
        # Keychain. Per-item, not per-process: `_kc_call` clears
        # `_keychain_op_failed` on any success, and a backup read for an idle
        # slot goes straight through it — so one readable backup erased the
        # verdict recorded when the active read failed, and `degraded` flipped
        # False while the plaintext file still held the superseded generation.
        # "The Keychain answers" and "this active read succeeded" are different
        # facts; `degraded` needs the second.
        self._active_read_failed: bool = False
        # What _pin_file_mode OBSERVED about the residual active Keychain item.
        # None: never pinned. True: the delete returned, so nothing can shadow
        # the file. False: the delete could not run, so the file may be the
        # superseded generation. A fact about THIS item, which is why neither
        # flag above can stand in for it.
        self._residual_verdict: bool | None = None
        self._last_active_credentials_backend: str | None = None
