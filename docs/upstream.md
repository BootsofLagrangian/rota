# Upstream integration

rota owns all three provider backends. Since 0.5.0 they keep accounts in rota's own store (`<store>/cc` and
`<store>/agy`, `ROTA_HOME` to override; see the README) and read only `ROTA_*` variables. The on-disk formats
inherited from upstream are unchanged. rota ships no OAuth client ids or secrets: Codex logins name their client
in their own tokens, Claude Code's id is read from the installed `claude` executable, and agy renews its own tokens.

## Antigravity source attribution

`src/rota/providers/agy/` adapts the credential backends, atomic writes and locking, paths, registry, lifecycle manager,
CLI refresh helpers and quota normalization from **hrmasss/antigravity-swap 0.3.0**.
Reference checkout: `09a75f39f0396237efcc4762931906aef671d2f0`. The code was taken from the installed PyPI
0.3.0 wheel pinned by the previous lockfile (SHA-256
`a491cab3b28c131cf1db04206d04d026572e2f01afd4bff02a42a0eee20818e5`), not a new upstream HEAD.
Its MIT copyright and permission notice is retained in `LICENSES/antigravity-swap.txt`, included in source,
wheel and single-file distributions. The upstream CLI, auto rotation, failover, process views and TUI are omitted.
The version-aware RPC transport was moved from rota's existing provider code.

Compatibility contracts:

- The store lives in `<store>/agy`; `accounts.json` schema 1, `credentials/<slot>.json`, `usage/<slot>.json`, `settings.json`, `sessions/<slot>`
  and `autoswitch_state.json` keep their formats. Unknown registry fields are preserved; invalid/unknown
  registry schemas are refused without overwriting them.
- Store mutations hold the store's `.lock` OS lock and use atomic private writes. Existing aliases,
  mappings, disabled/quarantined flags and temporary limits remain effective. Concurrent auto processes
  are still unsupported: a compatible store lock does not coordinate rotation decisions.
- Identity uses the legacy JWT payload or the newer `id_token_email` field. Credentials retain all raw fields.
  Expired access tokens and HTTP 401 responses renew via `agy models`, once, with isolated session directories
  on file backends. Global keyring refresh restores the previous login in `finally`; when no restorable
  login exists it refuses temporary switching. No OAuth client secret is copied into rota.
- `rota add agy [--from-dir PROFILE]` replaces the registration surface. Board enrollment checks that the
  backend can isolate login before launching agy; global keyrings must register an existing login instead.
- Switches capture the outgoing login, select fresher session credentials, verify with `agy models` when
  enabled, restore rejected logins and persist quarantine even on failure. Switch history remains compatible.
- Quota RPCs use `daily-cloudcode-pa.googleapis.com` and `cloudcode-pa.googleapis.com` and rota's installed-CLI
  User-Agent. Stored quota observations retain their actual measurement time; failed refreshes keep old bars
  with a failed status, so they cannot trigger rotation. The 50-second cache ceiling preserves board refresh
  cadence; a lower `usage.max_age_seconds` setting is honored.
- macOS, Windows and Linux secret-service adapters are retained. Real platform keyrings and live authentication
  are not validated in this Linux development environment; lifecycle regression tests use isolated files and
  simulated CLI/RPC responses.

## Claude / Codex source attribution

`src/rota/providers/claude/` and `src/rota/providers/codex/` adapt **errhythm/ccswap 0.38.0** (reference commit
`27b5b7004ae07b26a1fe1f3304e508c63f5ce8ea`). The lifecycle primitives carved from the same port and shared by
both families live in `src/rota/providers/errors.py` and `locks.py`, and the derived OS helpers (`keychain.py`,
`files.py`, `console.py`, `logs.py`) in `src/rota/system/`. Every derived file keeps the two-line attribution
header. `src/rota/providers/client_ids.py` and `src/rota/system/profiles.py` are rota's own code, not derived
from ccswap, and carry no attribution header. The installed PyPI wheel pinned by the old lockfile was the
source, SHA-256 `18a9d0c1d10556fd0a877a0456af7561d7fdbb7a972735b82fff4b33e1a1c2dc`.
The MIT copyright and permission notice is retained in `LICENSES/ccswap.txt` and included in source, wheel
and single-file distributions.

The port retains the orchestration methods transitively needed for `add_account`, `accounts_snapshot`,
`switch_to` and rota's plan/account-id reads. Credential storage, token refresh, poll policy, usage cache,
transactions, locks, platform paths, migrations and session-credential safety helpers remain together.
CCSwap's standalone CLI, TUI, menubar, auto rotation engines, statusline, session launching/history mirroring,
transfer tools and update/launch-agent machinery are omitted. The copied lifecycle is larger than the original
rough estimate: roughly 14,600 lines including comments/helpers, with about 5,100 in Claude orchestration.
It preserves refresh-token safety rather than replacing the rotation protocol with a new implementation.

Compatibility contracts and rota changes:

- The store lives in `<store>/cc`. Claude keeps
  `sequence.json`, `configs/`, base64 `.enc` credential files, retained predecessors and the unclaimed stash.
  Codex keeps `codex/sequence.json` and `codex/credentials/account-<slot>.json`.
- All backends share the existing store `.lock`. Claude also retains its per-slot consume lock, Claude Code's
  credential/config advisory locks, fingerprint compare-and-swap, persistent poll plans/claims/backoff,
  dead-token strikes and stash/successor adoption. A consumed successor survives a failed backup write.
- Claude active credentials are reconciled with the live store and session profiles; inactive refresh consumes
  the freshest stored generation. Keychain timeout, unreadable and degraded states stay distinct from absence.
  A stale fallback cannot authorize consuming a superseded refresh token.
- Codex identity matches both email and workspace id. Usage still uses the upstream quota/reset-credit endpoints;
  refresh on 401 applies only to inactive stored credentials, under the shared lock. Whole auth documents are
  preserved. A corrupt live file blocks refresh, and mismatched slot credentials are not queried or activated.
  Network timeouts become failed readings instead of aborting the provider. Failed switches restore either
  the prior login document or its absence. Keyring-only configuration is refused before switching. Corrupt metadata is not silently replaced; slot reuse
  invalidates cached quota, and re-registration retains exclusion flags/unknown metadata.
- Inventory and usage normalization keep the `AccountSnapshot`, `UsageEntry` and `account_row` contracts, including
  measurement timestamps, last-good bars and failed status. Coupons/credits/scoped limits remain provider-derived.
- `rota add claude|codex [--from-dir PROFILE]` provides registration. Board enrollment keeps
  `CLAUDE_CONFIG_DIR`, `CLAUDE_SECURESTORAGE_CONFIG_DIR` and `CODEX_HOME` scoped to the login process and registration
  context; it never mutates the shared process environment. Temporary Codex profiles explicitly select file storage.
  Claude registration holds the outer store lock.
- Upstream's legacy-directory and keyring migrations, and with them the Windows `keyring` dependency, were
  dropped in 0.5.0. Live keychain adapters remain platform-specific (macOS Keychain service `rota`); Linux tests simulate macOS keychain timeout/degraded behavior. Physical
  macOS/Windows stores and live authentication were not exercised by this port's automated checks.

Reset coupons are shown only when returned by the provider. AGY banked resets are read from the quota
summary (names from agy 1.6.4; none seen in a real reply yet). No AGY API-billing lookup has been
reverse-engineered.

## Account management in rota 0.4.0

The board offers current-profile registration and isolated sign-in separately (`n`), per-account diagnostics
(`i`) and confirmed saved-account removal (`d`). Collection carries safe error-kind explanations, credential
expiry and retry timestamps into the normalized account model. It never copies raw endpoint errors into the UI.
Removal takes the store lock and Claude consume lock in the same order as refresh, rechecks the selected
identity, commits unregistration before cleanup, preserves the live login and conversation history, and reports
incomplete file cleanup explicitly. A failed registry write leaves stored credentials intact.

## Codex Pro & Edu labels

OpenAI's OAuth JWT (`chatgpt_plan_type`) and `/wham/usage` identify `$500/month` Pro Max accounts as `promax`
(`Pro $500`, compact card badge `Pro+`), generic Pro accounts as `pro` (`Pro`, `$200/month` default), and
`education` / `edu` accounts as `Edu`. Because `ultrafast` rolled out to `sol` models on standard Pro accounts,
`domain/plans.py` and `providers/codex/tiers.py` never probe `/codex/models` or infer billing prices from model speed flags. Card headers render
compact, tier-colored pills (`Pro+`, `Pro`, `Pro-`, `Ultra`, `Ultra-`, `Max`, `Edu`) so column alignment stays tight
across sibling cards, while detail views display full plan names and dollar rates.

An explicit `rotaProTierUsd` field (`100` / `200` / `500`) in a Codex registry row records a user-confirmed price.
Pressing `c` on a Codex Pro card (or running `rota prices account codex SLOT --usd PRICE`) writes it under the
shared store lock; `--clear` removes it. The normal `planType` and credential document remain unchanged.
Re-registration preserves this field only for the same stored identity; removal/slot replacement naturally discard
it. No quota, account switching or token refresh decision depends on price labels.
