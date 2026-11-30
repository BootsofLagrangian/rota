# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Session mode: run Claude Code as a stored account in one terminal.

``cswap run NUM|EMAIL`` launches Claude Code with ``CLAUDE_CONFIG_DIR``
pointing at a persistent per-account profile under
``<backup_dir>/sessions/<num>-<email-slug>/``, leaving the default
``~/.claude/`` login (and every other terminal, plus the VS Code extension)
untouched. ``CLAUDE_CONFIG_DIR`` fully isolates Claude Code's config and
credential lookup; on macOS, Claude hashes the (NFC-normalized) env var value
into its keychain service name, so each profile gets its own keychain entry.

Profiles are seeded with a plaintext ``.credentials.json`` — deliberate,
including on macOS: the plaintext fallback is Claude's only credential
mechanism on Linux (a stable contract), and Claude migrates it into its
hashed keychain entry on first write. Writing that keychain entry ourselves
would couple us to Claude's internal storage format and naming, where a
mismatch is a hard "logged out" failure instead of a harmless stale entry.

Sharing: by default the user's ``settings.json``, ``keybindings.json``,
``CLAUDE.md``, ``skills/``, ``commands/``, and ``agents/`` follow them into
the session profile — symlinks on macOS/Linux (Claude's settings writer
detects symlinks and writes through to the target, so in-session ``/config``
changes land in ``~/.claude``), copies re-synced on every launch on Windows.
A manifest records what cswap created so removal never touches user data.

History sharing (``--share-history``, opt-in): additionally links
``projects/`` (conversation transcripts — what ``claude --resume`` lists) and
``history.jsonl`` (prompt history) from ``~/.claude``, so all accounts see one
unified conversation history. POSIX-only: Windows shares by re-synced copy,
which would fork history rather than share it. If the profile already
accumulated its own history, it is merged into ``~/.claude`` first so nothing
disappears from ``--resume``.

This module must not import ``switcher`` (switcher imports us for the
session-aware guards); it receives a ``ClaudeAccountSwitcher`` instance.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING

from rota.providers.claude.processes import ClaudeSession, scan_sessions
from rota.providers.claude.snapshot import Platform
from rota.providers.errors import (
    CredentialReadError,
)
from rota.system import keychain as macos_keychain

if TYPE_CHECKING:
    pass

# Items mirrored from ~/.claude into session profiles when sharing is on.
# Deliberately excludes anything account- or instance-scoped: plugins/,
# sessions/, ide/, .claude.json, .credentials.json, statsig/ and other
# telemetry. projects/ and history.jsonl are per-account by default and move
# to HISTORY_ITEMS sharing only with the opt-in --share-history flag.
# .claude.json stays excluded as a file, but its one user-scoped key —
# top-level mcpServers — is mirrored separately by _sync_mcp_servers.
SHARED_ITEMS = (
    "settings.json",
    "keybindings.json",
    "CLAUDE.md",
    "skills",
    "commands",
    "agents",
)

# Conversation-history items linked additionally under --share-history.
# POSIX symlinks only: Windows copy-mode would fork history, not share it.
HISTORY_ITEMS = (
    "projects",
    "history.jsonl",
)

# Records which entries in a session profile cswap created (so --no-share and
# re-syncs only ever remove cswap-managed links/copies, never user data).
SHARE_MANIFEST = ".cswap-shared.json"

# Deferred-invalidation marker: backup credentials changed while a session was
# live (we never pull credentials out from under a running claude), so the
# profile must be re-bootstrapped on the next non-live `cswap run` even if it
# still passes the local reuse check.
STALE_MARKER = ".cswap-stale-credentials"

# The user-scope MCP key mirrored from the default profile's .claude.json.
MCP_KEY = "mcpServers"

# Adoption marker: this profile's mcpServers is (or was) cswap-mirrored. Gates
# both the one-time migration stash and --no-share's removal of the key, so
# pre-feature session-local definitions are never silently destroyed.
MCP_MIRROR_MARKER = ".cswap-mcp-mirror-v1"

# One-time migration stash: session-local MCP definitions displaced by the
# first mirror land here (write-once) instead of vanishing.
MCP_DISPLACED_STASH = ".cswap-mcp-displaced.json"


def stale_marker_for(session_dir: Path) -> Path:
    """Where a profile's stale marker is WRITTEN: a SIBLING of the profile dir.

    Not a child. One of the two writers is the fallback for a session-dir
    invalidation that just failed, and the faults it exists for — EACCES on
    the session dir, a read-only mount — are faults on that same directory.
    A child marker therefore asks the very directory that denied the unlink
    to accept a create; it refuses, ``mark_session_stale`` swallows the
    OSError, and the profile goes on serving a superseded token with nothing
    recording it. The parent (``<backup>/sessions/``) is ours and is not what
    a per-profile EACCES denied.

    Sibling of the DIR, so ``purge``'s ``iterdir()`` (dirs only) and
    ``_delete_session_profile``'s ``rmtree`` both still see what they expect.
    """
    return session_dir.parent / f".{session_dir.name}{STALE_MARKER}"


def is_session_stale(session_dir: Path) -> bool:
    """Whether a profile is flagged for re-bootstrap.

    Both locations: the child path is where the marker used to live, and a
    profile marked by an older cswap on this machine has a pending
    re-bootstrap that the move must not drop. Read, never written.
    """
    return stale_marker_for(session_dir).exists() or (session_dir / STALE_MARKER).exists()


def clear_session_stale(session_dir: Path) -> bool:
    """Drop a profile's stale flag from both marker locations.

    Both are unlinked under their own ``try/except OSError``, not just
    ``missing_ok=True``: that only covers ENOENT, not EACCES/EROFS, and a
    caller that just tolerated a denied dir (``_delete_session_profile``'s
    ``rmtree(ignore_errors=True)``) runs into the same denial again here --
    on the sibling location (``stale_marker_for``, a denied PARENT) as much
    as the legacy CHILD location. Each unlink still runs first, so the
    happy-path removal is unaffected.

    Returns whether every marker is gone, the way ``mark_session_stale``
    reports its own landing. Tolerating the fault is right; reporting a
    removal that did not happen is not -- the caller logs the profile as
    removed while a marker survives, and the next run's stale arm re-fires
    on it forever, POSTing a refresh grant each time.
    """
    cleared = True
    for marker in (stale_marker_for(session_dir), session_dir / STALE_MARKER):
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            cleared = False
    return cleared


def mark_session_stale(session_dir: Path) -> bool:
    """Flag a live session profile for re-bootstrap once it exits.

    Returns whether the marker landed. It can still fail — a read-only mount
    denies the sibling as surely as the child — and the caller that reaches
    here BECAUSE an invalidation failed has no other record of it, so the
    answer is reported rather than swallowed.
    """
    try:
        stale_marker_for(session_dir).touch()
        return True
    except OSError:
        return False


# Env vars that make claude bypass account OAuth entirely (verified against
# claude 2.1.175). Dropped from the auth-status probe (they'd fake "logged in"
# for the wrong reason) AND scrubbed from the session launch env with a
# warning: `cswap run N` is an explicit request for account N, so letting an
# exported API key silently hijack the session would defeat the command. The
# same-account fast path (plain claude, untouched env) does not scrub.
AUTH_OVERRIDE_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
    "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
)

# `claude auth status` is a local check (no API call) but spawns the full CLI.
_AUTH_STATUS_TIMEOUT = 10.0

# Bootstrap holds the backup-dir lock across one token refresh (10s network
# timeout) plus auth-status probes, so it needs more headroom than the
# default 10s acquire used by the switch paths.
_BOOTSTRAP_LOCK_TIMEOUT = 30.0


def slugify_email(email: str) -> str:
    """Filesystem-safe slug for an email address.

    Uniqueness comes from the ``<num>-`` slot prefix on the session dir, so
    this only needs to be safe (incl. Windows-forbidden chars), not injective.
    """
    normalized = unicodedata.normalize("NFC", email)
    return "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "._-")) else "_" for ch in normalized)


def session_dir_for(backup_dir: Path, account_num: str, email: str) -> Path:
    """Session profile directory for an account.

    Note: the profile itself contains Claude's own ``sessions/<pid>.json``
    PID files, so full paths look like
    ``<backup>/sessions/2-user_x.com/sessions/1234.json`` — intentional.
    """
    return backup_dir / "sessions" / f"{account_num}-{slugify_email(email)}"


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


def _keychain_account_name() -> str:
    """Keychain account name, mirroring Claude's ``getUsername()``.

    Delegates to :func:`macos_keychain.keychain_account_name` so session profiles
    and the active store derive the account name identically.
    """
    return macos_keychain.keychain_account_name()


def delete_macos_keychain_entry(session_dir: Path) -> None:
    """Best-effort delete of a session profile's hashed keychain entry.

    No-op off macOS. Needed before seeding (Claude reads the keychain before
    the plaintext file, so a stale entry would shadow a fresh seed) and on
    profile removal (once the dir is gone the hashed name is unrecoverable).
    """
    if Platform.detect() != Platform.MACOS:
        return
    try:
        macos_keychain.delete_password(keychain_service_name(session_dir), _keychain_account_name())
    except macos_keychain.KEYCHAIN_ERRORS:
        pass  # best-effort; absent entry is already success (rc 44)


def read_session_credentials(session_dir: Path) -> str | None:
    """Best-effort read of a session profile's *current* credential JSON.

    Once a session has run, the profile — not the backup store — holds the
    newest generation of the account's token family: claude rotates tokens
    in place, and nothing syncs them back to backup. On macOS the rotated
    credential lives in the profile's hashed keychain entry (which shadows
    the plaintext seed from the moment claude first writes it), elsewhere in
    the profile's ``.credentials.json``. Read-only by design: writing either
    location stays claude's job (see the module docstring on why cswap never
    writes the hashed entry). Returns ``None`` when the profile has no
    readable credential material.
    """
    return read_config_dir_credentials(str(session_dir))


def _may_have_credential_material(session_dir: Path) -> bool:
    """Whether a profile's credential material is anything but definitely absent.

    Existence test for the validation-timeout fallback, not a read: ``False``
    only when every store is *positively* empty — no readable plaintext seed
    and (on macOS) a keychain miss claude itself signals with rc 44. An
    unreadable keychain — locked, denied, ``security`` timing out under the
    same load that timed out the probe — is indeterminate, and leans present:
    the profile may hold the freshest generation of the account's token
    family, and re-bootstrapping over it would start by deleting that entry.
    ``read_session_credentials`` is unsuitable here by design — its
    error-to-plaintext fallback erases exactly this distinction.
    """
    try:
        if (session_dir / ".credentials.json").read_text(encoding="utf-8"):
            return True
    except (OSError, ValueError):
        pass  # no readable seed — the keychain may still hold the material
    if Platform.detect() != Platform.MACOS:
        return False
    for service in _keychain_services(str(session_dir)):
        try:
            material = macos_keychain.get_password(service, _keychain_account_name())
        except macos_keychain.KEYCHAIN_ERRORS:
            return True  # unreadable is not absent: preserve the profile
        if material is not None:
            return True
    return False


def _artifacts_say_usable(session_dir: Path, email: str, org_uuid: str) -> bool:
    """What local artifacts can say about a profile without running the probe.

    Upstream's probe-timeout fallback (#224 follow-up), lifted to a function
    because two callers ask it and a copy in each is how they drift apart: the
    REUSE check (`_is_session_valid`) and the post-bootstrap check, which must
    not fail a launch over a probe that merely did not answer.

    Deliberately NOT consulted for "unreachable". There the question is
    whether `claude` can be run at all, and no file on disk answers it.
    """
    return _may_have_credential_material(session_dir) and (
        not session_identity_drifted(session_dir, email, org_uuid)
    )


# Bounded retry for the strict capture read, mirroring the active store's
# (credentials._ACTIVE_READ_ATTEMPTS / _ACTIVE_READ_RETRY_DELAY).
_STRICT_KEYCHAIN_ATTEMPTS = 2
_STRICT_KEYCHAIN_RETRY_DELAY = 0.3  # seconds between attempts


def _keychain_services(config_dir: str, override: str | None = None) -> list[str]:
    """Keychain service names that may hold a profile's credential, in
    lookup order.

    Claude hashes the exported ``CLAUDE_CONFIG_DIR`` verbatim, so a profile
    that is a symlink was launched under one of two names: its own path, or
    the target's, when a tool launches claude at the target directly and
    keeps the per-account symlink as its bookkeeping (a lease). Reading only
    the link's name would miss every rotation claude wrote under the
    target's and serve the plaintext seed left behind, which is how a leased
    profile's usage silently froze at the last pre-rotation measurement. The
    profile's own name is tried first, then the target's. ``override`` names
    the unsuffixed default-profile item and stands alone.
    """
    if override is not None:
        return [override]
    services = [keychain_service_name(config_dir)]
    try:
        target = os.readlink(config_dir)
    except OSError:
        return services
    if not os.path.isabs(target):
        target = os.path.join(os.path.dirname(config_dir), target)
    services.append(keychain_service_name(target))
    return services


def _keychain_entry(service: str, strict: bool) -> str | None:
    """One service's item, or ``None`` when absent (rc 44). An unreadable
    keychain is retried once under ``strict`` and then raised as it stands."""
    attempts = _STRICT_KEYCHAIN_ATTEMPTS if strict else 1
    while True:
        try:
            return macos_keychain.get_password(service, _keychain_account_name())
        except macos_keychain.KEYCHAIN_ERRORS:
            attempts -= 1
            if not attempts:
                raise
            time.sleep(_STRICT_KEYCHAIN_RETRY_DELAY)


def read_config_dir_credentials(
    config_dir: str,
    *,
    strict_keychain: bool = False,
    keychain_service: str | None = None,
) -> str | None:
    """Same read for an arbitrary ``CLAUDE_CONFIG_DIR`` value.

    Takes the raw string rather than a ``Path``: claude derives the keychain
    service name from the exported value verbatim, so a ``Path`` round-trip —
    which drops a trailing slash or a leading ``./`` — would look up a service
    name claude never wrote and fall back to the (possibly stale) plaintext
    seed instead.

    ``keychain_service`` overrides the derived hashed name for the one profile
    whose item is *unsuffixed*: the default profile, which claude selects with
    ``CLAUDE_SECURESTORAGE_CONFIG_DIR`` defined-but-empty.

    ``strict_keychain`` is for capture (``add``): an *unreadable* keychain —
    locked, denied, timed out — retries once and then raises
    :class:`CredentialReadError` instead of falling back to the plaintext seed.
    The seed may predate an in-profile ``/login``, and capturing it would file
    one account's email against another's token — the very mismatch the capture
    path exists to prevent. An *absent* entry (rc 44) still falls back either
    way: absence is claude's own signal to read the file.
    """
    directory = Path(config_dir)
    if not directory.is_dir():
        return None
    if Platform.detect() == Platform.MACOS:
        for service in _keychain_services(config_dir, keychain_service):
            try:
                creds = _keychain_entry(service, strict_keychain)
            except macos_keychain.KEYCHAIN_ERRORS as e:
                if strict_keychain:
                    raise CredentialReadError(
                        f"Keychain entry for profile {config_dir} is unreadable "
                        f"(locked or busy) — unlock the keychain and retry: {e}"
                    ) from e
                break  # best-effort read: the plaintext seed is the next-best truth
            if creds:
                return creds
            # entry absent (rc 44) — claude's own signal to look further
    try:
        return (directory / ".credentials.json").read_text(encoding="utf-8")
    except (OSError, ValueError):
        # ValueError covers UnicodeDecodeError: a byte-corrupt file is "no
        # readable credential material", not an error to propagate.
        return None


def read_session_identity(session_dir: Path) -> tuple[str, str] | None:
    """Best-effort read of the account identity a session profile is logged in as.

    Claude records the logged-in account in the profile's ``.claude.json``
    ``oauthAccount`` and rewrites it on every (re-)login, so this reflects the
    profile's *current* identity — which an in-session ``/login`` can re-point
    at a different account than the slot the profile was created for. Returns
    ``(email, organization_uuid)`` with ``""`` for a missing org, or ``None``
    when no identity is readable (missing dir/file/field).
    """
    try:
        text = (session_dir / ".claude.json").read_text(encoding="utf-8")
        config = json.loads(text)
    except (OSError, ValueError):
        # ValueError covers JSONDecodeError and UnicodeDecodeError alike: a
        # byte-corrupt file is an unreadable identity, and the usage-fetch
        # path this feeds must never raise.
        return None
    if not isinstance(config, dict):
        return None
    oauth_account = config.get("oauthAccount") or {}
    if not isinstance(oauth_account, dict):
        return None
    email = oauth_account.get("emailAddress") or ""
    if not email:
        return None
    return email, oauth_account.get("organizationUuid") or ""


def session_identity_drifted(session_dir: Path, email: str, org_uuid: str) -> bool:
    """Whether the profile is logged in as a *different* account than its slot.

    An in-session ``/login`` (e.g. after the slot's account hit its rate limit
    mid-session) re-points the profile's credential at another account while
    the profile directory keeps claiming the original slot. Comparison mirrors
    ``_is_session_valid``: the email must match, the org only when both sides
    have a value. An unreadable identity is NOT drift — missing metadata
    degrades to trusting the profile (its token family is normally the slot's
    freshest) rather than abandoning it over a broken ``.claude.json``.
    """
    identity = read_session_identity(session_dir)
    if identity is None:
        return False
    profile_email, profile_org = identity
    if profile_email != email:
        return True
    return bool(profile_org and org_uuid and profile_org != org_uuid)


def scan_live_sessions(session_dir: Path) -> tuple[list[ClaudeSession], int]:
    """Live Claude instances for a profile, and records that could not be read.

    Every caller of this gates a destructive step, so the unreadable count
    travels with the list: a record we could not read is not evidence that
    nothing is running. Renamed from ``live_sessions_for`` deliberately -- the
    old name returned a bare list, and a call site left on it would read a
    tuple as unconditionally truthy.
    """
    if not session_dir.exists():
        return [], 0
    return scan_sessions(claude_dir=session_dir)


def profile_is_quiescent(session_dir: Path) -> bool:
    """Nothing is running against this profile, AND we could read every record.

    The predicate every "is it safe to rewrite/remove this profile" site
    wants. False when a record is unreadable: not knowing is not the same as
    knowing nothing is there, and the step behind these callers cannot be
    undone.
    """
    sessions, unreadable = scan_live_sessions(session_dir)
    return not sessions and unreadable == 0


def _mkdir_private(path: Path) -> None:
    """mkdir -p with 0o700 on every created level.

    ``Path.mkdir(parents=True, mode=...)`` applies the mode only to the leaf;
    history dirs must match Claude Code's own 0o700 at every level.
    """
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)


def _probe_env(session_dir: Path) -> dict[str, str]:
    """Env for the auth-status probe: session config dir, auth overrides dropped."""
    env = {k: v for k, v in os.environ.items() if k not in AUTH_OVERRIDE_ENV_VARS}
    env["CLAUDE_CONFIG_DIR"] = str(session_dir)
    return env
