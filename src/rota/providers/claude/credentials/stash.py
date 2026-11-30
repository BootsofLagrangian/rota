# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Unclaimed-credential safety copies kept by ``CredentialStore``.

Write-only preservation of live credential bytes a switch attributed to someone
other than the outgoing slot: the JSON manifest (three-way read verdict,
locked mutation) and the append-only base64 entry files. Mixed into
:class:`rota.providers.claude.credentials.store.CredentialStore`.
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

from rota.providers.claude.credentials.encfile import atomic_b64_write
from rota.providers.claude.credentials.kinds import (
    _StoreHost,
)
from rota.providers.errors import (
    CredentialReadError,
)


class UnclaimedStashMixin:
    """Manifest and entry files for unclaimed-credential safety copies."""

    _host: _StoreHost

    # -- internal safety copies (unclaimed credentials) ----------------------
    #
    # Write-only preservation for live credential bytes a switch positively
    # attributed to someone other than the outgoing slot (invariant: never
    # overwrite the live store without preserving what was in it — the bytes
    # may be the only live copy of some account's refresh token). Entries are
    # append-only base64 files with a JSON manifest carrying the
    # classification evidence; nothing consumes them automatically — recovery
    # is the documented /login + `rota add claude`, and these files are
    # forensic material for maintainers.
    #
    # Deliberately 0600 files on every platform, unlike the slot backups and
    # ``.prev``, which route to the macOS Keychain when it is in use: a failed
    # safety-copy write aborts the switch by design, and that abort path must
    # not inherit the Keychain's failure modes (#101/#106 — a flaky Keychain
    # would start blocking switches). On macOS this means these rare files
    # sit outside the Keychain, base64-encoded with owner-only permissions.

    def _stash_manifest_path(self) -> Path:
        return self._host.credentials_dir / ".unclaimed-manifest.json"

    def _stash_entry_path(self, entry_id: str) -> Path:
        return self._host.credentials_dir / f".unclaimed-{entry_id}.enc"

    def _read_stash_manifest_ex(self) -> tuple[dict, str]:
        """Manifest read with a three-way verdict: ok / unreadable / corrupt.

        Returns ``(entries, verdict)``. The verdict exists because "no rows"
        and "could not establish the rows" have opposite consequences here: a
        stash row is the SOLE record of a generation a prior gate pass already
        consumed, so a caller that reads a failure as "nothing stashed" POSTs
        the spent generation — the one POST the consume gate exists to
        prevent. The failure is also CORRELATED rather than independent: the
        stash exists *because* storage I/O already failed once.

        A bool cannot carry it, because the two failure modes need different
        answers and one of them is caller-dependent:

        - ``"unreadable"`` — the bytes exist and could not be read (locked
          keychain, EIO, a mode). Transient by nature and self-clearing, so
          every caller defers: it costs a pass and spends nothing.
        - ``"corrupt"`` — the bytes were read and are not a manifest. This is
          PERMANENT, so a blanket fail-closed would deadlock the slot: the
          repair is ``_write_stash_manifest`` renaming the bad file aside, and
          that runs only on a manifest WRITE, which deferring prevents. The
          adopt scan therefore decides by whether any entry bytes are actually
          at risk (see ``_stash_entry_files_exist``), and the mutator proceeds
          so the set-aside can happen at all.
        - ``"ok"`` — includes a genuinely absent manifest; no rows and nothing
          to protect read the same to every caller.

        The read, not ``exists()``, decides. ``Path.exists()`` answers False
        for an unsearchable directory on 3.13+ and RAISES on 3.12, so gating
        on it makes this verdict depend on the interpreter — the same trap
        this branch removes from the backup reader.
        """
        path = self._stash_manifest_path()
        # BYTES, so the two failure classes cannot cross. `read_text` decodes
        # inside the read, and ``UnicodeDecodeError`` is a ``ValueError``, not
        # an ``OSError`` — undecodable bytes would escape an OSError-only
        # split entirely, where the single ``except Exception`` this replaces
        # swallowed them. Decoding below puts them where they belong: the
        # bytes were readable, their content is garbage. That is corrupt.
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return {}, "ok"
        except OSError as e:
            self._host._logger.warning(f"Unclaimed manifest unreadable: {e}")
            return {}, "unreadable"
        try:
            entries = json.loads(raw.decode("utf-8")).get("entries")
        except Exception as e:
            self._host._logger.warning(f"Failed to read unclaimed manifest: {e}")
            return {}, "corrupt"
        if not isinstance(entries, dict):
            # Parseable, but structurally not a manifest: ``entries`` missing
            # or the wrong type. Reading that as ok-with-no-rows re-opens the
            # gap the corrupt verdict closes — orphan entry files would bypass
            # the fail-closed condition because the verdict said nothing was
            # wrong. The rows are as unestablishable as under unparseable
            # bytes, so it gets the same verdict.
            self._host._logger.warning("Unclaimed manifest parses but has no valid 'entries' member")
            return {}, "corrupt"
        return entries, "ok"

    def _stash_entry_files_exist(self) -> bool:
        """Is there any stashed credential's BYTES on disk?

        Asked only when the manifest is corrupt, to tell "the mapping is gone
        and there is nothing it could have mapped" from "the mapping is gone
        and a consumed generation's only copy is sitting right here". The
        entry files are named independently of the manifest, so they answer
        even when it cannot.

        Unknowable answers TRUE: a directory we cannot list is not evidence
        that nothing is at risk, and the caller uses this to decide whether to
        spend a grant.

        ``iterdir``, NOT ``glob``. ``Path.glob`` SUPPRESSES directory-scan
        ``OSError``s, so the guard's except arm never ran: measured on 3.14.6,
        a searchable-but-unlistable credentials dir (mode 0o311) returned
        ``[]`` with a real orphan sitting right there — the manifest and the
        entry bytes stay readable through the searchable dir, so corrupt+
        orphans read as corrupt+empty and the gate POSTed the spent grant.
        ``iterdir`` raises on the same state. The same interpreter-suppression
        trap as ``Path.exists()``, third appearance in this file.

        A MISSING directory is the one ``OSError`` that answers False: no
        credentials dir means provably nothing was ever stashed.
        """
        try:
            for entry in self._host.credentials_dir.iterdir():
                name = entry.name
                if name.startswith(".unclaimed-") and name.endswith(".enc"):
                    return True
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return False

    def _read_stash_manifest(self) -> dict:
        return self._read_stash_manifest_ex()[0]

    def _write_stash_manifest(self, entries: dict) -> None:
        from rota.providers.claude.settings import atomic_write_json

        self._host.credentials_dir.mkdir(parents=True, exist_ok=True)
        path = self._stash_manifest_path()
        # A corrupt manifest read as {} must not be silently clobbered — the
        # rows are classification evidence. Set it aside (the entry *bytes*
        # are separate files and keep being listed as orphans either way).
        # Failing closed instead would brick switching: a stash-write failure
        # aborts the switch by design.
        if path.exists():
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                aside = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
                try:
                    path.rename(aside)
                    self._host._logger.warning(f"Unreadable unclaimed manifest preserved as {aside.name}")
                except OSError as e:
                    self._host._logger.warning(f"Could not preserve corrupt unclaimed manifest: {e}")
        atomic_write_json(path, {"schemaVersion": 1, "entries": entries})

    def _mutate_stash_manifest(self, mutate) -> None:
        """Apply ``mutate(entries)`` to the manifest as one atomic step.

        The manifest is a single whole-file rewrite, so read-modify-write is
        only safe under mutual exclusion. Its own lock, deliberately NOT the
        slot lock: the stash writer at ``switcher.py``'s ``except LockError``
        runs precisely BECAUSE the slot lock was unavailable, so it can never
        take it, while the retire it races runs under it. Unsynchronized, the
        two rewrite the whole file from snapshots taken before the other's
        write and each drops the other's row -- measured 50 of 80 rows lost
        with three real concurrent workers, 0 lost with the same workload
        serialized.

        Losing a row is not cosmetic: ``_adopt_stashed_successor`` iterates
        manifest rows only, so a row-less entry can never be adopted, while
        ``_list_unclaimed_credentials``' glob keeps listing its bytes forever.

        This raises on failure -- ``LockError`` on a lock timeout, ``OSError``
        from ``_write_stash_manifest``'s ``atomic_write_json`` (full disk,
        read-only mount) -- and the two callers want opposite things from
        that, so neither may assume the other's handling.

        A failed STASH must be loud: callers treat a successful one as the
        license to overwrite the live store.

        A failed RETIRE must not be. It is housekeeping, and its call sites in
        ``_adopt_stashed_successor`` run after a store write that already
        advanced the slot, so a raise there would report a failed refresh for
        a slot that is in fact freshened and make the caller re-POST a spent
        generation. ``_retire_stash_entry`` therefore swallows and logs.
        """
        from rota.providers.locks import FileLock

        self._host.credentials_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(self._stash_manifest_path().with_suffix(".lock")):
            entries, verdict = self._read_stash_manifest_ex()
            if verdict == "unreadable":
                # Reading an unreadable-but-VALID manifest as `{}` does not
                # merely miss rows. ``_write_stash_manifest`` below finds the
                # same file unparseable, renames the healthy manifest aside,
                # and writes a fresh one holding only this mutation's row —
                # orphaning every previously mapped successor in one step,
                # in exactly the correlated setting where a stash is being
                # written because storage already misbehaved.
                #
                # Raising suits both callers: a failed STASH must be loud (a
                # successful one is the licence to overwrite the live store),
                # and a failed RETIRE is already swallowed by
                # ``_retire_stash_entry``.
                #
                # CORRUPT deliberately falls through: the set-aside below is
                # the only repair, and it can only happen on a write.
                raise CredentialReadError(
                    "the unclaimed manifest is unreadable; refusing to rewrite "
                    "it from an empty read, which would orphan every stashed "
                    "successor it maps"
                )
            mutate(entries)
            self._write_stash_manifest(entries)

    def _write_unclaimed_credential(self, credentials: str, context: dict) -> str:
        """Stash a credential of unknown provenance. Returns the entry id.

        Raises on any failure — callers use a successful stash as the license
        to overwrite the live store, so a failed one must be loud. The entry
        file is written before the manifest: an entry without manifest metadata
        is recoverable; a manifest row without bytes is not.
        """
        import hashlib
        import secrets
        from datetime import datetime, timezone

        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        digest = hashlib.sha256(credentials.encode("utf-8")).hexdigest()[:12]
        # Nonce keeps ids unique even for identical bytes preserved in the
        # same second — append-only means no write may ever land on an
        # existing id.
        entry_id = f"{ts}-{digest}-{secrets.token_hex(3)}"
        atomic_b64_write(self._host.credentials_dir, self._stash_entry_path(entry_id), credentials)
        row = {
            "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            **context,
        }
        self._mutate_stash_manifest(lambda entries: entries.update({entry_id: row}))
        return entry_id

    def _list_unclaimed_credentials(self) -> dict[str, dict]:
        """Manifest entries by id, including orphaned entry files (no metadata)."""
        entries = dict(self._read_stash_manifest())
        try:
            for path in self._host.credentials_dir.glob(".unclaimed-*.enc"):
                entry_id = path.name[len(".unclaimed-") : -len(".enc")]
                entries.setdefault(entry_id, {"createdAt": None})
        except OSError:
            pass
        return entries

    def _read_unclaimed_credential(self, entry_id: str) -> tuple[str, bool]:
        """Decode one stashed credential's bytes.

        Returns ``(value, unreadable)`` -- the same shape as
        ``_read_account_credentials_ex``. ``unreadable`` is True when the
        entry file EXISTS but its bytes could not be read (locked
        Keychain-adjacent volume, mid-unmount, transient EIO/permissions).
        A stash entry exists only because a prior gate pass already
        consumed a grant and could not persist the successor -- the entry
        is the SOLE copy of that generation, so the caller must not treat
        a transient read failure as "nothing to adopt".

        A genuinely ABSENT entry, or one that exists but is CORRUPT
        (undecodable base64 -- its bytes are unrecoverable, not merely
        inaccessible right now), both return ``("", False)``: there is
        nothing a retry could ever adopt either way.
        """
        path = self._stash_entry_path(entry_id)
        try:
            encoded = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return "", False
        except OSError as e:
            self._host._logger.warning(f"Unclaimed credential {entry_id} unreadable: {e}")
            return "", True
        try:
            return base64.b64decode(encoded, validate=True).decode("utf-8"), False
        except Exception as e:
            self._host._logger.warning(f"Failed to decode unclaimed credential {entry_id}: {e}")
            return "", False

    def _remove_unclaimed_credential(self, entry_id: str) -> None:
        """Delete a stash entry (bytes + manifest row) after it was adopted."""
        try:
            self._stash_entry_path(entry_id).unlink(missing_ok=True)
        except OSError as e:
            self._host._logger.warning(f"Failed to remove unclaimed credential {entry_id}: {e}")
        self._mutate_stash_manifest(lambda entries: entries.pop(entry_id, None))
