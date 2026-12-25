# Maintenance runbook (for agents and people)

Use this when someone asks to **update rota**, or says it **looks wrong** (an account stuck on a red label, a
switch that does not hold, a board that stopped refreshing). The goal is to find the first cause, fix that, and
prove the fix. Do not just clear the symptom.

**Start with `rota doctor`** (`--json` for the full findings). It runs the checks in section 2 and says who fixes
each finding: `rota` (handled automatically), `user` (a person has to act) or `agent` (rota's code needs a change).
For `agent` findings it offers to hand the work to `codex`, `claude` or `agy` (`engine/agents.py`) on a fresh branch in its own worktree
(`~/.cache/rota`), re-runs the tests, lint and identity check itself, and opens a pull request. It never merges.
When you add a row to section 2, add the matching check to `src/rota/engine/doctor.py` too, so the next person
gets it automatically.

**Not sure it is a fault?** Leave a note instead of a fix: `rota report "…"`. Notes are issues in the user's
private repository (`rota notes setup`), so finding and repairing stay separate. Look at `rota notes` before you
start: the symptom may already be explained ("not a problem") or taken. `rota doctor` leaves notes by itself for
what its agent finds odd (`engine/doctor_look.py`), but only with proof quoted from the real board, its readings or rota's log, and after a second
agent failed to refute it. Hold your own notes to that: development work only, seen on the real thing, quoted.
False alarm that was by design? Add a line to `BY_DESIGN` there. Judge display changes on a masked copy of the real
board, before and after: `rota list --replay FILE --width 80` (`engine/replay.py`). Agents misread spacing beside bar
glyphs: settle it by comparing characters, not by asking another agent. `rota notes work` takes one note
(`engine/inbox.py` has the states).

## 1. Rules that always apply

1. **Secrets never leave the machine.** Do not print, log, paste or commit access tokens, refresh tokens, OAuth
   client ids or account emails. Mask them in any output you show (`<uuid>`, `<email>`).
2. **Test data looks fake.** Fixtures use the 4242 test-value convention (`42424242-4242-4242-4242-424242424242`)
   and `@example.test` addresses. Before every commit, grep the staged diff for the machine's real emails and the
   cached Claude client id (`<store>/cc/cache/claude-client.json`). Expect zero hits.
3. **Read before you change.** Diagnose with read-only commands first (section 3). Change one thing at a time.
4. **Never stop the user's interactive sessions** (`claude`, `codex`, `agy`) without asking. Show the pids, start
   times and working directories, and let the user decide.
5. **Never edit another tool's config** (Claude Code, Codex or agy settings). rota only writes its own store and
   the login it switches.
6. **Never install over a running board.** Use `scripts/install-local.sh` (section 5).
7. **Stop every writer before you copy a store.** Claude refresh tokens are single use. An old process that
   still writes a store will spend a token and kill the copy.

## 2. Symptom → cause → fix

Start from the first failure in the log, not the latest. A 429 is often only the result of earlier failures.

| What you see | Most likely first cause | Confirm with | Fix |
|---|---|---|---|
| Claude rows say `login expired`, or ask for sign-in after every `/login` | Claude Code changed how it stores its OAuth client id, so rota cannot refresh saved logins | `rota-cc.log`: "no installed Claude Code executable reveals its OAuth client id"; `claude --version` changed recently | Find the new layout in the binary (search near `oauth/code/success`). Add a pattern to `_CLAUDE_ID` in `providers/client_ids.py`, bump `SCAN_VERSION`, add a test with 4242 values |
| `backing off · retry 42m` (HTTP 429) on several Claude rows | Repeated failed fetches (often the 401s above) used up the usage endpoint's hourly budget | The log lines before the first `http-429` | Fix the first cause. Do not force refreshes: probing does not shorten the block. It clears by itself |
| The AGY active account changes back after a switch; status says "an agy session started before the last switch wrote its login back" | An `agy` process started before the switch renews its token about hourly and writes its own login to `~/.gemini` | `ps -eo pid,lstart,args` for `agy` processes older than the last switch; `token refreshed` lines in `~/.gemini/antigravity-cli/log/` | Ask the user to restart those sessions. rota follows the live login and does not fight over the file |
| The board stopped refreshing; `zlib.error ... incorrect header check` in the log | rota was reinstalled by copying over the folder of a running board | Traceback through `pyimod01_archive.py` | Restart the board. Install with `scripts/install-local.sh` from now on |
| The AGY card lost its `Gemini 5h` / `Gemini weekly` rows after an agy update | The quota API returns the Gemini group only for agy's own `antigravity/cli/<version>` User-Agent | Compare `agy -p /usage` with the board; check `agy --version` | Update how `agy_rpc` builds its User-Agent; keep the fallback version current |
| The Antigravity card says "No accounts registered" or "Active account is ambiguous" right after `/logout` and a new sign-in in agy | agy 1.6.1+ unified sign-in: it deletes `antigravity-oauth-token`, writes `antigravity-oauth-token-unified` and an empty `-unified-session` marker, and reads only the unified file while the marker exists | `ls ~/.gemini/antigravity-cli/`; `unified_oauth.go` lines in `~/.gemini/antigravity-cli/log/` | `paths.live_token_file` follows the marker. If agy changes the layout again, re-test which file `agy --gemini_dir=<tmp> models` reads for each combination of files |
| An AGY row stays on `lookup failed` (usage error `empty`) after a unified sign-in in agy | The unified sign-in uses another OAuth client. `loadCodeAssist` returns no Code Assist project for it unless the request carries `X-Aicode-Account-Track` (the login's `auth_method`), so there is no quota to ask for | `<store>/agy/usage/<slot>.json` (`"error": "empty"`); `agy -p /quota` still prints quota | `agy_rpc` sends the header. If it breaks again, capture `agy -p /quota` through a local proxy (`mitmdump`, `HTTPS_PROXY`, `SSL_CERT_FILE`) on a copy of the login in a temporary `--gemini_dir`, then delete the capture |
| A Codex row says `login expired` or `sign in again` on one machine while the same account works on another | Its saved login was copied from the other machine. Codex refresh tokens are single use, so the first renewal on either side kills the other copy | `last_refresh` in each machine's `auth.json` (never print the tokens) | `codex login` on the machine where it fails, then `rota add codex`. Never copy a Codex login between machines |
| Codex still uses the old account after a switch | The `codex app-server` daemon keeps the login it started with | Details pane: "processes started before the switch" | Aftercare restarts only the daemon registered in `daemon.pid`. Never start a daemon that is not running |
| The board dies with `UnicodeDecodeError … in _run_input_thread` | The terminal sent a legacy X10 mouse report (`ESC [ M` + 3 raw bytes) and Textual decodes input as strict UTF-8 | the byte and its position in the traceback: position 3–5 is the report | `ui/terminal_input.py` drops such bytes (2026-12-24, Textual 8.2.8) |
| Pulse dollar amounts look off for a new model | The API price table is old or was never fetched; Pulse no longer shows its age | `rota doctor` (`prices-stale`), `rota prices` | `rota prices update` (the only network fetch, so rota never runs it by itself) |

If none of these match, collect the facts in section 3 and write a new row here once you find the cause.

## 3. Where to look (read only)

| What | Where |
|---|---|
| What rota sees right now | `rota list` and `rota list --json` (statuses, `diagnostic`, `retry_at`, `notice`) |
| Claude/Codex lifecycle log | `<store>/cc/rota-cc.log` (store = `$ROTA_HOME`, default `~/.local/share/rota`) |
| Antigravity store | `<store>/agy/` (`accounts.json`, `credentials/`, `usage/`, `autoswitch_state.json` = switch log) |
| Board history and switch times | `~/.local/state/rota/history.sqlite3` (tables `switches`, `snapshot`) |
| agy's own logs | `~/.gemini/antigravity-cli/log/cli-*.log` |
| Installed build | `~/.local/lib/rota` → `~/.local/lib/rota-releases/<stamp>`; `rota -V` |
| Processes | `ps -eo pid,lstart,tty,args`; `readlink /proc/<pid>/cwd` |

## 4. Fix procedure

1. Reproduce the symptom with section 3 commands and note the first failing log line.
2. Make the smallest fix at the cause. Comments explain why, with the evidence (version, date, log line).
3. `uv run pytest -q`, `uv run ruff check .` and `uv run ruff format --check .` must all pass. Add a regression
   test with fake values.
4. Grep the staged diff for real identities (rule 2).
5. `scripts/build-binary.sh`, then `scripts/install-local.sh`.
6. Check with `rota list`: the symptom is gone and nothing else got worse.
7. Commit. The message states the cause, the fix and the evidence. Push only when asked.
8. If the cause was new, add a row to section 2.

## 5. Installing

`scripts/build-binary.sh && scripts/install-local.sh`. Each install gets its own
`~/.local/lib/rota-releases/<stamp>` directory, and `~/.local/lib/rota` is a symlink switched in one rename. A
board that is still open keeps running its old files. Restart it to pick up the new build. The three newest
releases are kept.

## 6. Writing messages on the board

Board text follows the conventions of aircraft crew alerting (FAA AC 25.1322-1: warning, caution, advisory) and
of controlled maintenance language (ASD-STE100). A message is read in a glance by someone busy with other work.

**Dark board.** When everything is normal, show nothing. An alert must say something the cards do not
already show: a spent window or a provider ahead of pace is visible on its card, so it is not an alert. Things
rota handles by itself get at most one status line, in the past tense ("Codex app-server daemon restarted").
Never a popup.

**Levels.** Each level has one meaning and one color, and only that color.

| Level | Meaning | Style | Examples |
|---|---|---|---|
| Warning | Act now, or work stops soon | `ALERT_BAD` (red) | `SLOW DOWN`, `sign in again` |
| Caution | Act soon | `ALERT_WARN` / `WARN` (amber) | `BLACKOUT`, `login expired`, `backing off` |
| Advisory | Useful now, act when convenient | `ALERT_ROUTE` / `ALERT_OK` | `PRE-WARM`, `CACHE COLD` |
| Status | No action | muted | `stale · 3m ago`, cost rows. Status never goes under an alert heading |

**Shape.** `TAG  who · what (with a number) → what to do · when`

- *Who* comes first: provider and slot (`Antigravity #2`), never "an account".
- *What* is one fact, with a number and a unit (`5h window at 99%`). Do not repeat a number the
  cards already show (pace, reset countdown); name the state instead (`ahead of pace`).
- *What to do* is an imperative verb (`pause`, `send one request on #3`, `sign in again`). If rota is already doing
  something about it, say what rota is doing (`backing off · retry 42m`).
- *When* gives a clock time for events (`resets 21:00`) and a countdown for waits (`retry 42m`).
- Report the cause, not each consequence. One login failure is one message, not a 401 line plus a 429 line.
- Two facts with different subjects go in two rows. Do not join them in one sentence that implies one causes
  the other.

**Words.** One word, one meaning, everywhere: card header, Running now, account details, `rota list`.

| Word | Means only |
|---|---|
| active | the login a new session of that CLI would use right now |
| stale | the last good reading is older than its freshness limit |
| login expired | rota could not renew the saved login. rota will retry; sign in again if it stays |
| sign in again | only a new sign-in fixes this |
| backing off | rota is waiting before it asks again, longer after each failure (75 min at most) |
| lookup failed | the request failed for another reason (network, timeout). Retried automatically |
| ahead of pace | a window is being used faster than an even spread to its reset |
| new tokens | input, output and cache writes: everything except cache reads |

Do not show raw codes (`relogin_required`, `http-401`) or internal jargon on the board. Put them in
account details, after the plain sentence.
