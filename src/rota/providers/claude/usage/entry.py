# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Usage read model: fetch outcomes, per-account entries and their trust rules.

``FetchRecord`` is what a collector hands to :meth:`UsageStore.record`;
``UsageEntry`` is the identity-guarded snapshot :meth:`UsageStore.entries`
returns, with the sentinel overlay (:func:`with_sentinel`) applied by the
collector. The freshness/trust constants and the 429-stale trust bound that
decide whether a stored measurement may drive a switch decision live here too,
alongside the claim-liveness rule every reader and writer must share.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from rota.providers.claude import oauth
from rota.providers.claude.usage.cadence import RECENT_429_WINDOW_S, SERVE_TTL_S, parse_reset_ts

# API-key (``/login`` managed key) accounts have no subscription quota; usage is
# reported as this sentinel instead of being fetched from the OAuth usage API.
USAGE_API_KEY = "api key"
# (Defined next to UsageEntry, whose ``sentinel`` carries it; rows.py re-imports it for the JSON projection.)

# Freshness is the reader's judgment per purpose, not a global TTL.
# SERVE_TTL_S (re-exported from poll_policy — fresher than this → serve
# without fetching) doubles as the per-account sustained-rate governor: see
# poll_policy's module docstring for the measured budget it must stay under.
STALE_OK_S = 300.0  # trusted for switch decisions; older → headroom unknown
# Covers the bounded refresh + usage path, the full inventory's stagger, and
# executor queueing, so another surface cannot reclaim a request that is still
# in flight. A crashed collector waiting 90s remains below the provider-safe
# polling interval.
CLAIM_TTL_S = 90.0  # in-flight claim window: skip just-claimed accounts
LEGACY_CLAIM_TTL_S = 10.0  # additive-schema overlap with older collectors


def _live_claim(claim_until: float | None, last_attempt_at: float | None, now: float) -> bool:
    """Whether a collector's fetch lease on a row is still live.

    ``claim_until`` (the fenced lease) wins when present; rows written by an
    older process fall back to ``lastAttemptAt`` + ``LEGACY_CLAIM_TTL_S``.
    The single source of truth for claim liveness — ``UsageEntry.claimed``,
    ``entries()``, and ``_row_eligible`` must all agree, or concurrent
    collectors double-fetch. (``record()`` deliberately checks only the
    fenced form; see its comment.)
    """
    if claim_until is not None:
        return now < claim_until
    return last_attempt_at is not None and (now - last_attempt_at) < LEGACY_CLAIM_TTL_S


# Deliberate staleness (failure backoff, scheduler-chosen cadence) extends
# decision trust past STALE_OK_S, but never past this ceiling: a forever-failing
# account must eventually read as unknown so the unknown-path machinery
# (escalate-all, unhealthy ticks, verified failover) takes back over. The
# ceiling deliberately overrides even a Retry-After longer than itself —
# trust must never be server-controlled and unbounded.
TRUST_MAX_AGE_S = 3600.0

# A usage-endpoint 429 is a polling throttle, not a change in the account's
# real model quota: the endpoint budgets *usage requests* (scope is
# regime-dependent; see poll_policy), independent of the 5h/7d limits it
# reports. It does NOT move
# the account's real windows, and usage only rises within a window (monotone
# until the window resets), so last_good is a valid lower bound on the true
# usage right up to that reset. Trust it until then — data-driven, not a fixed
# clock: flipping it to "unknown" early (the old fixed 2h ceiling) made a
# throttled account an unusable switch target and drove failover flapping /
# all-exhausted sleeps even while the account was plainly fine. Once the window
# resets, usage is zeroed and last_good is obsolete → unknown. Matches Claude
# Code's own 2.1.208 "show last-known usage when rate-limited" behavior.
#
# Fallback ceiling for 429-stale data that carries no resets_at (older stored
# rows): still bounded so it can't be trusted forever. Non-429 failures always
# use TRUST_MAX_AGE_S (a timeout/network error is no evidence last_good holds).
RATE_LIMIT_TRUST_MAX_AGE_S = 7200.0

# A dead refresh-token lineage (the token endpoint answered ``invalid_grant``,
# e.g. "Refresh token not found or invalid") can never recover on its own —
# only a re-login helps. One such answer is already definitive: the server
# explicitly rejected the grant, which no transient 429/timeout/network blip
# does, so there is nothing to gain by retrying (and each retry with a dead
# token just draws a fresh 401/429). At this many strikes the account is
# quarantined: no more fetches, and the collector surfaces "re-login needed".
# A single success — or a credential refresh via login/add — resets the count
# and lifts the quarantine. Raise to 2 if a buffer against a one-off
# misclassification is ever wanted; the trade-off is a ~10-min-slower verdict
# (the failure backoff between the two strikes).
AUTH_DEAD_STRIKES = 1

# Fetch errors that prove the stored credential is permanently unusable (vs.
# transient 429/timeout/network). Only these advance the dead-token strike
# count; everything else leaves it untouched (a transient error is no evidence
# the token is alive *or* dead). "no_refresh_token" is equally unretryable:
# a credential with no refresh token cannot be healed by any retry.
PERMANENT_AUTH_ERRORS = frozenset({"invalid_grant", "no_refresh_token"})

# (email, organizationUuid) — the identity a slot number currently maps to.
Identity = tuple[str, str]


@dataclass(frozen=True)
class FetchRecord:
    """Outcome of one fetch attempt, as handed to :meth:`UsageStore.record`.

    Exactly one of three shapes:
    - success: ``error`` and ``sentinel`` are None (``usage`` may still be
      None when the response carried no window data);
    - failure: ``error`` set (with optional ``retry_after_s``);
    - sentinel: ``sentinel`` set — a derived state ("token expired" with an
      owner present, ...), recorded as a no-op: sentinels are re-derived every
      pass and never persisted.
    """

    usage: dict | None = None
    error: str | None = None
    retry_after_s: float | None = None
    sentinel: str | None = None
    # Fingerprint of the credential whose refresh token was POSTed when a
    # permanent auth error came back. Strikes bind to it: token_dead() holds
    # only while the stored credential still fingerprints to the struck
    # generation, so any credential-writing path heals the strike without a
    # bespoke clear call. None on non-auth outcomes (and from writers that
    # predate the field — those strikes bind unconditionally, the legacy
    # behavior).
    struck_fp: str | None = None
    # Hash of the access token a live session's read-only fetch was refused
    # with. Rides on the sentinel and is the one thing a sentinel record
    # persists: later passes skip the request while the credential still
    # carries that token, and a success clears it.
    rejected_fp: str | None = None


@dataclass(frozen=True)
class UsageEntry:
    """Read model of one account's usage state at collect time.

    ``sentinel`` is the collector's live overlay (never persisted); all other
    fields mirror the stored row, except ``age_s`` (the age of ``last_good``)
    and ``trust_extended``, both computed at snapshot time.
    """

    sentinel: str | None = None
    last_good: dict | None = None
    fetched_at: float | None = None
    age_s: float | None = None
    last_attempt_at: float | None = None
    consecutive_failures: int = 0
    last_error: str | None = None
    backoff_until: float | None = None
    next_poll_at: float | None = None
    poll_interval_s: float | None = None
    # When this token last answered 429 (any Retry-After). Deliberately NOT
    # cleared by a later success: the planner keeps the cadence floored at
    # poll_policy.POST_429_MIN_INTERVAL_S until RECENT_429_WINDOW_S has
    # passed, giving the saturated rolling-hour window time to age out.
    last_429_at: float | None = None
    # Consecutive permanent-auth failures (``invalid_grant``). At or above
    # AUTH_DEAD_STRIKES the token is treated as dead: see ``token_dead``.
    auth_dead_strikes: int = 0
    # Fingerprint of the generation the strikes condemned (absent on legacy
    # rows → strikes bind unconditionally). See ``token_dead``.
    struck_fingerprint: str | None = None
    # The refused access token a live session's fetch stamped (see
    # ``FetchRecord.rejected_fp``); None once a fetch succeeds.
    rejected_fingerprint: str | None = None
    # Staleness past STALE_OK_S is still decision-trusted when it is
    # *deliberate*: the server is refusing fresher data (failure state), or the
    # scheduler itself chose the cadence (within nextPollAt). Capped at
    # TRUST_MAX_AGE_S. Computed by UsageStore.entries().
    trust_extended: bool = False
    # Appended to preserve positional compatibility for the older read-model
    # fields while exposing whether a fetch lease is currently live.
    claim_until: float | None = None
    # Until when a reading adopted from another machine
    # (:meth:`UsageStore.adopt`) keeps every collector off this slot. Appended for the
    # same positional compatibility as ``claim_until``.
    held_until: float | None = None

    def fresh(self, now: float, ttl: float = SERVE_TTL_S) -> bool:
        return self.fetched_at is not None and (now - self.fetched_at) <= ttl

    def in_backoff(self, now: float) -> bool:
        return self.backoff_until is not None and now < self.backoff_until

    def held(self, now: float) -> bool:
        """Whether an adopted reading's hold still keeps collectors off."""
        return self.held_until is not None and now < self.held_until

    def recent_429(self, now: float) -> bool:
        """Whether this token 429'd recently enough to keep the post-429 cadence.

        Recency is measured from when the 429's honored backoff *lifts*, not
        from the 429 itself. An hour-scale Retry-After is honored as one long
        backoff during which no attempt runs, so the only 429 stamp is at the
        block's start; measuring recency from the stamp would make the first
        post-block success (which can't happen until the backoff lifts) see a
        window that has already fully elapsed — the AIMD growth and the
        POST_429 floor would never engage, and machines sharing the token could
        not converge. Anchoring on the backoff's end keeps "recent" true across
        the first post-block success while a short (``Retry-After: 0``) block
        still expires normally. Bounded by ``RECENT_429_WINDOW_S`` past the
        anchor so it clears once the saturated window has aged out.
        """
        if self.last_429_at is None:
            return False
        anchor = self.last_429_at
        # Use the backoff anchor only while the LIVE backoff is a 429 backoff.
        # last429At is never cleared, but backoffUntil/lastError are rewritten by
        # any later failure — so without the lastError guard an unrelated timeout
        # on a token that 429'd long ago would install a fresh backoffUntil and
        # spuriously re-arm the post-429 cadence. Success clears lastError and
        # backoffUntil; only a 429 sets last429At and backoffUntil together.
        if self.last_error == "http-429" and self.backoff_until is not None and self.backoff_until > anchor:
            anchor = self.backoff_until
        return now < anchor + RECENT_429_WINDOW_S

    def claimed(self, now: float) -> bool:
        """Whether another collector's bounded fetch lease is still live."""
        return _live_claim(self.claim_until, self.last_attempt_at, now)

    def token_dead(
        self,
        threshold: int = AUTH_DEAD_STRIKES,
        stored_fp: str | None = None,
    ) -> bool:
        """Whether the stored credential's refresh-token lineage is provably dead.

        True once ``invalid_grant`` has recurred ``threshold`` times without an
        intervening success. Such an account is quarantined: not fetched (see
        ``_row_eligible`` and the collector) and surfaced as "re-login needed".

        Strikes condemn the GENERATION that was POSTed, not the slot: when
        the caller passes the currently-stored credential's fingerprint and
        it differs from the struck one, the credential has been replaced
        since the verdict — the strike no longer applies (any writing path
        heals it, mirroring the store's identity-not-slot rule). A row struck
        before fingerprints were recorded binds unconditionally.
        """
        if self.auth_dead_strikes < threshold:
            return False
        if (
            stored_fp is not None
            and self.struck_fingerprint is not None
            and stored_fp != self.struck_fingerprint
        ):
            return False
        return True

    def decision_value(self) -> dict | str | None:
        """The ``dict | sentinel | None`` value switch decisions run on.

        Sentinel wins; else last-good while it is recent enough to trust
        (≤ ``STALE_OK_S``, or ``trust_extended`` for deliberate staleness);
        else None (unknown). Display code reads ``last_good``/``age_s``
        directly instead — it may show older data, annotated with its age.
        """
        if self.sentinel is not None:
            return self.sentinel
        if (
            self.last_good is not None
            and self.age_s is not None
            and (self.age_s <= STALE_OK_S or self.trust_extended)
        ):
            return self.last_good
        return None


def _earliest_reset(
    last_good: dict | None,
    models: tuple[str, ...] = (),
    account_windows: tuple[str, ...] = ("5h", "7d"),
) -> float | None:
    """Epoch of the soonest relevant window to roll over, or None if unknown.

    The soonest one is what matters: once it resets, usage there is zeroed and
    the whole snapshot is obsolete, so a later window cannot rescue it. Windows
    carrying no ``resets_at`` contribute nothing rather than a guess. A
    non-dict ``last_good`` needs no guard here: ``oauth.relevant_windows``
    already returns ``[]`` for any non-dict input.
    """
    resets = [
        ts
        for _, _, resets_at in oauth.relevant_windows(last_good, models, account_windows)
        if (ts := parse_reset_ts(resets_at)) is not None
    ]
    return min(resets) if resets else None


def _rate_limited_trust_ok(
    last_good: dict | None,
    age_s: float | None,
    now: float,
    models: tuple[str, ...] = (),
    account_windows: tuple[str, ...] = ("5h", "7d"),
) -> bool:
    """Whether 429-stale ``last_good`` is still trustworthy for decisions.

    Usage rises monotonically within a window, so a rate-limited (frozen)
    last_good is a valid lower bound until its window resets — but only up to a
    client-side ceiling, so a far-future or malformed ``resets_at`` can never
    grant unbounded trust. The bound is:

        now < min(earliest future relevant-window reset, age-ceiling)

    - **earliest** relevant-window reset (not latest): once the *soonest*
      window rolls over, usage there is zeroed and the whole snapshot is
      obsolete — a later window's reset can't rescue it. So if the earliest
      known reset is already in the past, the value is untrusted outright,
      regardless of any farther-future window.
    - **age-ceiling** (``RATE_LIMIT_TRUST_MAX_AGE_S`` past ``last_good``): the
      hard client-side cap. It applies whether or not any reset is known, so
      even an all-``resets_at`` response — including a far-future or malformed
      one — is bounded, matching the ~1h stale fallback Claude Code itself uses.
      Rows with no reset info at all fall back to it alone.

    A window carrying no ``resets_at`` simply contributes no timestamp; it never
    extends trust, so partial metadata can only tighten the bound, never loosen
    it. ``models`` selects the per-model scoped windows that also gate the
    account, so their resets are considered too (matching the scheduler's view).
    """
    if age_s is None:
        return False
    ceiling = now + (RATE_LIMIT_TRUST_MAX_AGE_S - age_s)
    soonest = _earliest_reset(last_good, models, account_windows)
    # The soonest window to roll over invalidates the snapshot; never trust past
    # it, and never past the client-side ceiling.
    return now < (min(soonest, ceiling) if soonest is not None else ceiling)


def _num_or_none(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def with_sentinel(entry: UsageEntry, sentinel: str | None) -> UsageEntry:
    """Overlay a derived sentinel state on a stored entry (read model only)."""
    if sentinel is None:
        return entry
    return replace(entry, sentinel=sentinel)
