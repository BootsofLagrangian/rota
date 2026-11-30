# Adapted from CCSwap 0.38.0 (MIT), Copyright (c) 2026 Onur Cetinkol.
# See LICENSES/ccswap.txt and docs/upstream.md.

"""Usage collection for ``ClaudeAccountSwitcher``.

``accounts_snapshot``, poll-policy inputs, the per-account fetches (staggered,
threaded) and their usage-store entries, and the post-fetch polling plans.
Composed into the switcher as ``UsageMixin``.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from rota.providers.claude import oauth
from rota.providers.claude.credentials.store import (
    looks_like_api_key,
)
from rota.providers.claude.rows import (
    USAGE_API_KEY,
    USAGE_KEYCHAIN_UNAVAILABLE,
    USAGE_NO_CREDENTIALS,
    USAGE_RELOGIN_REQUIRED,
    USAGE_TOKEN_EXPIRED,
)
from rota.providers.claude.settings import (
    effective_model_names,
    gate_thresholds,
    load_settings,
    parse_window_selection,
    settings_path,
)
from rota.providers.claude.snapshot import (
    AccountSnapshot,
    AccountsSnapshot,
)
from rota.providers.claude.usage import cadence as poll_policy
from rota.providers.claude.usage.store import (
    FetchRecord,
    UsageEntry,
    with_sentinel,
)
from rota.providers.errors import (
    LockError,
)

# Delay between successive usage-request launches in one collect pass, so N
# accounts never burst the shared usage endpoint from one IP in the same
# instant (request hygiene; see issue #85).
_FETCH_STAGGER_S = 0.25


class UsageMixin:
    """Collecting usage across all stored accounts."""

    # -- public accessors for session mode (rota.providers.claude.session) ---------

    # -- public accessors for the auto-switch engine -----------------------

    def accounts_snapshot(self, fetch: set[str] | None = None, *, force: bool = False) -> AccountsSnapshot:
        """One-pass structured snapshot of every managed account, for the TUI.

        Metadata, active-slot detection, and usage entries all come from a
        single ``_build_accounts_info`` + ``_collect_usage_entries`` pass, so
        the view is coherent — two separate calls could interleave with other
        collectors and disagree about the active slot or freshness. ``fetch``
        has ``_collect_usage_entries`` semantics: ``None`` makes every stale
        account eligible; a set restricts which accounts *may* be fetched
        this pass.
        """
        accounts_info = self._build_accounts_info()
        entries = self._collect_usage_entries(accounts_info, fetch=fetch, force=force)
        seq_data = self._get_sequence_data() or {}
        active_number: str | None = None
        accounts: list[AccountSnapshot] = []
        for num, email, org_name, org_uuid, is_active, _creds, alias in accounts_info:
            n = str(num)
            if is_active:
                active_number = n
            accounts.append(
                AccountSnapshot(
                    number=n,
                    email=email,
                    org_name=org_name,
                    org_uuid=org_uuid,
                    is_active=is_active,
                    kind=self._account_kind(n),
                    switchable=self._account_is_switchable(n),
                    usage=entries[n],
                    alias=alias,
                    disabled=self._disabled_from_data(seq_data, n),
                )
            )
        return AccountsSnapshot(
            active_number=active_number,
            accounts=tuple(accounts),
            taken_at=self._usage_store.clock(),
        )

    def _load_poll_inputs(
        self,
    ) -> tuple[float, tuple[str, ...], tuple[str, ...], dict[str, float]]:
        """Threshold, model names, account windows, and per-gate overrides.

        The hosting engine's pin wins when present; otherwise the settings
        file, reloaded only when it changes (one stat per pass). Model names
        include ``autoswitch.modelThresholds`` so a Fable gate is visible to
        cadence and to the 429-stale trust bound, not only to the engine.
        """
        if self._poll_inputs_override is not None:
            threshold, models, windows = self._poll_inputs_override
            return threshold, models, windows, dict(self._poll_gate_overrides or {})
        path = settings_path(self.backup_dir)
        try:
            mtime: float | None = path.stat().st_mtime
        except OSError:
            mtime = None
        if self._poll_inputs_cache is not None and self._poll_inputs_cache[0] == mtime:
            return self._poll_inputs_cache[1]
        loaded = load_settings(self.backup_dir)
        inputs = (
            loaded.threshold,
            effective_model_names(loaded),
            parse_window_selection(loaded.windows),
            gate_thresholds(loaded).overrides,
        )
        self._poll_inputs_cache = (mtime, inputs)
        return inputs

    def _poll_policy_inputs(self) -> tuple[float, tuple[str, ...], tuple[str, ...]]:
        """Threshold + configured model names + account-window selection for
        poll planning: the hosting engine's pinned values when present, else
        the settings file (reloaded only when it changes — one stat per
        pass)."""
        threshold, models, windows, _gates = self._load_poll_inputs()
        return threshold, models, windows

    @staticmethod
    def _disabled_from_data(data: dict, account_num: str) -> bool:
        """Whether a slot is flagged out of rotation in already-loaded data."""
        record = data.get("accounts", {}).get(str(account_num))
        return bool(record and record.get("disabled"))

    def _build_accounts_info(self) -> list[tuple[int, str, str, str, bool, str, str]]:
        """Build per-account (num, email, org_name, org_uuid, is_active, creds, alias).

        Shared by list_accounts and the usage-aware switch helpers so the active
        slot is detected and credentials are read in exactly one place. The
        active account's credentials come from Claude Code's live store; every
        other slot reads its backup copy.
        """
        data = self._get_sequence_data_migrated() or {}
        current_identity = self._get_current_account()

        # Find active account number by (email, organizationUuid) composite key
        active_num = None
        if current_identity is not None:
            current_email, current_org_uuid = current_identity
            active_num = self._find_account_slot(data, current_email, current_org_uuid)

        accounts_info: list[tuple[int, str, str, str, bool, str, str]] = []
        # Reset each build; set below only when the active slot's OAuth Keychain
        # read failed with no fallback. Read by _static_usage_sentinel (main
        # thread writes it here before the fetch pool starts → no data race).
        self._record_active_verdict(None)
        for num in data.get("sequence", []):
            account = data.get("accounts", {}).get(str(num), {})
            email = account.get("email", "unknown")
            org_name = account.get("organizationName", "") or ""
            org_uuid = account.get("organizationUuid", "") or ""
            alias = account.get("alias", "") or ""
            is_active = str(num) == active_num

            if is_active:
                active = self._read_active_credentials()
                creds = active.value or ""
                self._record_active_verdict(active)
            else:
                creds = self._read_account_credentials(str(num), email)

            accounts_info.append((num, email, org_name, org_uuid, is_active, creds, alias))
        return accounts_info

    def _static_usage_sentinel(self, account_info: tuple[int, str, str, str, bool, str, str]) -> str | None:
        """Sentinel state derivable without any network call, or ``None``.

        Re-derived on every collect pass (never persisted), so it can't
        outlive the condition that produced it.
        """
        num, email, _, _, is_active, creds, _alias = account_info
        if looks_like_api_key(creds):
            # Managed API-key account: no subscription quota to fetch.
            return USAGE_API_KEY
        if not creds or not oauth.extract_access_token(creds):
            if is_active and (self._active_keychain_unavailable or self._active_read_unreadable):
                return USAGE_KEYCHAIN_UNAVAILABLE
            if not is_active and self._read_account_credentials_ex(str(num), email)[1]:
                # THIS slot's own read, not the process flag — which one
                # slot's clean read erased for every other slot. Measured with
                # every read denied and a real backup on slot 2:
                #
                #     before   slot2='no credentials'   slot9='no credentials'
                #     after    slot2='keychain unavailable'
                #
                # "no credentials" sends the user to re-add a slot that has one
                # — the dead end 41313b9 removed from three other sites.
                return USAGE_KEYCHAIN_UNAVAILABLE
            return USAGE_NO_CREDENTIALS
        # An expired active token is no longer a static state: the fetch path
        # refreshes it under Claude Code's own lock protocol (owner or not),
        # so the collect pass must reach it rather than short-circuit here.
        # USAGE_TOKEN_EXPIRED now only surfaces from the fetch path itself
        # (unattributable lineage, dead lineage, lock contention, failed
        # persist) — states that genuinely need the autoswitch ladder.
        return None

    def _fetch_account_usage(
        self,
        account_info: tuple[int, str, str, str, bool, str, str],
        rejected_fp: str | None = None,
    ) -> FetchRecord:
        """One network fetch for one account. Never raises. ``rejected_fp``
        is the row's refused-credential stamp, if any."""
        num, email, _, org_uuid, is_active, creds, _alias = account_info

        # The active/default account owns the live credential — route it
        # through the locked-refresh path (refreshes an expired token under
        # Claude Code's own lock protocol, owner or not).
        if is_active:
            return self._fetch_active_usage(str(num), email, creds, org_uuid)

        from rota.providers.claude.session import (
            read_session_credentials,
            session_identity_drifted,
        )

        has_live_session = bool(self._live_session_pids(str(num), email))

        # A session profile supersedes the backup copy as this account's
        # credential truth: claude rotates the token family inside the profile
        # and the backup only catches up once the session exits (adopted
        # below), so while one is live the backup's refresh token is a
        # consumed generation the server 401s forever — usage would silently
        # freeze at the last pre-session measurement. Fetch with the profile's
        # newest credential, strictly read-only (is_active=True: no refresh,
        # no persist): rotating the profile's family here would log the live
        # claude out the same way.
        session_dir = self._session_dir(str(num), email)
        session_creds = read_session_credentials(session_dir)
        if session_creds and session_identity_drifted(session_dir, email, org_uuid):
            # An in-session /login re-pointed the profile at a different
            # account; fetching with its credential would record THAT
            # account's usage under this slot's label. The profile no longer
            # holds this slot's token family, so the backup below is both the
            # right identity and safe to refresh — treat the slot as not
            # session-owned for this fetch.
            self._logger.debug(
                f"Session profile for account {num} is logged in as a "
                f"different account; fetching usage from the backup credential"
            )
            session_creds = None
            has_live_session = False
        if session_creds and not has_live_session:
            # The session has exited, so its family is nobody's to rotate but
            # the store's: adopt the profile head into the backup (which is a
            # consumed generation until then) and take the idle path below,
            # refresh included, on that credential. A profile already on the
            # backup's generation, or behind a fresh re-login in the backup,
            # needs no adoption and takes the same path on the backup. An
            # adoption refused for any other reason (lock contention, a
            # session record that could not be read) leaves both copies as
            # they were.
            try:
                if self._adopt_session_credential(str(num), email, org_uuid):
                    creds = session_creds
            except LockError:
                pass
            session_creds = None
        if session_creds:
            session_oauth = oauth.extract_oauth_data(session_creds)
            if session_oauth and session_oauth.get("accessToken"):
                # The live claude refreshes lazily on its next API call;
                # requesting now would just 401 (same rule as the owned
                # active account in _fetch_active_usage).
                if oauth.is_oauth_token_expired(session_oauth.get("expiresAt")):
                    return FetchRecord(sentinel=USAGE_TOKEN_EXPIRED)
                return self._read_only_fetch(str(num), email, session_creds, rejected_fp)

        if has_live_session:
            # No profile credential to read (wiped under the session, or
            # unreadable): the backup copy serves read-only, and once the
            # live claude has rotated past it the server refuses it for
            # good. An expired copy is known refused without asking.
            backup_oauth = oauth.extract_oauth_data(creds) or {}
            if oauth.is_oauth_token_expired(backup_oauth.get("expiresAt")):
                return FetchRecord(sentinel=USAGE_TOKEN_EXPIRED)
            return self._read_only_fetch(str(num), email, creds, rejected_fp)

        outcome = oauth.try_fetch_usage_for_account(
            str(num),
            email,
            creds,
            is_active=False,
            refresh_via=self.consume_backup_grant,
        )
        return FetchRecord(
            usage=outcome.usage,
            error=outcome.error,
            retry_after_s=outcome.retry_after_s,
            struck_fp=outcome.struck_fp,
        )

    def _read_only_fetch(self, num: str, email: str, creds: str, rejected_fp: str | None) -> FetchRecord:
        """A fetch with a live session's credential, which rota must never
        refresh. A 401 is the live claude having rotated past the copy we
        hold, and it renews on its own next call, so the slot is expired
        rather than failing; the refused token is stamped on the row so no
        pass asks again until the credential has changed. Every other error
        keeps its identity, a 429 above all, since that budget is the
        account's."""
        stamp = oauth.access_token_fingerprint(creds)
        if stamp is not None and stamp == rejected_fp:
            return FetchRecord(sentinel=USAGE_TOKEN_EXPIRED)
        outcome = oauth.try_fetch_usage_for_account(num, email, creds, is_active=True)
        if outcome.error == "http-401":
            return FetchRecord(sentinel=USAGE_TOKEN_EXPIRED, rejected_fp=stamp)
        return FetchRecord(
            usage=outcome.usage,
            error=outcome.error,
            retry_after_s=outcome.retry_after_s,
        )

    def _run_usage_fetches(
        self,
        infos: list[tuple[int, str, str, str, bool, str, str]],
        entries: dict[str, UsageEntry] | None = None,
    ) -> dict[str, FetchRecord]:
        """Fetch the given accounts in parallel, staggering request starts so
        N accounts never hit the endpoint in the same instant. ``entries``
        is the pre-fetch snapshot, for each row's refused-credential stamp."""

        def fetch_one(
            idx_info: tuple[int, tuple[int, str, str, str, bool, str, str]],
        ) -> tuple[str, FetchRecord]:
            idx, info = idx_info
            if idx and _FETCH_STAGGER_S:
                time.sleep(idx * _FETCH_STAGGER_S)
            num = str(info[0])
            entry = entries.get(num) if entries else None
            return num, self._fetch_account_usage(info, entry.rejected_fingerprint if entry else None)

        with ThreadPoolExecutor() as executor:
            return dict(executor.map(self._with_active_verdict(fetch_one), enumerate(infos)))

    def _collect_usage_entries(
        self,
        accounts_info: list[tuple[int, str, str, str, bool, str, str]],
        fetch: set[str] | None = None,
        *,
        scheduled: bool = False,
        force: bool = False,
    ) -> dict[str, UsageEntry]:
        """Store-backed usage collection: one :class:`UsageEntry` per account.

        ``fetch=None`` (on-demand callers: ``rota list``, switch
        strategies, the board) makes every account a candidate but respects
        the persisted poll plans; the auto engine passes an explicit set whose
        members may beat the serve TTL when their plan says so (urgent
        cadence) or, unless ``scheduled`` is set, when escalation needs them
        fresh. Final eligibility —
        freshness, backoff, claims, plans — is decided atomically by
        ``UsageStore.reserve``, so concurrent collectors can never
        double-fetch a slot. After each successful fetch the adapted cadence
        is persisted (``_persist_poll_plans``), making every surface inherit
        the same plan. A failed fetch only updates the entry's error/backoff
        fields, so the last-good measurement keeps being served
        (stale-on-error).
        """
        store = self._usage_store
        identities = {
            str(num): (email, org_uuid or "")
            for num, email, _org_name, org_uuid, _active, _creds, _alias in accounts_info
        }
        info_by_num = {str(info[0]): info for info in accounts_info}
        # Scoped-window models so the 429-stale trust bound honors per-model
        # (e.g. Fable) resets, matching the poll planner's window view. The
        # trust bound deliberately keeps the full 5h/7d view regardless of
        # autoswitch.windows: whether cached data is still fresh is
        # objective and must not move with that preference, and this
        # collector also backs `rota list`, the board and the manual switch
        # strategies, none of which the setting scopes.
        _threshold, models, _account_windows = self._poll_policy_inputs()
        sentinels: dict[str, str] = {}
        for num, info in info_by_num.items():
            static = self._static_usage_sentinel(info)
            if static is not None:
                sentinels[num] = static

        entries = store.entries(identities, models)
        # Dead refresh-token lineage: quarantine. Surfacing the sentinel here both
        # drives the "re-login needed" display and (via ``num not in sentinels``
        # below) stops the endless fetch loop that would otherwise 401/429 forever.
        for num in info_by_num:
            if num in sentinels:
                continue
            entry = entries[num]
            _i = info_by_num[num]
            if self._entry_token_dead(entry, num, _i[1], _i[5], _i[4]):
                sentinels[num] = USAGE_RELOGIN_REQUIRED
            elif entry.auth_dead_strikes and entry.token_dead():
                # Struck, but no stored source still matches the condemned
                # generation — the fingerprint healed the verdict.
                # Clear the stale strike ROW too: display and fetch
                # eligibility (_row_eligible gates on the raw count) must
                # agree, or the slot silently freezes at last-good.
                self._usage_store.clear_dead_token([num], {num: identities[num]})
                entries = store.entries(identities, models)
        requested = [num for num in info_by_num if num not in sentinels and (fetch is None or num in fetch)]
        if fetch is None:
            # Repair reset-parked plans written by releases that stopped
            # polling exhausted accounts until their advertised reset. The
            # store recognizes that impossible deadline shape under the same
            # lock that installs the claim, so a concurrent valid replan is
            # never bypassed.
            claims = store.reserve(
                requested,
                identities,
                respect_plans=True,
                repair_overslept=True,
                force=force,
            )
        else:
            claims = store.reserve(
                requested,
                identities,
                respect_plans=False,
                repair_overslept=scheduled,
                force=force,
            )
        # An expired ACTIVE credential that cannot reach the fetch path (and
        # its locked refresh) this tick — failure backoff, a concurrent
        # collector's claim, poll-plan gate — must still surface the expired
        # state so the auto engine idle-holds instead of counting the gap
        # toward a spurious failover (Finding 2). When the gate lifts, the
        # fetch path refreshes the token and the sentinel clears itself.
        now = store.clock()
        for num, info in info_by_num.items():
            if num in sentinels or not info[4]:  # info[4] = is_active
                continue
            if num in claims:
                continue  # the fetch path will handle (or sentinel) it now
            if entries[num].held(now):
                # Held for another machine's reading (an imported usage reading):
                # that reading, not this token's refresh, is what the row is
                # waiting on, and it stays decision-trusted, so there is no
                # gap to idle-hold over. The fetch path refreshes the token
                # once the hold lapses.
                continue
            active_oauth = oauth.extract_oauth_data(info[5])
            if active_oauth and oauth.is_oauth_token_expired(active_oauth.get("expiresAt")):
                sentinels[num] = USAGE_TOKEN_EXPIRED

        if claims:
            pre = entries
            records = self._run_usage_fetches([info_by_num[num] for num in claims], pre)
            plans = self._plans_after_fetch(records, pre, info_by_num)
            accepted = store.record(records, identities, claims, plans)
            accepted_records = {num: record for num, record in records.items() if num in accepted}
            for num, record in accepted_records.items():
                if record.sentinel is not None:
                    sentinels[num] = record.sentinel
            entries = store.entries(identities, models)
            # A fetch that just returned invalid_grant advances the strike to the
            # dead threshold. The pre-fetch quarantine scan above couldn't see it,
            # so surface "re-login needed" in *this* pass instead of leaving the
            # slot looking merely refresh-failed until the next refresh notices.
            for num in accepted:
                _i = info_by_num[num]
                if self._entry_token_dead(entries[num], num, _i[1], _i[5], _i[4]):
                    sentinels[num] = USAGE_RELOGIN_REQUIRED

        return {num: with_sentinel(entries[num], sentinels.get(num)) for num in info_by_num}

    def _entry_token_dead(
        self,
        entry: UsageEntry,
        num: str,
        email: str,
        stored: str,
        is_active: bool,
    ) -> bool:
        """Fingerprint-bound dead verdict against EVERY stored source.

        For an idle slot ``info[5]`` is the backup, the only source a strike
        can bind to. The ACTIVE slot has two stored sources — ``info[5]`` is
        the LIVE credential, but ``_fetch_active_usage``'s recovery branch
        legitimately POSTs (and binds the strike to) the slot BACKUP.
        Comparing the strike only against the live bytes mis-heals it on
        every pass whenever the two lineages differ — the strike/heal/re-POST
        loop that keeps a dead backup out of quarantine forever. The strike
        holds while ANY stored source still matches the struck generation.
        """
        if entry.token_dead(stored_fp=oauth.credential_fingerprint(stored)):
            return True
        if not is_active:
            return False
        backup, unreadable = self._read_account_credentials_ex(num, email)
        if unreadable:
            # The second source cannot be seen, so "no stored source matches
            # the struck generation" is unproven — and the caller's `elif`
            # spends that answer on `clear_dead_token`, which zeroes
            # authDeadStrikes AND struckFingerprint in the PERSISTED store.
            # One momentary lock would un-quarantine a genuinely dead account
            # permanently and resume POSTing its dead grant. Holding the
            # strike costs one pass of "re-login needed" on a row that
            # already took AUTH_DEAD_STRIKES invalid_grants; erasing it costs
            # the quarantine itself.
            #
            # Gated on an actual strike existing (``entry.token_dead()``, no
            # ``stored_fp`` — we can't verify which generation, so this only
            # asks whether the count itself has reached threshold): the
            # first check above already proved the LIVE credential doesn't
            # carry the struck generation, so a row with zero strikes has
            # nothing to hold — an unreadable backup on an otherwise-healthy
            # account must not manufacture "re-login needed" out of nothing.
            return entry.token_dead()
        return bool(backup) and entry.token_dead(stored_fp=oauth.credential_fingerprint(backup))

    def _plans_after_fetch(
        self,
        records: dict[str, FetchRecord],
        pre: dict[str, UsageEntry],
        info_by_num: dict[str, tuple],
    ) -> dict[str, tuple[float | None, float | None]]:
        """Build successful-fetch cadence updates for atomic outcome commit.

        Failures are paced by the store's backoff and keep their past-due plan
        for when the backoff lifts.
        """
        now = self._usage_store.clock()
        # Cadence planning deliberately keeps the full 5h/7d view regardless
        # of autoswitch.windows: excluding a window here would make polling
        # itself blind to it, not just the switch decision, and users can
        # still see the ignored window's usage in `rota list`.
        threshold, models, _account_windows, gate_overrides = self._load_poll_inputs()
        plans: dict[str, tuple[float | None, float | None]] = {}
        for num, rec in records.items():
            if rec.sentinel is not None or rec.error is not None:
                continue
            before = pre.get(num)
            recent_429 = before is not None and before.recent_429(now)
            plans[num] = poll_policy.plan_after_fetch(
                prev_interval_s=before.poll_interval_s if before else None,
                prev_usage=before.last_good if before else None,
                new_usage=rec.usage,
                is_active=bool(info_by_num[num][4]),
                threshold=threshold,
                models=models,
                recent_429=recent_429,
                now=now,
                gate_thresholds=gate_overrides or None,
            )
        return plans

    def _replan_new_active(self, number: str, email: str, org_uuid: str) -> None:
        """Pull the just-activated account's poll plan to the active floor.

        Its stored plan was computed while it was an idle candidate and may
        wait up to CANDIDATE_MAX_INTERVAL_S — too slow for the account whose
        usage is about to move. The deadline anchors on the last measurement
        (an already-old one comes due immediately, a never-measured account
        is left plan-less so nothing blocks its first fetch), and the next
        poll is only ever pulled earlier, never pushed later. Best-effort by
        contract: the switch this rides on has already committed, so a cache
        hiccup here must not surface as a switch failure."""
        try:
            identities = {number: (email, org_uuid or "")}
            now = self._usage_store.clock()
            # No models needed: only fetched_at/next_poll_at is read here.
            entry = self._usage_store.entries(identities).get(number)
            if entry is None or entry.fetched_at is None:
                return
            next_poll = max(now, entry.fetched_at + poll_policy.MIN_INTERVAL_S)
            if entry.next_poll_at is not None and entry.next_poll_at <= next_poll:
                return
            self._usage_store.set_poll_plan({number: (next_poll, poll_policy.MIN_INTERVAL_S)}, identities)
        except Exception as e:
            self._logger.warning(f"Post-switch poll re-plan failed (switch itself succeeded): {e}")
