# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Per-account usage table: last-known-good measurements + fetch/backoff state.

Replaces the all-or-nothing 15s snapshot that previously lived in
``cache/usage.json`` (now ``schemaVersion: 2``; a version-less legacy file is
treated as empty — its data had a 15s shelf life anyway). One failed round
trip no longer blanks every account: a failure updates the error/backoff
fields and never touches the last-good measurement (stale-on-error). The
table is shared by the on-demand surfaces (``rota list``, ``rota switch``,
the board — on-demand refresh of stale entries) and ``rota auto``
(scheduled polling), so each learns from the other's fetches.

The store persists only *measurements* (``lastGood``) and *fetch state*
(failures, backoff, poll schedule). Sentinel states ("api key",
"token expired", ...) are derived fresh by the collector on every pass and
overlaid on the read model (``UsageEntry.sentinel``) — never written to disk,
so a stale sentinel can't outlive the condition that produced it.

Locking protocol (never holds the lock across network I/O):
(a) lock → read, decide/claim the fetch set (stamp ``claimUntil``) → unlock;
(b) fetch with no lock held;
(c) lock → re-read, merge outcomes, clear the claim, write → unlock.
The bounded lease lets concurrent collectors skip accounts another process is
still fetching; recording the outcome releases it and a crashed claimer ages
out. The collector records per *batch*, so a fast account's lease is held
until its batch's slowest fetch lands — the lease TTL is sized for the whole
batch, not one request.

The read model (entries, records, sentinels, trust) lives in
:mod:`rota.providers.claude.usage.entry` and the failure backoff in
:mod:`rota.providers.claude.usage.backoff`; this module keeps the persisted table, the
lease/claim protocol and the poll-plan eligibility rules, and re-exports every
name so ``from rota.providers.claude.usage.store import ...`` keeps working.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path

from rota.providers.claude.settings import atomic_write_json
from rota.providers.claude.usage.backoff import (
    BACKOFF_BASE_S,
    BACKOFF_CAP_S,
    BACKOFF_MAX_SHIFT,
    RETRY_AFTER_FLOOR_CAP_S,
    RETRY_AFTER_MARGIN_S,
    _failure_backoff_s,
)
from rota.providers.claude.usage.cadence import (
    EDGE_BACKOFF_S,
    EXHAUSTED_INTERVAL_S,
    JITTER_FRAC,
    RECENT_429_WINDOW_S,
    RESET_SLACK_S,
    SERVE_TTL_S,
    parse_reset_ts,
)
from rota.providers.claude.usage.entry import (
    AUTH_DEAD_STRIKES,
    CLAIM_TTL_S,
    LEGACY_CLAIM_TTL_S,
    PERMANENT_AUTH_ERRORS,
    RATE_LIMIT_TRUST_MAX_AGE_S,
    STALE_OK_S,
    TRUST_MAX_AGE_S,
    FetchRecord,
    Identity,
    UsageEntry,
    _earliest_reset,
    _live_claim,
    _num_or_none,
    _rate_limited_trust_ok,
    with_sentinel,
)
from rota.providers.locks import FileLock

__all__ = [
    "AUTH_DEAD_STRIKES",
    "BACKOFF_BASE_S",
    "BACKOFF_CAP_S",
    "BACKOFF_MAX_SHIFT",
    "CLAIM_TTL_S",
    "EDGE_BACKOFF_S",
    "EXHAUSTED_INTERVAL_S",
    "JITTER_FRAC",
    "LEGACY_CLAIM_TTL_S",
    "PERMANENT_AUTH_ERRORS",
    "RATE_LIMIT_TRUST_MAX_AGE_S",
    "RECENT_429_WINDOW_S",
    "RESET_SLACK_S",
    "RETRY_AFTER_FLOOR_CAP_S",
    "RETRY_AFTER_MARGIN_S",
    "SCHEMA_VERSION",
    "SERVE_TTL_S",
    "STALE_OK_S",
    "TRUST_MAX_AGE_S",
    "FetchRecord",
    "Identity",
    "UsageEntry",
    "UsageStore",
    "_earliest_reset",
    "_failure_backoff_s",
    "_live_claim",
    "_num_or_none",
    "_rate_limited_trust_ok",
    "_row_eligible",
    "parse_reset_ts",
    "with_sentinel",
]

SCHEMA_VERSION = 2


def _plan_oversleeps_interval(
    next_poll_at: float | None,
    poll_interval_s: float | None,
    now: float,
) -> bool:
    """Whether a deadline cannot have come from the bounded planner."""
    if next_poll_at is None:
        return False
    interval = max(poll_interval_s or EXHAUSTED_INTERVAL_S, EXHAUSTED_INTERVAL_S)
    latest_normal_poll = now + interval * (1.0 + JITTER_FRAC) + RESET_SLACK_S
    return next_poll_at > latest_normal_poll


class UsageStore:
    """The ``cache/usage.json`` table. All writes go read-modify-write under
    ``cache/.usage.lock``; reads are lock-free (writes are atomic replaces).

    Every method takes the caller's current ``identities`` map (slot number →
    ``(email, organizationUuid)``) and only ever touches rows for those slots:
    a row whose stored identity differs is invisible to reads and replaced on
    write, so slot reuse never serves the previous account's usage. Rows for
    slots outside the map are left alone (some callers operate on a single
    slot).
    """

    def __init__(self, cache_dir: Path, clock: Callable[[], float] = time.time):
        self.path = cache_dir / "usage.json"
        self._lock_path = cache_dir / ".usage.lock"
        self.clock = clock

    # -- raw I/O ------------------------------------------------------------

    def _lock(self) -> FileLock:
        return FileLock(self._lock_path)

    def _read_rows(self) -> dict[str, dict]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return {}
        if not isinstance(raw, dict) or raw.get("schemaVersion") != SCHEMA_VERSION:
            return {}  # legacy snapshot or future schema: start empty
        rows = raw.get("accounts")
        return rows if isinstance(rows, dict) else {}

    def _write_rows(self, rows: dict[str, dict]) -> None:
        atomic_write_json(self.path, {"schemaVersion": SCHEMA_VERSION, "accounts": rows})

    @staticmethod
    def _matches(row: object, identity: Identity) -> bool:
        return (
            isinstance(row, dict)
            and row.get("email") == identity[0]
            and row.get("organizationUuid", "") == identity[1]
        )

    def _fresh_row(self, identity: Identity) -> dict:
        return {"email": identity[0], "organizationUuid": identity[1]}

    # -- read model -----------------------------------------------------------

    def entries(
        self,
        identities: dict[str, Identity],
        models: tuple[str, ...] = (),
        account_windows: tuple[str, ...] = ("5h", "7d"),
    ) -> dict[str, UsageEntry]:
        """Identity-guarded snapshot for the given slots (empty entry when the
        row is missing or belongs to a different account).

        ``models`` are the configured scoped-window model names; they let the
        429-stale trust bound also honor per-model (e.g. Fable) window resets,
        matching the scheduler's window view. ``account_windows`` narrows the
        5h/7d half of that same view (``autoswitch.windows``). Omitted (``()``
        / default) for callers that only read timestamps/last-good and never
        consult scoped resets."""
        now = self.clock()
        rows = self._read_rows()
        out: dict[str, UsageEntry] = {}
        for num, identity in identities.items():
            row = rows.get(num)
            if not self._matches(row, identity):
                out[num] = UsageEntry()
                continue
            assert isinstance(row, dict)
            fetched_at = row.get("fetchedAt")
            if not isinstance(fetched_at, (int, float)):
                fetched_at = None
            last_good = row.get("lastGood")
            age_s = (now - fetched_at) if fetched_at is not None else None
            consecutive_failures = int(row.get("consecutiveFailures") or 0)
            next_poll_at = _num_or_none(row.get("nextPollAt"))
            last_attempt_at = _num_or_none(row.get("lastAttemptAt"))
            claim_until = _num_or_none(row.get("claimUntil"))
            held_until = _num_or_none(row.get("heldUntil"))
            # Strict < mirrors _row_eligible: at nextPollAt the entry is due,
            # its staleness no longer scheduler-chosen. A live claim keeps the
            # trust bridge up: when another collector just won the fetch, this
            # reader must not flip trusted → unknown (and e.g. count an
            # unhealthy tick) for the seconds the result is in flight.
            # A usage-endpoint 429 throttles polling without moving the
            # account's real windows. Usage is monotone within a window, so
            # last_good is a valid lower bound until that window resets: trust it
            # right up to the earliest future reset (data-driven, no fixed
            # clock). Rows with no reset info fall back to a bounded ceiling. A
            # non-429 failure (timeout/network) is no evidence last_good still
            # holds, so it always uses the general ceiling.
            if row.get("lastError") == "http-429":
                within_ceiling = _rate_limited_trust_ok(
                    last_good if isinstance(last_good, dict) else None,
                    age_s,
                    now,
                    models,
                    account_windows,
                )
            else:
                within_ceiling = age_s is not None and age_s <= TRUST_MAX_AGE_S
            live_claim = _live_claim(claim_until, last_attempt_at, now)
            # A live hold is deliberate staleness as well: another machine
            # polls this account and hands its readings over, so between two
            # hand-overs the last one is what decisions should run on.
            held = held_until is not None and now < held_until
            trust_extended = within_ceiling and (
                consecutive_failures > 0
                or (next_poll_at is not None and now < next_poll_at)
                or live_claim
                or held
            )
            out[num] = UsageEntry(
                last_good=last_good if isinstance(last_good, dict) else None,
                fetched_at=fetched_at,
                age_s=age_s,
                last_attempt_at=last_attempt_at,
                consecutive_failures=consecutive_failures,
                last_error=row.get("lastError"),
                backoff_until=_num_or_none(row.get("backoffUntil")),
                next_poll_at=next_poll_at,
                poll_interval_s=_num_or_none(row.get("pollIntervalS")),
                last_429_at=_num_or_none(row.get("last429At")),
                auth_dead_strikes=int(row.get("authDeadStrikes") or 0),
                struck_fingerprint=row.get("struckFingerprint"),
                rejected_fingerprint=row.get("rejectedFingerprint"),
                trust_extended=trust_extended,
                claim_until=claim_until,
                held_until=held_until,
            )
        return out

    # -- writes ---------------------------------------------------------------

    def remove(self, number: str) -> None:
        """Drop an unregistered account's cached measurements and polling state."""
        with self._lock():
            rows = self._read_rows()
            rows.pop(number, None)
            self._write_rows(rows)

    def _mutate(
        self,
        identities: dict[str, Identity],
        nums: Iterable[str],
        mutator: Callable[[str, dict], None],
    ) -> None:
        """Read-modify-write rows for ``nums`` under the lock. A row whose
        stored identity mismatches is replaced with a fresh one first."""
        with self._lock():
            rows = self._read_rows()
            for num in nums:
                identity = identities[num]
                if not self._matches(rows.get(num), identity):
                    rows[num] = self._fresh_row(identity)
                mutator(num, rows[num])
            self._write_rows(rows)

    def claim(self, nums: Iterable[str], identities: dict[str, Identity]) -> dict[str, str]:
        """Lease the slots about to be fetched, returning their fencing ids."""
        nums = list(nums)
        if not nums:
            return {}
        now = self.clock()
        claims = {num: uuid.uuid4().hex for num in nums}
        self._mutate(
            identities,
            nums,
            lambda num, row: row.update(
                lastAttemptAt=now,
                claimId=claims[num],
                claimUntil=now + CLAIM_TTL_S,
            ),
        )
        return claims

    def reserve(
        self,
        nums: Iterable[str],
        identities: dict[str, Identity],
        *,
        respect_plans: bool,
        repair_overslept: bool = False,
        force: bool = False,
    ) -> dict[str, str]:
        """Atomically win the right to fetch: re-check eligibility and stamp
        a bounded lease in one locked pass, returning slot → fencing id.

        Deciding eligibility on a lock-free :meth:`entries` read and then
        claiming separately lets two collectors both pass the check and both
        fetch; the re-check under the lock closes that window. Eligibility:
        not quarantined (dead token), not in failure backoff, not held for
        another machine's reading (:meth:`adopt`), not claimed within
        ``CLAIM_TTL_S``, and then by caller mode —

        - ``respect_plans=True`` (on-demand callers: list/switch, the
          board): the entry must be stale (older than ``SERVE_TTL_S``)
          *and* poll-due (past ``nextPollAt``, or no plan yet). When
          ``repair_overslept`` is set, a structurally obsolete reset-parked
          plan is also due; that predicate is re-checked under this lock.
        - ``respect_plans=False`` (the auto engine's deliberate schedule):
          poll-due *or* stale — a due entry may be re-fetched inside the
          serve TTL (that is how the bounded urgent cadence beats the TTL),
          and an escalation refresh may fetch a not-yet-due candidate. With
          ``repair_overslept``, this becomes the non-escalating scheduler mode:
          due plans and stale impossible plans win, but valid future plans do
          not.
        """
        nums = list(nums)
        if not nums:
            return {}
        now = self.clock()
        won: dict[str, str] = {}
        with self._lock():
            rows = self._read_rows()
            for num in nums:
                identity = identities[num]
                row = rows.get(num)
                if not self._matches(row, identity):
                    rows[num] = row = self._fresh_row(identity)
                else:
                    assert isinstance(row, dict)
                    if not _row_eligible(row, now, respect_plans, repair_overslept, force=force):
                        continue
                claim_id = uuid.uuid4().hex
                row["lastAttemptAt"] = now
                row["claimId"] = claim_id
                row["claimUntil"] = now + CLAIM_TTL_S
                won[num] = claim_id
            if won:
                self._write_rows(rows)
        return won

    def record(
        self,
        outcomes: dict[str, FetchRecord],
        identities: dict[str, Identity],
        claims: dict[str, str] | None = None,
        plans: dict[str, tuple[float | None, float | None]] | None = None,
    ) -> set[str]:
        """Merge outcomes fenced by the leases that produced them.

        A late writer whose lease or slot identity was replaced is ignored
        without touching the newer row. Success and failure are mutually
        exclusive writers: success resets the failure fields, failure never
        touches ``lastGood``/``fetchedAt``. A supplied success plan commits
        in the same transaction as its measurement. Sentinel records clear
        only the claim and are otherwise never persisted, save the refused
        credential stamp one may carry. Unfenced callers
        (no ``claims``) defer to a live lease but never to an expired one.
        Returns the accepted slots.
        """
        if not outcomes:
            return set()
        now = self.clock()
        accepted: set[str] = set()

        def apply(num: str, row: dict) -> None:
            accepted.add(num)
            rec = outcomes[num]
            row["claimId"] = None
            row["claimUntil"] = 0.0
            if rec.sentinel is not None:
                if rec.rejected_fp is not None:
                    row["rejectedFingerprint"] = rec.rejected_fp
                return
            row["lastAttemptAt"] = now
            if rec.error is None:
                row["lastGood"] = rec.usage
                row["fetchedAt"] = now
                # Replace the old, possibly due plan in the outcome transaction
                # so no collector can slip into a record→replan gap.
                plan = plans.get(num) if plans is not None else None
                if plan is not None:
                    row["nextPollAt"], row["pollIntervalS"] = plan
                row["consecutiveFailures"] = 0
                row["lastError"] = None
                row["backoffUntil"] = None
                row["rejectedFingerprint"] = None
                row["authDeadStrikes"] = 0  # a success proves the token is alive
            else:
                failures = int(row.get("consecutiveFailures") or 0) + 1
                row["consecutiveFailures"] = failures
                row["lastError"] = rec.error
                if rec.error == "http-429":
                    # Kept across later successes: the poll planner floors the
                    # cadence while a 429 is recent (see UsageEntry.last_429_at).
                    row["last429At"] = now
                row["backoffUntil"] = now + _failure_backoff_s(
                    failures,
                    rec.retry_after_s,
                    rate_limited=rec.error == "http-429",
                )
                # Only a permanent-auth failure advances the dead-token count; a
                # transient error (429/timeout) leaves it as-is — it is no
                # evidence either way and must not reset a real dead-token tally.
                if rec.error in PERMANENT_AUTH_ERRORS:
                    row["authDeadStrikes"] = int(row.get("authDeadStrikes") or 0) + 1
                    # Additive field (absent/None = legacy unconditional
                    # binding). Always overwrite: a legacy writer's strike
                    # must bind unconditionally, not inherit a stale
                    # fingerprint from an earlier, already-healed strike.
                    row["struckFingerprint"] = rec.struck_fp

        with self._lock():
            rows = self._read_rows()
            for num in outcomes:
                identity = identities[num]
                row = rows.get(num)
                expected: str | None = None
                if claims is not None:
                    expected = claims.get(num)
                    if (
                        expected is None
                        or not self._matches(row, identity)
                        or not isinstance(row, dict)
                        or row.get("claimId") != expected
                    ):
                        continue
                elif (
                    isinstance(row, dict)
                    and row.get("claimId") is not None
                    # Only a live lease defers an unfenced writer; a crashed
                    # claimer's leftover ticket must age out, not block forever.
                    and now < (_num_or_none(row.get("claimUntil")) or 0.0)
                ):
                    continue
                elif not self._matches(row, identity):
                    rows[num] = row = self._fresh_row(identity)
                assert isinstance(row, dict)
                apply(num, row)
            if accepted:
                self._write_rows(rows)
        return accepted

    def adopt(
        self,
        readings: dict[str, tuple[dict, float]],
        identities: dict[str, Identity],
        hold_s: float | None = None,
    ) -> set[str]:
        """Merge measurements another machine took for the same accounts.

        ``readings`` maps slot → ``(usage, age_s)``: the usage dict in the
        shape :func:`oauth.build_usage_result` produces, and how old that
        measurement was when it was handed over. An age rather than a
        timestamp, so the two machines' clocks never have to agree:
        ``fetchedAt`` becomes ``now - age_s`` on this store's clock.

        A reading replaces ``lastGood`` only when it is newer than the stored
        one, so a measurement this machine made itself is never downgraded.
        Fetch state (failures, backoff, poll plan, claim) is left alone: it
        describes this machine's own requests, and a fetch already in flight
        still records normally when it lands.

        ``hold_s`` > 0 stamps ``heldUntil``: no collector fetches the slot
        before then (``_row_eligible``), and its last-good
        stays decision-trusted meanwhile. The hold never runs past the stored
        reading's earliest window reset, scoped windows included (after it the
        reading no longer describes that window), nor past ``TRUST_MAX_AGE_S``
        from the stored measurement, so a slot cannot sit unfetched on data
        too old to act on, and a producer that stops renewing it gets ordinary
        collection back when it lapses. The latest hold replaces an earlier
        one, so ``hold_s`` 0 lifts it; ``None`` leaves it as it is. Returns
        the slots whose ``lastGood`` was replaced.
        """
        if not readings:
            return set()
        now = self.clock()
        adopted: set[str] = set()

        def apply(num: str, row: dict) -> None:
            usage, age_s = readings[num]
            fetched_at = now - max(0.0, age_s)
            stored = _num_or_none(row.get("fetchedAt"))
            if stored is None or fetched_at > stored:
                row["lastGood"] = usage
                row["fetchedAt"] = fetched_at
                stored = fetched_at
                adopted.add(num)
            if hold_s is None:
                return
            held_until = min(now + hold_s, stored + TRUST_MAX_AGE_S)
            # Every scoped window, not only the models this machine watches:
            # the store does not know them, and a hold lifted early costs one
            # fetch at most.
            reset_at = _earliest_reset(row.get("lastGood"), ("all",))
            if reset_at is not None:
                held_until = min(held_until, reset_at)
            if held_until > now:
                row["heldUntil"] = held_until
            else:
                row.pop("heldUntil", None)

        self._mutate(identities, readings.keys(), apply)
        return adopted

    def set_poll_plan(
        self,
        plans: dict[str, tuple[float | None, float | None]],
        identities: dict[str, Identity],
    ) -> None:
        """Persist the scheduler's per-slot ``(nextPollAt, pollIntervalS)``."""
        if not plans:
            return

        def apply(num: str, row: dict) -> None:
            next_poll_at, interval = plans[num]
            row["nextPollAt"] = next_poll_at
            row["pollIntervalS"] = interval

        self._mutate(identities, plans.keys(), apply)

    def clear_dead_token(self, nums: Iterable[str], identities: dict[str, Identity]) -> None:
        """Lift the dead-token quarantine for slots whose credential was refreshed.

        Called after a re-login/add rewrites a slot's stored credential: the
        strike count (and the failure/backoff state riding with it) no longer
        reflects reality, and the account must become fetch-eligible again so the
        next pass can prove the new token good. A no-op for rows with no strikes.
        """
        nums = list(nums)
        if not nums:
            return

        def apply(_num: str, row: dict) -> None:
            row["claimId"] = None
            row["claimUntil"] = 0.0
            row["authDeadStrikes"] = 0
            row["struckFingerprint"] = None
            row["consecutiveFailures"] = 0
            row["lastError"] = None
            row["backoffUntil"] = None

        self._mutate(identities, nums, apply)


def _row_eligible(
    row: dict,
    now: float,
    respect_plans: bool,
    repair_overslept: bool = False,
    *,
    force: bool = False,
) -> bool:
    """Fetch eligibility of a stored row, evaluated under the write lock
    (see :meth:`UsageStore.reserve` for the two caller modes)."""
    if int(row.get("authDeadStrikes") or 0) >= AUTH_DEAD_STRIKES:
        return False
    backoff_until = _num_or_none(row.get("backoffUntil"))
    if backoff_until is not None and now < backoff_until:
        return False
    held_until = _num_or_none(row.get("heldUntil"))
    if held_until is not None and now < held_until:
        return False
    if _live_claim(
        _num_or_none(row.get("claimUntil")),
        _num_or_none(row.get("lastAttemptAt")),
        now,
    ):
        return False
    if force:
        return True
    fetched_at = _num_or_none(row.get("fetchedAt"))
    stale = fetched_at is None or (now - fetched_at) > SERVE_TTL_S
    next_poll_at = _num_or_none(row.get("nextPollAt"))
    poll_due = next_poll_at is not None and now >= next_poll_at
    overslept = repair_overslept and _plan_oversleeps_interval(
        next_poll_at,
        _num_or_none(row.get("pollIntervalS")),
        now,
    )
    if respect_plans:
        return stale and (poll_due or next_poll_at is None or overslept)
    if repair_overslept:
        return poll_due or (stale and (next_poll_at is None or overslept))
    return poll_due or stale
