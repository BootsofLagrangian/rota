# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Constants, outcome types and payload classification for the credential store.

Everything here is store-independent: the Keychain service names (including
the per-config-dir hashed name, :func:`keychain_service_name`), the bounded
retry and cooldown knobs, :class:`ActiveCredentials`, the API-key vs OAuth
classifiers, the machine-shared vs account-scoped field split, the
``customApiKeyResponses`` approved form, active-profile resolution of the OAuth
Keychain service, and the ``_StoreHost`` view protocol ``CredentialStore``
reads from its owner. Re-exported by :mod:`rota.providers.claude.credentials.store`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import unicodedata
from pathlib import Path
from typing import NamedTuple, Protocol

from rota.providers.claude.paths import (
    get_claude_config_home,
    get_default_claude_config_home,
)
from rota.providers.claude.snapshot import Platform
from rota.system.profiles import getenv

_logger = logging.getLogger("rota.cc")


def keychain_service_name(config_dir: Path | str) -> str:
    """Keychain service name Claude Code derives for this config dir.

    Claude hashes the raw ``CLAUDE_CONFIG_DIR`` env var value, NFC-normalized
    and unresolved (claude src ``envUtils.ts``/``macOsKeychainHelpers.ts``).
    Hash exactly the string we export — never a resolved/realpath variant.
    Accepts a ``str`` so a caller holding the raw env value can hash it without
    a ``Path`` round-trip, which would drop a trailing slash or ``./``.
    """
    normalized = unicodedata.normalize("NFC", str(config_dir))
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
    return f"Claude Code-credentials-{digest}"


def _active_profile_is_default() -> bool:
    """Whether the active config home is the default profile's.

    ``CLAUDE_CONFIG_DIR`` pointed at the default profile is still the default
    profile, so this keys on where the path resolves rather than on the
    variable being set. Resolution also collapses symlinks, which is how a
    profile reached through one shows up as itself.

    Unresolvable paths answer False: treating an unknown profile as the default
    is what licenses reading another account's credential, and that is the
    failure this guards.
    """
    try:
        return get_claude_config_home().resolve() == get_default_claude_config_home().resolve()
    except Exception:
        return False


def _active_oauth_keychain_services() -> list[str]:
    """Keychain services holding the OAuth credential for the active environment.

    Resolved exactly the way :meth:`ClaudeAccountSwitcher._read_capture_credentials`
    resolves it, so the active read and the capture read agree about which
    profile's store they are looking at. Claude (2.1.220
    ``getMacOsKeychainStorageServiceName``) sources secure storage from
    ``CLAUDE_SECURESTORAGE_CONFIG_DIR`` when that is *defined*, else
    ``CLAUDE_CONFIG_DIR``; defined-but-empty selects the *default* secure store,
    whose item is the unsuffixed one.

    Returned in try-order rather than as a single name for one case: an explicit
    ``CLAUDE_CONFIG_DIR`` naming the default profile. Claude hashes the exported
    string, so it would write a *suffixed* item there, but a user who has always
    used the default profile may only have the unsuffixed one. Capture handles
    that with the same fallback (``_same_directory`` → ``_read_credentials``).
    A defined ``CLAUDE_SECURESTORAGE_CONFIG_DIR`` gets no fallback: it names the
    only store claude will read for this environment, so a miss means claude
    sees a logged-out profile and reaching into another store would report a
    credential claude is not using.
    """
    secure_env = getenv("CLAUDE_SECURESTORAGE_CONFIG_DIR")
    if secure_env is not None:
        if not secure_env:
            return [CLAUDE_CODE_KEYCHAIN_SERVICE]
        return [keychain_service_name(secure_env)]

    config_dir = getenv("CLAUDE_CONFIG_DIR")
    if not config_dir:
        return [CLAUDE_CODE_KEYCHAIN_SERVICE]

    services = [keychain_service_name(config_dir)]
    if _active_profile_is_default():
        services.append(CLAUDE_CODE_KEYCHAIN_SERVICE)
    return services


# Service name for per-account backup credentials now managed via the ``security``
# CLI on macOS. Deliberately distinct from KEYRING_SERVICE so old keyring items and
# new security items coexist during migration (safe write → verify → delete).
SECURITY_SERVICE = "rota"

# Service name of Claude Code's *active* OAuth credential in the macOS Keychain
# (read by Claude Code itself; we read/write it when switching accounts).
CLAUDE_CODE_KEYCHAIN_SERVICE = "Claude Code-credentials"

# Service name of Claude Code's *active* managed API key (``/login`` with an
# ``sk-ant-api…`` key) in the macOS Keychain. Distinct from the OAuth service above
# (no ``-credentials`` suffix); Claude Code resolves it on a separate auth axis
# (``getApiKeyFromConfigOrMacOSKeychain``). On non-macOS the managed key instead
# lives in ``~/.claude.json`` as ``primaryApiKey`` (see below).
CLAUDE_CODE_MANAGED_KEYCHAIN_SERVICE = "Claude Code"

# Bounded retry for the active OAuth-credential Keychain read. A locked/contended
# login Keychain can fail a single `security` call transiently — e.g. just after
# wake while the keychain is still settling, or under contention with Claude Code's
# own statusline polling the same item — and a second attempt a moment later
# usually succeeds. This is an I/O backoff between retries of an external CLI, NOT
# a sleep papering over an internal race.
_ACTIVE_READ_ATTEMPTS = 2
_ACTIVE_READ_RETRY_DELAY = 0.3  # seconds between attempts

# After a Keychain failure the store drops to file mode so one CLI invocation
# can't split-brain between backends. A long-running daemon (menu bar / TUI)
# instead re-probes this long after the last failure: far longer than any CLI
# command runs (so the guarantee holds — a sub-second command never re-probes),
# short enough that a transient `security` timeout self-heals within a minute
# instead of disabling the Keychain for the whole process lifetime.
KEYCHAIN_RECHECK_COOLDOWN_S = 60.0


class ActiveCredentials(NamedTuple):
    """Outcome of reading Claude Code's active credential.

    ``value`` is the credential string (OAuth JSON or a raw managed key), ``""``
    when none exists in any backend, or ``None`` on a plaintext-file read error.
    ``keychain_unavailable`` is True only when the macOS OAuth Keychain read failed
    (locked / denied / timeout) and nothing else covered it — letting callers
    distinguish a transiently unreadable Keychain from a genuinely empty slot,
    instead of collapsing both into a misleading "no credentials".
    ``degraded`` is True whenever the OAuth Keychain read failed, even when a
    fallback covered it: the bytes served may then be a stale generation (on
    macOS Claude Code rotates keychain-only, so the plaintext file can lag).
    A degraded credential may be adopted or served, but its refresh token
    must never be consumed — POSTing a superseded one-time rt yields
    invalid_grant and a false dead-token strike on a live account.
    """

    value: str | None
    keychain_unavailable: bool
    degraded: bool = False


def looks_like_api_key(credentials: str | None) -> bool:
    """Whether a stored active credential is a raw managed API key vs OAuth JSON.

    Strict on purpose: a managed key is a bare ``sk-ant-api…`` string, while every
    OAuth/setup-token credential is a JSON object (``{"claudeAiOauth": …}``). Requiring
    the ``sk-ant-api`` prefix (and that it isn't JSON) keeps a raw/garbled
    ``sk-ant-oat…`` setup token from ever being misclassified as an API key.
    """
    if not credentials:
        return False
    text = credentials.strip()
    return text.startswith("sk-ant-api") and not text.startswith("{")


def _credential_object(credentials: str | None) -> dict | None:
    """Parse a JSON credential object, excluding managed API keys."""
    if not credentials or looks_like_api_key(credentials):
        return None
    try:
        data = json.loads(credentials)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


# The credential object's siblings of claudeAiOauth are not uniformly owned:
# these keys hold machine-shared OAuth integrations that rotate independently
# of any account slot, so on activation the live copy is authoritative.
# Everything else — known (trustedDeviceToken is enrolled per-account and
# re-enrolled on every login) or unknown — stays with the target slot: a
# stale restore of an unlisted shared field merely re-prompts for auth,
# while carrying a live account-bound field across a switch would present
# one account's credential under another.
SHARED_CREDENTIAL_KEYS = frozenset(
    {
        "mcpOAuth",
        "mcpOAuthClientConfig",
        "mcpXaaIdp",
        "mcpXaaIdpConfig",
        "pluginSecrets",
    }
)

# Account-scoped siblings rota knows about, named so the unrecognized-key
# probe below doesn't flag them: claudeAiOauth is the login itself,
# trustedDeviceToken is enrolled per (device, account) at /login.
ACCOUNT_CREDENTIAL_KEYS = frozenset(
    {
        "claudeAiOauth",
        "trustedDeviceToken",
    }
)


def shared_credential_fields(credentials: str | None) -> dict | None:
    """Return the machine-shared fields of a Claude OAuth credential object.

    Only the ``SHARED_CREDENTIAL_KEYS`` allowlist is machine-shared; other
    siblings of ``claudeAiOauth`` are account-scoped or unknown and stay
    slot-owned. ``None`` means the input is not a JSON credential object
    (missing, malformed, or a managed API key). A dictionary — including
    ``{}`` — is authoritative for every allowlisted key: a key absent here
    is absent from the machine's current shared state.
    """
    data = _credential_object(credentials)
    if data is None:
        return None
    if "claudeAiOauth" in data:
        # A sibling key rota doesn't know defaults to slot-owned (fails
        # safe), but silently: if Claude Code grows a new *shared* key,
        # that default quietly reintroduces the stale-restore papercut for
        # it — leave a trace so it gets noticed.
        unrecognized = data.keys() - SHARED_CREDENTIAL_KEYS - ACCOUNT_CREDENTIAL_KEYS
        if unrecognized:
            _logger.debug(
                "Live credential has sibling keys rota does not recognize "
                "(a newer Claude Code?), treating them as slot-owned: %s",
                sorted(unrecognized),
            )
    return {key: data[key] for key in SHARED_CREDENTIAL_KEYS if key in data}


def merge_shared_credential_fields(target_credentials: str, shared_fields: dict) -> str:
    """Compose a target Claude login with the machine's shared fields.

    The allowlisted keys are wholly live-owned, presence and absence alike:
    the target's copies are discarded and ``shared_fields`` supplies the
    current generation, so a shared key the machine no longer holds is not
    resurrected from the slot's snapshot. All other target fields pass
    through untouched. Returns ``target_credentials`` unchanged when it is
    not a JSON credential object carrying a Claude login (managed API keys
    and opaque legacy shapes stay activatable verbatim).
    """
    target = _credential_object(target_credentials)
    if target is None or "claudeAiOauth" not in target:
        return target_credentials

    composed = {key: value for key, value in target.items() if key not in SHARED_CREDENTIAL_KEYS}
    composed.update(shared_fields)
    return json.dumps(composed)


def approved_form(api_key: str) -> str:
    """The value Claude Code stores in ``customApiKeyResponses.approved``.

    Mirrors Claude Code's ``normalizeApiKeyForConfig`` (``apiKey.slice(-20)``): the
    last 20 chars. Storing anything else makes Claude Code's "is this key approved?"
    check miss and re-prompt the user to approve the key.
    """
    return api_key.strip()[-20:]


class _StoreHost(Protocol):
    """The live configuration view ``CredentialStore`` reads from its owner.

    Data only — the store reads these attributes at call time so post-construction
    overrides (e.g. tests setting ``switcher.platform``) are honored. The store
    must not reach for any *method* here.
    """

    platform: Platform
    credentials_dir: Path
    _logger: logging.Logger
