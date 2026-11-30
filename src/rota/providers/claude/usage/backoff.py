# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Failure backoff for usage fetches: how long a row stays un-pollable.

:func:`_failure_backoff_s` turns a failed fetch (failure count plus the
server's Retry-After, if any) into a backoff duration. The constants and the
long comments beside them record the measurements behind each bound: the
exponential curve, the saturated-budget edge (``Retry-After: 0``), the burst
rule's margin and the park bound that keeps a pathological header from parking
a row for hours.
"""

from __future__ import annotations

from rota.providers.claude.usage.cadence import EDGE_BACKOFF_S
from rota.providers.claude.usage.entry import TRUST_MAX_AGE_S

# Failure backoff when the server sent no Retry-After: 30s · 2^(n-1), capped.
BACKOFF_BASE_S = 30.0
BACKOFF_CAP_S = 600.0
# Exponent clamp: a permanently failing account increments its failure count
# forever, and 2**n stops converting to float at n >= 1024 (OverflowError).
# The curve already saturates at BACKOFF_CAP_S by shift 5, so any cap above
# that is behaviour-preserving.
BACKOFF_MAX_SHIFT = 32

# The usage endpoint enforces a request budget on non-first-party
# User-Agents (proven 2026-07-11: an idle token, polling alone trips it;
# poll_policy documents the measured shape — an hour-scale window, exact edge
# algorithm undocumented). Nothing below depends on whether the budget is
# scoped to the account/org or to the token — the wait comes from the
# server's own deadline either way. Cumulative polling from rota's own
# surfaces is what saturates it.
# Retry-After tells the rules apart:
# - "Retry-After: 0" = the saturated-budget edge: the trailing hour's budget
#   is spent and frees only as old requests age out, so immediate retries
#   mostly prolong the oscillating state. Wait at least
#   poll_policy.EDGE_BACKOFF_S before probing again.
# - "Retry-After: N>0" = the burst rule (several rapid requests on one token
#   → hard block; measured: accurate, counts down, not extended by probing).
#   Honored as the wait, up to a safety cap so a pathological header can
#   never park an account for hours.
# The cap spans the usage endpoint's ~1h rolling window: a saturating burst
# blocks the token for up to a full trailing hour, and the server's Retry-After
# reports that horizon accurately — it counts down to a fixed wall-clock
# deadline and is NOT re-armed by probing (measured: three probes in one
# episode all reported the same deadline). Capping below it (the old 900s) just
# meant re-probing two or three times inside a block that was going to last the
# full window anyway — wasted requests against the very budget we are trying to
# let recover, with no benefit. Honoring the whole Retry-After spends one
# request per block instead. The cap still bounds a pathological header to one
# window, never hours.
#
# Honoring it EXACTLY is not enough: the retry lands ON the deadline, where
# the server is not reliably ready. Measured over this machine's whole log
# (re-measured 2026-08-03, round 8 — the round-7 "21 of 36"/"2 of 38" figures
# do reproduce under the method below, on the OTHER of its two valid
# readings; round 8 switched readings, see the METHOD paragraph below for
# which and why the two differ; these figures age as the log grows —
# re-derive rather than trust them verbatim, using the method below), 20 of
# 35 lapses re-blocked within 900s
# of their own deadline (+2s..+887s), each earning a fresh full hour; the
# next one is +1004s, so the distribution is bimodal and 900s is the edge of
# the band — with only 13s of clearance (900 - 887), not the 185s an earlier,
# wrong figure implied. ("20 of 35", not "of 38": the denominator is
# restricted to the 35 POSITIVE lapse gaps, matching the numerator — 3 of the
# 38 raw gaps are negative, and mixing them into an "of 38" denominator
# understates the fraction. The negative gaps are NOT a uniform mechanism —
# measured per gap: acct2 block10→11 (no within-block revision at all, a
# single-observation block whose NEXT block's opening simply lands later);
# block11→12 (the deadline was revised BACKWARD 903s mid-block, the opposite
# of "forward"); block12→13 (deadline unchanged mid-block). None is a forward
# revision. What they share is only the effect, not the cause: each next
# block's opening observation lands before the prior block's own deadline —
# a real event, just not a lapse to measure. Excluding them from a lapse-gap
# analysis is still correct on that basis: a block that never lapsed has no
# lapse gap.) The margin is
# ABSOLUTE, not a fraction of the ask: Retry-After counts down to a fixed
# deadline, so a machine polling into a block another one opened sees only
# the remainder, and a fraction of that shrinks toward zero exactly when it
# matters.
#
# METHOD (re-derive with this, not ad hoc, to get the same numbers): parse
# the usage log (``rota-cc.log``; the figures here were measured before
# the rename, on the log of the code this module was adapted from) for lines "Usage fetch failed for account N: http-429,
# retry-after Ks"; EXCLUDE K == 0 (the saturated-budget edge above, a
# different rule from the burst block this margin is sized against — 439 such
# lines in the 2026-08-03 log, and mixing them into the block counts is what
# produced the earlier wrong figures); group the remaining events per account
# into blocks by clustering on the deadline ``ts + K`` (a new block opens when
# the deadline jumps forward past a tolerance — stable for any tolerance from
# 5s to 300s). 41 blocks result, 40 of them opened at exactly K=3600; 34 of
# 75 observations land mid-block (not block-opening); the lapse gap is each
# block's next observation's timestamp minus the PRIOR block's deadline —
# where a block has more than one observation (a mid-block deadline
# revision), "the block's deadline" means its OPENING observation's deadline
# — the reading used below and the same one "40 of them opened at exactly
# K=3600" reads, so every figure in this comment stays internally consistent
# on one reading. Picking the block's LAST observation's deadline instead
# does NOT fail to reproduce: it is equally stable at every tolerance from 5s
# to 900s and gives "21 of 36"/"2 of 38", the figures this comment used to
# carry before round 8. The two readings differ on exactly ONE gap (acct2
# block11→12): its opening observation asks K=3600, but two later
# observations in the same block report a deadline 903s EARLIER, so OPENING
# reads that gap as -900.1s (excluded, negative) while LAST reads it as
# +3.0s (included, a lapse inside the band). Either reading sizes the
# constant identically — both put the band edge at +887s, so
# RETRY_AFTER_MARGIN_S = 900 clears it with 13s to spare under both.
RETRY_AFTER_MARGIN_S = 900.0
# Bounds Retry-After + MARGIN_S, so a pathological header still cannot park an
# account for hours. Sized to clear the measured shape: 40 of 41 observed
# blocks opened at exactly 3600 (re-measured 2026-08-03, method above), and
# 3600 + 900 = this. At an ask of exactly this value the margin is already
# fully eaten, and beyond it the wait is SHORTER than the server asked — a
# guaranteed 429, costing one request rather than a fresh hour (probing does
# not re-arm a block). Above 3600 the cap eats
# the margin (a 3700s ask keeps only +800s), which is deliberate — an ask past
# the measured window is already outside the evidence, and bounding it matters
# more there than preserving a margin derived from hour-scale blocks. If real
# blocks ever open above 3600, raise this with the shape rather than letting
# the cap silently shorten the margin.
RETRY_AFTER_FLOOR_CAP_S = 4500.0


def _failure_backoff_s(
    consecutive_failures: int,
    retry_after_s: float | None,
    *,
    rate_limited: bool = True,
) -> float:
    """Seconds to stay in backoff after a failed fetch."""
    computed = min(
        BACKOFF_BASE_S * (2 ** min(max(0, consecutive_failures - 1), BACKOFF_MAX_SHIFT)),
        BACKOFF_CAP_S,
    )
    if retry_after_s is None:
        return computed
    if retry_after_s == 0:
        if not rate_limited:
            # `Retry-After: 0` on a non-429 (e.g. a Cloudflare 503 saying
            # "retry now") is not the saturated-budget edge — that rule was
            # measured on the usage endpoint's 429s only (poll_policy
            # docstring; see the ceiling discussion above). Fall through to
            # the plain exponential curve, same as no header at all.
            return computed
        # Saturated-budget edge: wait before probing again.
        return min(max(computed, EDGE_BACKOFF_S), BACKOFF_CAP_S)
    # Burst rule: the server's ask plus a margin (bounded by the cap); our own
    # curve may still wait longer. Only above BACKOFF_CAP_S, because a short
    # ask was separately measured as ACCURATE — not because the curve
    # out-waits it. It does not: at `failures=1` computed is 30s, so a 300s ask
    # lands exactly on the server's deadline, and the claim only becomes true
    # at `failures=6` where computed reaches the cap. Strict: an ask OF exactly
    # BACKOFF_CAP_S is what the saturated curve already waits.
    #
    # RESIDUE: an hour-scale block whose REMAINDER falls under BACKOFF_CAP_S
    # takes no margin and still retries near its deadline. Nothing local
    # separates that ask from a genuine short burst block, so it is left open.
    asked = retry_after_s
    # `rate_limited` gates ONLY the margin below — whether evidence measured
    # on usage-endpoint 429 blocks applies here. It does NOT gate the PARK
    # BOUND a few lines down, which applies to every ask unconditionally.
    # Before this bound was restored, the cap lived inside this same `if`
    # (`min(ask + margin, CAP)`), so `rate_limited` silently answered two
    # unrelated questions — "does the measured margin evidence apply" and
    # "may this ask park a row for a day" — through one flag. Separating them
    # is why the bound is now its own unconditional statement below.
    if retry_after_s > BACKOFF_CAP_S and rate_limited:
        # THE MARGIN IS 429-ONLY, and the ceiling is why. It was measured on
        # usage-endpoint blocks, whose stale data stays decision-trusted until
        # `min(earliest relevant-window reset, fetched_at +
        # RATE_LIMIT_TRUST_MAX_AGE_S)` — not the age-ceiling alone. A window
        # that resets before the ceiling ends trust first, so the 4500s wait
        # does NOT always sit inside its own trust: an earlier reset can leave
        # the row un-pollable (still in backoff) and unknown (trust expired)
        # for the remainder of the wait — see
        # `test_a_soon_resetting_window_can_end_trust_before_the_429_wait_releases`.
        #
        # AND THE EARLY RESET IS ONLY ONE WAY IN. The age-ceiling half opens
        # the same gap with no early reset at all, because `record()` writes
        # `fetchedAt` on SUCCESS only: a chain of failed blocks keeps measuring
        # trust from the first success while each block adds another full wait.
        # Measured with far-future resets only, so only the ceiling can bind:
        #
        #     block 1  wait [    0,  4500]  trust ends 7200  blind      0s
        #     block 2  wait [ 4500,  9000]  trust ends 7200  blind   1800s
        #     block 3  wait [ 9000, 13500]  trust ends 7200  blind   4500s
        #
        # So the gap is bounded PER BLOCK and not across a chain — by block 3
        # the row is blind for the whole wait. That is the tradeoff this margin
        # makes in exchange for fewer requests, and it is worth stating at its
        # true size rather than as a single-block figure.
        #
        # WHAT ACTUALLY BOUNDS IT is the identity `cap == 3600 + MARGIN` in
        # `test_the_cap_sits_inside_the_trust_it_relies_on`, NOT the
        # `cap <= RATE_LIMIT_TRUST_MAX_AGE_S` inequality that test also states.
        # The inequality admits [4500, 7200], and at 7200 an ask of 6300s or
        # more pushes the wait itself to 7200, taking the same three blocks
        # from 6300s to 14400s blind (2.3x). Reason about this from blind
        # time; the constant comparison does not imply it. Pinned by
        # `test_consecutive_blocks_go_blind_because_fetchedAt_only_moves_on_success`.
        #
        # Every other failure falls back to TRUST_MAX_AGE_S = 3600s — and
        # `_classify_usage_error` parses Retry-After for ANY HTTPError code,
        # not just 429. A 503 carrying `Retry-After: 3600` therefore took the
        # margin and waited 4500s while its last_good went untrusted at 3600s:
        # 900s in which the row can neither be re-polled (still in backoff) nor
        # used (unknown), and the unhealthy-tick counter reads that blindness
        # as a failing account and fails over. Measured: blind window 179s ->
        # 1079s, and (at a 120s tick interval, 3 unhealthy ticks) a failover
        # at +3781s that main never performs.
        #
        # Capping the constant instead would land a 3600s ask exactly on its
        # deadline — the defect this whole change exists to fix.
        #
        # No cap here: `min(x, RETRY_AFTER_FLOOR_CAP_S)` would be redundant
        # with the PARK BOUND below, which still applies
        # `RETRY_AFTER_FLOOR_CAP_S` unconditionally on this (`rate_limited`)
        # arm — `min(min(x, c), c) == min(x, c)`. Re-verified after B1 (the
        # PARK BOUND split by arm): still dead, because this branch is only
        # reached when `rate_limited` is True, and that is exactly the arm
        # the PARK BOUND still caps at `RETRY_AFTER_FLOOR_CAP_S`. Confirmed
        # by mutation: adding it back (`min(x, RETRY_AFTER_FLOOR_CAP_S)`
        # around the line below) survives the full suite.
        asked = retry_after_s + RETRY_AFTER_MARGIN_S
    # PARK BOUND — every ask is capped, but by the ceiling ITS OWN arm's trust
    # actually uses, not a single shared constant. This restores nothing about
    # trust: `entries()` still reads the row unknown once the relevant ceiling
    # elapses past the last SUCCESS, exactly as before this line, so a capped
    # ask can still be released un-pollable and unknown together. What this
    # bounds is the PARK itself — how long the row can be held un-pollable —
    # not whether it is trusted at the end of it.
    #
    # Without it BOTH arms are at risk of outliving their own trust:
    # `_classify_usage_error` (oauth.py) parses Retry-After for ANY HTTPError
    # code, not just 429, and the usage endpoint sits behind Cloudflare, which
    # emits Retry-After on 503s as routine overload signaling. Measured: a
    # `503 Retry-After: 86400` parks the row 24h, and `Retry-After: inf`
    # (Python parses "inf", "Infinity", and any overflow literal like "1e400"
    # to `float('inf')`) wedges the row permanently — `json.dumps` writes the
    # non-standard `Infinity` literal, which survives a restart.
    #
    # A PRIOR REVISION reused RETRY_AFTER_FLOOR_CAP_S (4500) for both arms,
    # reasoning "one answer to how long any ask can park a row". That is
    # wrong for the non-429 arm: `entries()` reads a non-429 row unknown once
    # TRUST_MAX_AGE_S (3600) elapses past the last success, not
    # RETRY_AFTER_FLOOR_CAP_S — so a non-429 ask above 3600 parked the row
    # 900s past its own trust: blind (un-pollable AND unknown) for that whole
    # margin. See `test_each_arm_is_bounded_by_the_ceiling_its_own_trust_uses`.
    # The 429 arm keeps RETRY_AFTER_FLOOR_CAP_S (4500), correctly inside its
    # own ceiling RATE_LIMIT_TRUST_MAX_AGE_S (7200).
    #
    # CORRECTED 2026-08-03 — the line above does NOT close the blind window
    # in general, on either arm, and an earlier version of this comment
    # wrongly claimed it did ("a regression against the older 3600s
    # cap ... the blind window was always 0"). That is false,
    # measured. The bound below compares the wrong pair of quantities:
    # `asked` is a DURATION measured from the FAILURE (now), but the ceiling
    # it is capped against (`RETRY_AFTER_FLOOR_CAP_S` / `TRUST_MAX_AGE_S`) is
    # an AGE measured from the last SUCCESS (`fetchedAt`), which `entries()`
    # actually uses. Those agree only when the row was already fresh (age 0)
    # at the moment it failed. On the arm measured directly below (non-429,
    # whose park cap equals the trust ceiling it is checked against) the gap
    # reduces to the row's AGE AT FAILURE, up to the whole park — but that is
    # an ARM-SPECIFIC coincidence, not the general rule: see the general
    # closed form and the 429-arm numbers further down, where cap and
    # ceiling are different constants and the identity does not hold.
    # Measured end-to-end through `store.record()` / `entries().decision_
    # value()`, with a control (row already fresh at failure -> no gap):
    #
    #  age@fail     ask    park   blind  starts  verdict
    #         0    5000    3600       0    None  ok      <- CONTROL
    #         1    5000    3600       0    None  ok
    #       120    5000    3600     119  3481.0  blind
    #       300    5000    3600     299  3301.0  blind
    #      1800    5000    3600    1799  1801.0  blind
    #      3599    5000    3600    3598     2.0  blind
    #       300    4000    3600     299  3301.0  blind
    #       300    3600    3600     299  3301.0  blind
    #       300     600     600       0    None  ok
    #
    # Blind = the row is in backoff (un-pollable) AND `decision_value()` is
    # None (unknown) at the same instant. Every row above is the non-429
    # (`rate_limited=False`) arm, where the park cap equals TRUST_MAX_AGE_S
    # (3600) exactly — the ask=4000/3600 rows show the SAME park (3600) as
    # ask=5000 once the ask exceeds the ceiling, and ask=600 shows a park
    # shorter than the ceiling never goes blind at all (its own curve is the
    # binding constraint, not the ceiling). On THIS ARM, and only this arm,
    # "the blind window equals the age at failure" holds — because the cap
    # (TRUST_MAX_AGE_S) and the trust ceiling `entries()` actually reads
    # against (also TRUST_MAX_AGE_S) are the SAME constant, so they cancel.
    # General form, both arms: `blind = age_at_fail - (ceiling - park)`,
    # where `ceiling` is RATE_LIMIT_TRUST_MAX_AGE_S (7200) on the 429 arm and
    # TRUST_MAX_AGE_S (3600) on the non-429 arm above. It equals the age at
    # failure only where `ceiling == park`, which is true on the non-429 arm
    # (3600 == 3600) and false on the 429 arm (7200 != 4500).
    #
    # CORRECTED 2026-08-03 (round 8) — the paragraph that used to sit here
    # called this "PRE-EXISTING", backed by a byte-identical table against the
    # older 3600s-cap code. Both halves are true and together prove nothing
    # about the 4500s cap: the table above is entirely the non-429 arm, whose
    # cap (TRUST_MAX_AGE_S = 3600) the margin change does not touch — of course
    # it is byte-identical. The arm the margin change DOES move is the 429 arm
    # (RETRY_AFTER_FLOOR_CAP_S: 3600 -> 4500), and there the blind window
    # regresses. Same probe, `error="http-429"`, ask=3600 (so the
    # margin-adjusted ask always exceeds the cap under both caps):
    #
    #  age@fail  4500 park  4500 blind   3600 park  3600 blind
    #         0       4500           0        3600           0
    #      2701       4500           1        3600           0   <- +1s
    #      3600       4500         900        3600           0   <- +900s
    #      5000       4500        2300        3600        1400   <- +900s
    #
    # Onset moves from age 3600 (3600s cap) to age 2700 (4500s cap) — 900s
    # earlier — and every age past onset is a flat +900s worse. This is
    # reachable with no contrived staleness: after one 429 block the row's age
    # at the next failure IS the park length, so a real chain of blocks
    # compounds it (see the DECISION note below). The auto-rotation loop reads
    # a blind row as unknown active headroom and turns it into failover
    # pressure — the exact downstream consequence round 6 was written to
    # remove, and on the 429 arm the 4500s cap makes it worse, not merely
    # pre-existing.
    #
    # DECISION: left open, not closed, WITH the true 429 numbers
    # above (not the ones an earlier round of this comment cited).
    #
    # CORRECTED 2026-08-03 (round 10) — this block used to defer the fix on
    # the claim that it "needs `_failure_backoff_s` to know the row's age at
    # the moment it failed — a real signature change" that "ripples well
    # past this bound". That is false, measured: `record()` already computes
    # `row["backoffUntil"] = now + _failure_backoff_s(...)` at the one call
    # site (usage_store.py, in `record()`'s failure branch) and already
    # holds `fetchedAt` in the same row. Clamping the PRODUCT there —
    # `min(now + _failure_backoff_s(...), fetchedAt + ceiling)` — needs no
    # change to this function's signature and touches none of the tests that
    # call it directly:
    #
    #   as shipped                                       :  park 4500s  blind  900s
    #   call-site clamp min(now+wait, fetchedAt+ceiling)  :  park 3600s  blind    0s
    #   _failure_backoff_s signature UNCHANGED             :  4500s still returned
    #
    # The real reason to keep this open is the one below, not the signature
    # claim: that call-site clamp is the SAME trim NO TRUST TRIM AGAINST THE
    # SERVER'S DEADLINE (a few lines down) spent a full section arguing
    # against removing — it bounds `backoffUntil` against
    # `fetchedAt + ceiling`, exactly the quantity that section calls a no-op-
    # or-futile clip. Measured driving one 3600s block at three row ages:
    #
    #   age@open=0     AS SHIPPED 1 request, lands deadline+900s
    #                  CLAMPED    1 request, lands deadline+900s   <- no-op, matches the trim's own finding
    #   age@open=3600  AS SHIPPED 1 request, lands deadline+900s
    #                  CLAMPED    1 request, lands deadline+0s     <- lands ON the deadline: the defect the margin exists to fix
    #   age@open=7000  AS SHIPPED 1 request, lands deadline+900s
    #                  CLAMPED    many requests, does not cleanly converge  <- the request storm the trim section measured
    #
    # So the clamp is not a smaller, safer version of the removed trim — past
    # the ceiling it reproduces the same request-storm failure mode that trim
    # was measured to cause, with the same ceiling. A follow-up landing this
    # needs the same episode measurement the trim section did before it can
    # ship, not merely a signature check. Tracked as a follow-up, not fixed
    # here.
    asked = min(asked, RETRY_AFTER_FLOOR_CAP_S if rate_limited else TRUST_MAX_AGE_S)
    # NO TRUST TRIM AGAINST THE SERVER'S DEADLINE. Cutting a 429 wait back to
    # the deadline when the stored trust expires first cannot salvage that
    # trust — `trust < ask` is its own precondition and the floor keeps
    # `wait >= ask`, so the row is untrusted at release either way (measured:
    # fired 35 of 180 offsets, salvaged 0). It only lands us on the deadline,
    # where 10 of 19 lapses re-block for a fresh hour (as measured when this
    # was derived — the re-block fraction has since moved to 20 of 35
    # (re-measured 2026-08-03, method corrected round 8: see
    # RETRY_AFTER_MARGIN_S); the episode model below is not re-derived at the
    # new fraction, since it concerns the removed 429 trust-trim and is out
    # of the live path).
    # Episode model on the original number, 3600 runs:
    #
    #     with the trim    blind 1148s   requests 1.21
    #     without it       blind  550s   requests 1.00
    #
    # NOR AGAINST OUR OWN. A previous round clipped the wait to the row's
    # remaining trust, reading `min(earliest reset, fetchedAt + ceiling)` as a
    # second, independent deadline. It is not one, for two reasons.
    #
    # The clip is a no-op or it is futile, with no third case. Where
    # `trust_left >= wait` it changes nothing; where `trust_left < wait` it
    # returns `max(trust_left, computed) >= trust_left`, so the row is unknown
    # at release by construction — "still trusted at release" would need
    # `release < trust_left`, which that same expression forbids. Enumerated
    # over every positive ask and every reachable `trust_left`: 12,188,000
    # evaluations, 5,616,144 shortened a wait, 0 released with the row trusted.
    #
    # And the wait cannot move the deadline it was clipping against.
    # `entries()` decides trust from `lastGood`/`fetchedAt`, which `record()`
    # writes in the SUCCESS branch only — a 429 refreshes neither. So the
    # instant the row goes unknown is fixed by the last successful fetch, and a
    # shorter wait only samples that same instant more often, one request each.
    # Un-pollable and unknown are independent axes; the previous round treated
    # them as one window and tried to close the second by shortening the first.
    #
    # What the clip cost, measured over reset offsets 1..7200s against a 3600s
    # block (requests spent inside the block, and seconds unknown before a poll
    # could next succeed):
    #
    #     clipped     3.95 requests (worst 10)   73525s
    #     unclipped   1.00 requests (worst  1)    1406s
    #
    # Worse on both axes, because the usage endpoint's 429 is a REQUEST-RATE
    # block, not a quota-window one: `poll_policy` measured ~28-30 requests
    # per trailing hour per budget identity, where "capacity returns only as
    # old requests age out". A 5h/7d/scoped reset is a different axis and cannot lift it,
    # while every extra retry is itself a request in that trailing hour — so
    # the retries push out the very horizon they are retrying against.
    return max(asked, computed)
