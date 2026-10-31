# rota

**A duty roster for your AI coding accounts: one terminal board for Claude Code, OpenAI Codex and Antigravity
quotas, built on CCSwap.** A *rota* says who is on duty; this one says which account is, and when the next one takes over.
Per-account usage windows, reset times, whatever the provider discloses about coupons, credits and extra usage,
and conservative account rotation, all in one place. It reuses the accounts you already registered with
CCSwap / antigravity-swap and never creates a credential store of its own.

![Demo board at 150×42 (synthetic accounts and usage)](docs/board-demo.svg)

The same ten demo accounts on an 80×24 terminal, still without scrolling:

![Demo board at 80×24 (synthetic accounts and usage)](docs/board-demo-80x24.svg)

And on a 60×20 one, where every account becomes a single line:

![Demo board at 60×20 (synthetic accounts and usage)](docs/board-demo-60x20.svg)

## Install

Grab the single-file binary for your platform from the [releases page](../../releases) and put it on your `PATH`.
It embeds Python, Textual, CCSwap and antigravity-swap; the machine needs nothing else.

```bash
install -m 755 rota-linux-x86_64 ~/.local/bin/rota
rota --demo board        # synthetic data, touches no real account
rota board               # your CCSwap / aswap accounts
```

From source (Python 3.12+ and [uv](https://docs.astral.sh/uv/)):

```bash
uv sync --locked
uv run rota --demo board
uv tool install .                # global `rota` command
```

Register accounts by logging in with each CLI and saving that login; repeat per account:

```bash
uv run ccswap add          # current Claude Code login
uv run ccswap codex add    # current Codex login
uv run aswap add           # current agy login
```

Or press `n` inside the board: it logs in inside a throw-away profile directory and registers the result without
touching your current login (details [below](#adding-an-account-from-the-board)).

## The board

Auto rotation is **off** by default.

| Key | Action |
| --- | --- |
| `↑` `↓` (`k` `j`) | Select account, wrapping across providers |
| `←` `→` (`h` `l`) | Jump to the next provider's first account |
| `s` / `Enter` | Switch to the selected account (confirmation dialog) |
| `r` | Refresh |
| `a` | Auto rotation on/off, applied to all providers from the next refresh |
| `p` | Antigravity pool (all / Gemini / Claude·GPT): what rotation looks at and which windows the AGY card shows. `all` shows Gemini always and Claude/GPT only once they carry usage |
| `f` | Cycle the filter (All → Claude → Codex → AGY), same as clicking the buttons |
| `n` | Add an account |
| `q` | Quit |

Clicking a card selects it. The filter only changes what is drawn; rotation still covers every provider.
`NO_COLOR` disables colours. Wide terminals get the [Pulse panel](#pulse-panel) on the right.

Each account header carries a **plan badge** (`Ultra` / `Max` / `Pro` / `Plus` / `Ultra Lite` …). Claude's comes from
the `subscriptionType` / `rateLimitTier` fields of the credential CCSwap stores, Codex's from CCSwap's `planType`,
Antigravity's from `loadCodeAssist`'s `paidTier`. Anthropic renamed Max 20x to **Ultra** and Max 5x to **Max** on
2026-10-30 while the credential still says `default_claude_max_20x`; the board shows the new names and keeps
reading price overrides written under the old ones.

### Command line

```bash
rota list                       # one query, same cards as the board, fitted to the terminal width
rota list --json                # normalised readings, schemaVersion=1
rota rotate                     # print the rotation decision, change nothing
rota rotate --provider agy --pool 3p --apply
rota auto --provider claude --threshold 90 --apply
rota switch codex 2             # switch to a specific account
rota prices                     # API rates in use and where they come from
```

`rotate` and `auto` are dry runs without `--apply`. `auto` runs in the foreground; stop it with Ctrl+C.
`--demo` and `--data-dir` go before the subcommand (`rota --demo rotate --apply`). The default poll interval
is 60 s (`board --interval 120`). CCSwap's own per-account cache and back-off are respected, so a refresh is not
necessarily a provider request: `r` re-queries only the accounts CCSwap considers due, and `Nm ago` on a card is
CCSwap's last real measurement.

## Adaptive layout

The goal: **every registered account on one screen, at any terminal size, without scrolling.** On every resize the
board re-plans:

1. **Columns and masonry.** For one to three columns, panels are stacked into the lowest column; among the plans
   that fit every account, the first with at most a fifth of the board left empty wins, then the richest density.
   Only when nothing fits does the shortest plan scroll.
2. **Density.** The plan's base density, raised one step per panel where the column has room.
3. **Details pane.** Spare height shows the selected account's forecast reasoning, usage sparkline and rotation
   verdict; without it the key reason moves to the status line.

| Density | Panel inner width | Card content |
| --- | --- | --- |
| **full** | ≥ 66 cols | header · one line per window (label, bar, decimal %, trend, reset countdown and clock, remaining estimate) · coupon / credit / plan rows |
| **roomy** | ≥ 44 cols | compact lines + benefits in the same row format (shared label column, a bar when there is a limit) + spacing between accounts |
| **compact** | ≥ 44 cols | header with a benefits brief · one line per window (bar, %, trend, countdown, estimate) |
| **dense** | narrower | header · two windows per line (bar, %, countdown); one per line when even that is too wide |
| **micro** | the floor | one line per account: marker, slot, name, then `5h 92%  7d 71%` in the usage colours with the `↯` mark; the balance (`¤ 126`) rides along when a slot is left. Windows flow onto a second line only when they cannot follow the name |

Micro is used only when no richer density fits every account. If even micro does not fit, the toolbar and footer
hide (their keys keep working) to give the board two more rows, and as a last step each panel's round frame
shrinks to a single title rule (`─ Claude Code ───`), which also returns two columns per panel. Only after all
that does the board scroll. Mixed densities are normal: a column with room lifts its own panels one step.

Bars stretch into the spare width and labels shrink with density (`Claude/GPT weekly` ↔ `C/G 7d`). Credits and
coupons use glyphs: `¤` credit balance, `⟲` reset coupons, `+` extra usage, `◈` included credits. Roomy and full
cards show them as rows (`¤ Credits 125.5`); compact and dense cards lift them into the header (`¤ 41,851 · ⟲ 1`),
dropping the plan badge and then shortening the name before giving them up, because the Codex balance matters.

### Reading a bar

```
5 hour ━━━━━━━┃━━━━━┄  92%  ↗12%/h  ↺ 1h59m  ≈11m
```

| Element | Meaning |
| --- | --- |
| `━` / `┄` / `┤` | used / remaining / end cap (always faint, `┫` when full). Amber from 70 %, red from 90 % |
| `┃` pace marker | how much of the window has elapsed. Even use ends the fill here; fill to the right means you are ahead of pace |
| `╎` rhythm tick | the same marker integrated over your own hour-of-week usage of the last 30 days, drawn when it differs by 3 pt or more. A Friday afternoon at 80 % is not "ahead" for someone who rests on weekends |
| `↗12%/h` | growth per hour, a 30-minute EWMA over the last 45 minutes; `↘` right after a reset; omitted when idle or when the line is too narrow (`→ idle` in the details pane) |
| `↺ 1h59m` | time to reset; the full density adds the local clock time |
| `↯ 1h59m` | same slot, but **this cycle began with an off-schedule reset** (below). On lines too narrow for a countdown the `↯` sits right after the percentage |
| `≈11m` | conservative remaining-time estimate (below); `—` when there are not enough samples |

**Off-schedule resets.** Providers sometimes clear a window early: incident clean-ups, coupons, plan changes (a Codex
weekly window going from 86 % to 0 % three days before it was due). Every poll compares a window with its previous
sample; a drop of 5 points or more, observed more than five minutes before the advertised reset, is recorded
(`resets` table, kept 30 days). Until that cycle ends, the card shows `↯` instead of `↺` and the details pane adds
`↯ reset off-schedule 10/28 15:36 · was due 11/02 15:39 · 86% cleared`. Resets at or after the advertised time are
ordinary and are not recorded.

**Accounts without a 5-hour window.** Verified Claude Ultra accounts have had no 5-hour limit since 2026-10-30 and
the usage response simply omits it; some Codex Pro accounts report only the weekly window too. Those cards draw the
weekly row alone and the details pane says `5 hour  no 5-hour window on this account · only the weekly window
applies`. The chain estimate treats any such account with weekly headroom as the one that bridges every gap
(`Chain … · no blackout · #2 has no 5-hour window`).

### Remaining-time estimate

`≈ 11m` is not "even use until the reset" but a conservative reference for *what you have been doing recently*,
computed per account and window and never converted into tokens or requests:

1. Only consecutive observations of the current reset cycle within the last two hours; a gap over 15 minutes or
   a decrease starts a new run.
2. At least 30 minutes and 7 observations, 3 growing intervals and 2 points of total growth.
3. Growth per minute over the growing intervals: the larger of the 90th percentile and the latest three intervals'
   maximum, times 1.25.
4. `(95 − used) / growth`, minus the time since the last observation, floored to minutes.
5. Hidden when the observation is older than five minutes, the query failed, the reset time is unknown or the
   samples are too few; `—` when the result would run past the next reset.

The details pane lists why a number is missing, how many intervals were used and the last two hours of usage.
This is a safety-margined hint, not a guarantee or a confidence interval. Rotation does not use it.

## Pulse panel

Columns stop growing at 72 cells; when 42 or more cells remain, the **Pulse** panel fills them.

| Section | Content |
| --- | --- |
| **Oct 1–18 · billed as API it would be** | Per-request token usage that Claude Code (`~/.claude/projects/**/*.jsonl`), Codex (`~/.codex/sessions/**/*.jsonl`) and Antigravity (`~/.gemini/antigravity-cli/conversations/*.db`) leave on disk, priced at public API rates per model, accumulated since the first of the month: `$7,996 vs $200/mo 40.0×` per provider, the pace for the month, and the top three models |
| **Right now** | One terse row per alert, hidden when nothing fires: `STOP?` (input:output token ratio over 150:1 in the last 30 min while it is night or the 5h window is past 85 %, with the recovery time), `BLACKOUT` (chained rotation still locks every account before the first 5h reset), `ROUTE` (one provider 10 pt ahead of pace while another has headroom), `PRE-WARM` (the active account runs out within five hours and a standby's 5h clock has not started). Roomy panels add API dollars per quota point, cache hit rate (last 30 min vs the 30 before, a 25 pt drop flags a cold context) and the active session's context size, last call, cache TTL and `/compact` saving. Panels under 60 cols or 16 rows keep only the alerts |
| **When you burn it** | 24-bucket histogram of the last seven days' API-equivalent cost by local hour (5h window growth when there is no token log) |
| **API-equivalent $ per day** | the last seven days |

Cards and the details pane gain three more lines:

- **Binding** — which window binds first. From the last week: `weekly window · one full 5h burst costs 20 weekly pt · 0.5 full bursts left (0.25/day until the weekly reset)`.
- **Chain** — how long rotating through every account of a provider lasts at the current EWMA rate, the first 5h reset, and whether there is a blackout gap.
- **Billing** (Codex) — requests **billed to the previous login after a switch**. Codex loads `auth.json` into memory at start and never re-reads it, so sessions created by `codex` processes or an app-server daemon that predate the switch keep billing the old account. The ledger stores each request's `session_meta.creator_account_id` and compares it with the account ids CCSwap keeps per slot: `196 Codex requests since the switch at 19:17 were billed to #1 …, not the active #2 → restart those CLIs`. Claude Code transcripts carry no account id, so this is Codex-only.

### Switch aftercare

Whatever triggers a switch (board, auto rotation, `rota switch`), the post-switch cleanup runs by itself:

- **Codex** keeps the login it read at start-up. If the shared `codex app-server` daemon that Codex registered in
  `app-server-daemon/daemon.pid` is alive and predates the switch, it is restarted with
  `codex app-server daemon restart` (in-flight turns drain first). Without a registered daemon
  (`daemon_auto_start` off, or it exited) nothing runs, because `restart` would start one; the next `codex` command
  reads the new file anyway. The `codex app-server daemon pid-update-loop` updater is not a daemon. Interactive
  sessions are never killed, only counted, and a `node` wrapper, its native binary and helpers such as
  `codex-code-mode-host` count as one session.
- **Claude Code** needs nothing: it re-reads `~/.claude/.credentials.json` for every request (verified 2026-10-19:
  usage moved to the new account within minutes with only pre-switch sessions running).
- **Antigravity** applies the new login from its next session; pre-switch processes are counted.

The result is one status line (`Account switched · Codex app-server daemon restarted (was pid 274675) · 2 Codex
processes started before the switch still hold the previous login until restarted`) plus a `Processes` line in the
details pane while such processes remain. No toasts. `--no-aftercare` disables it; demo mode and non-Linux hosts
skip it quietly. The board never edits Codex or Claude configuration.

### How the ledger works, and its limits

- Transcript files are tailed incrementally by byte offset; only token counts per provider, model and hour go into
  SQLite. Conversation content is read but never stored. The first scan of a week of logs (3 GB) takes about four
  seconds, later refreshes under 0.1 s, in a worker that never blocks the cards.
- Claude: `input / output / cache read / cache write (5m · 1h)` tokens at their own rates; streamed duplicates are
  counted once by `message.id + requestId`. Codex: `last_token_usage` from `token_count` events with the model of
  the preceding `turn_context`. Antigravity: per-request `ModelUsageStats` and model ids from the protobuf generator
  metadata of each conversation database, re-read whole only when a database's mtime or size changed. Prompt blobs
  are never opened.
- **Rates are not hard-coded.** `<data-dir>/prices.local.json` (your overrides) → `<data-dir>/prices.json` (a
  fetched snapshot) → the built-in table, matched by longest model-id prefix. Changing a rate re-prices history,
  since only token counts are stored. Built-in Claude rates follow the official docs (2026-10); OpenAI and Gemini
  rates are **estimates** from public trackers.

  ```bash
  rota prices                      # effective rates for the models in your transcripts and their origin
  rota prices update               # fetch LiteLLM's public price table (the only network egress, explicit)
  rota board --update-prices       # refresh the snapshot at start-up when older than 7 days
  rota prices set gpt-7-x 3 15 0.3 # per-model override: input output [cache_read w5m w1h], USD per 1M
  rota prices plan claude Ultra 180  # subscription price override
  ```

- The "paid" denominator is the plan badge's monthly price. Antigravity's two "Google AI Ultra" tiers are told apart
  by `paidTier.id`: `g1-ultra-lite-tier` → **Ultra Lite** $99.99 (5× Pro), `g1-ultra-tier` → **Ultra** $199.99 (20×).
- Demo mode generates a synthetic ledger instead of reading transcripts.

![Demo at 300×44 with the Pulse panel](docs/board-demo-pulse.svg)

## Adding an account from the board

`n`, pick a provider, and the board hands the terminal over to a login inside a **temporary profile directory**:

| Provider | Login | Registration |
| --- | --- | --- |
| Claude Code | `CLAUDE_CONFIG_DIR=<tmp> claude auth login` | CCSwap `add_account` under the same env |
| OpenAI Codex | `CODEX_HOME=<tmp> codex login` | CCSwap Codex `add_account` under the same env |
| Antigravity | `agy --gemini_dir=<tmp>` (logs in on first run) | `aswap add --from-dir <tmp>` |

CCSwap's and aswap's account stores ignore those variables, so the registration lands in the normal store while
the current logins in `~/.claude`, `~/.codex` and `~/.gemini` stay untouched. The temporary directory, credential
copy included, is deleted afterwards. A non-zero login exit registers nothing. Demo mode adds a fake account.

## What is shown

| Item | Behaviour |
| --- | --- |
| Claude / Codex / AGY | per-account usage bars, time to reset and local clock per window |
| Antigravity | the **Gemini 5h and weekly** windows agy's `/usage` shows, plus the Claude/GPT 5h and weekly pools. Claude/GPT appears on the card only when it carries usage or `p` selects it; the details pane always lists everything |
| Reset coupons | count and first expiry as CCSwap returns them; **read-only**, never spent |
| Credits | balance, included credits and limit status as returned |
| Extra usage | used / limit and currency, kept apart from API balances |
| API-key accounts | shown with a `◇` marker; API billing balances are not looked up |
| Undisclosed / failed | `◌` marker for undisclosed, unreachable or stale readings; unknown is never shown as 0 or unlimited |

**Antigravity's Gemini usage.** The `Gemini Models` group (5 h and weekly) comes from `retrieveUserQuotaSummary`,
and the host agy uses (`daily-cloudcode-pa.googleapis.com`) returns that group **only to requests whose User-Agent
is `antigravity/cli/<version>`**; any other UA gets the Claude/GPT groups alone (verified 2026-10-19 by capturing
agy's own `/usage` request through a local proxy: same token, body and host, different UA). So the board queries
as the agy CLI, with the version from `agy --version` re-read hourly because agy auto-updates, and the numbers
match `/usage`. Accounts without the group fall back to `fetchAvailableModels`' per-model `quotaInfo`, merged into a
single 5-hour pool (`Gemini 5h`, key `gemini-models`); model names from that API are not trusted, only the pool.
Rotation checks that the selected pool has a reading (`gemini-*`, `3p-*` or both) instead of fixed bucket ids.

Percentages and credits are never summed across providers. API keys are shown as a type, never read or logged.
Coupons and credits do not count as headroom for rotation.

## Rotation rules

- Only between accounts of the same provider.
- A decision needs exactly one active account and fresh, healthy readings for the selected pool.
- When the highest relevant window reaches 90 % (default), other accounts are considered.
- A candidate needs every relevant window, at most 80 % used, and the most headroom wins.
- Failed, stale (> 5 min), reset-passed, disabled, quarantined, unswitchable and API-key accounts are excluded.
- Cooldown 5 minutes by default, persisted in SQLite across restarts.
- Readings are refreshed right before the switch; a changed identity or verdict aborts it. A cross-process lock
  prevents duplicate switches.
- Upstream refusals surface verbatim in the status line (e.g. a live `ccswap run` session on the target).
- A failure or timeout may already have changed the login: cooldown applies and the result is marked for checking.
- The provider panel's bottom border shows the current reason (`92% → 34% · most headroom`).

Do not run this together with another CCSwap / aswap auto process. The board's lock does not coordinate other
programs' decisions, and the window between reading and switching is not atomic against outside changes.
Credential writes and platform keyrings are upstream's job. Running CLIs may keep their in-memory login (see
aftercare). Session failover for AGY stays with `aswap run`.

## Storage and extension

History lives in `${XDG_STATE_HOME:-~/.local/state}/rota/history.sqlite3` (WAL mode): hashed account
identities, window usage with observation and reset times, off-schedule reset events, the last switch per
provider, and the token ledger. Samples older than seven days are deleted. The file is created with mode 0600. No
OAuth token or credential file ever enters this database. Account labels and emails do appear in the board and in
`list --json`.

Providers implement `collect()` and `switch()` and can be added through the `rota.providers` entry point;
see [docs/providers.md](docs/providers.md). The single-file binary does not load entry-point plugins.

## Building the binary

```bash
scripts/build-binary.sh            # → build/bin/rota (rota.exe on Windows)
```

The build uses a uv-managed standalone CPython (3.13 by default, `PYTHON=3.12` to change) because conda or system
interpreters drag ICU and libstdc++ along and triple size and start-up time. Dependencies come pinned from
`uv.lock`. A binary runs only on the OS and architecture it was built on; the release workflow builds Linux
(x86_64, arm64), macOS (arm64) and Windows (x86_64) on tags. The AGY backend runs `aswap` as a subprocess, which
the binary provides by re-executing itself as `rota --run-antigravity-swap …` (internal flag). One-file
executables unpack to a temporary directory on start, so they start a little slower than `uv tool install .`.

## Verification

```bash
uv run pytest -q
uv run ruff check src tests
uv build
scripts/build-binary.sh
```

Unit tests, contract tests against the installed CCSwap types and serialisation, and Textual tests with the demo
providers (keys, filters, switching, lock conflicts, and resizing from 80×24 to 220×60 while every account stays on
the board). Real logins, quota APIs, credential switches and macOS / Windows keyrings are exercised only through
daily use, not in CI. Estimates are empty until some history has accumulated; that is expected.

Built on [CCSwap](https://github.com/errhythm/ccswap) 0.38.0 and
[antigravity-swap](https://github.com/hrmasss/antigravity-swap) 0.3.0, both MIT, used as dependencies without
copying their code. Versions and the integration contract are recorded in [docs/upstream.md](docs/upstream.md).
