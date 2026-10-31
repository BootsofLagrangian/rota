# Upstream integration

Checked against the README and source on 2026-10-17. Reference checkouts:

| Dependency | Version | Commit |
| --- | --- | --- |
| errhythm/ccswap | 0.38.0 | 27b5b7004ae07b26a1fe1f3304e508c63f5ce8ea |
| hrmasss/antigravity-swap | 0.3.0 | 09a75f39f0396237efcc4762931906aef671d2f0 |

At runtime the PyPI distributions pinned in `uv.lock` are used. Before upgrading, re-check these contracts and the
tests that cover them:

- CCSwap `ClaudeAccountSwitcher.accounts_snapshot()` / `CodexAccountSwitcher.accounts_snapshot()`: `AccountSnapshot`
  and `UsageEntry` (`fetched_at`, `last_good`, sentinels, `last_error`).
- CCSwap `json_output.account_row()` / `usage_to_json()`: normalise `fiveHour`, `sevenDay`, `weekly`, `scoped`,
  `resetCredits`, `credits`, `creditAllowance`, `spend`.
- `codex list --json` contains only account metadata in this version, so Codex usage comes from the snapshot API.
- `switch_to(slot, json_output=True)`: credential handling and locking stay in CCSwap; user-facing messages are
  the board's own.
- `python -m antigravity_swap list --json`: `schemaVersion=1`, per account `usageStatus`, `usageAgeSeconds`,
  `usage.{bucketId}.{usedPct,resetsAt}`, `disabled`, `quarantined`, `limitedUntil`.
- `python -m antigravity_swap switch SLOT --json`: `switched`, `verified`.
- An AGY list may capture accounts, update caches and refresh tokens upstream; the board's read path is not a
  promise that the credential lifecycle is file-system read-only.

Reset coupons are shown only when CCSwap actually returns them. No AGY coupon or API-billing lookup has been
reverse-engineered, and session failover is not part of this board.
