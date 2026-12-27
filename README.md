# rota

**A duty roster for your AI coding accounts: one terminal board for Claude Code, OpenAI Codex and Antigravity
quotas.** A *rota* says who is on duty; this one says which account is, and when the next one takes over.
Per-account usage windows, reset times, whatever the provider discloses about coupons, credits and extra usage,
and conservative account rotation, all in one place. rota registers, refreshes and switches the saved logins
itself.

![Demo board at 150×42 (synthetic accounts and usage)](docs/board-demo.svg)

The same ten demo accounts on an 80×24 terminal, still without scrolling:

![Demo board at 80×24 (synthetic accounts and usage)](docs/board-demo-80x24.svg)

And on a 60×20 one, where all ten accounts remain visible:

![Demo board at 60×20 (synthetic accounts and usage)](docs/board-demo-60x20.svg)

## Install

Grab the archive for your platform from the [releases page](../../releases). It is a self-contained folder that
embeds Python, Textual and all three provider backends; besides it you only need the CLIs you actually use
(`claude`, `codex`, `agy`).

```bash
mkdir -p ~/.local/lib ~/.local/bin
tar -xzf rota-linux-x86_64.tar.gz -C ~/.local/lib          # → ~/.local/lib/rota/
ln -sfn ../lib/rota/rota ~/.local/bin/rota
rota --demo board        # synthetic data, touches no real account
rota board               # your registered accounts
```

From source (Python 3.12+ and [uv](https://docs.astral.sh/uv/)):

```bash
uv sync --locked
uv run rota --demo board
uv tool install .                # global `rota` command
```

Register accounts by logging in with each CLI and saving that login; repeat per account:

```bash
uv run rota add claude     # current Claude Code login
uv run rota add codex      # current Codex login
uv run rota add agy        # current agy login (internal backend)
```

Or press `n` inside the board: it logs in inside a throw-away profile directory and registers the result without
touching your current login (details [below](#adding-an-account-from-the-board)).

## The board

Auto rotation is **off** by default.

| Key | Action |
| --- | --- |
| `↑` `↓` (`k` `j`) | Select account, wrapping across providers |
| `←` `→` (`h` `l`) | Jump to the next provider's last selected account |
| `0` / `1` `2` `3` | Return to all providers (`0`) or jump to a provider's last selected account (`1`–`3`) |
| `s` / `Enter` | Switch to the selected account (confirmation dialog) |
| `r` | Force an immediate refresh across providers (throttled for 20 s against rapid repeats) |
| `a` | Auto rotation on/off, applied to all providers from the next refresh |
| `u` | Toggle full-board [Pulse](#pulse-panel) usage and API-equivalent value view on any terminal size |
| `g` | [Running now](#running-now-panel): graph → tree → hidden, remembered across runs. Calls keep being counted while it is hidden |
| `p` | Antigravity pool (Gemini / 3p / all): what rotation looks at and which windows the AGY card shows. Defaults to `gemini` and remembers your last choice; `all` shows Gemini always and Claude/GPT only once they carry usage. When the hidden pool is fuller than what is shown, the panel title says so (`Gemini hidden · 70%`) |
| `f` | Cycle the filter (All → Claude → Codex → AGY), remembered across runs |
| `n` | Save the current login or sign in to another account |
| `i` | Open selected account details: errors, token/login expiry, benefits, operational insights and usage |
| `c` | Configure selected Codex account's Pro tier (`$100`/`$200`/`$500`) and/or monthly credit cap & reset schedule |
| `d` | Remove the selected saved account (confirmation required) |
| `q` | Quit |

Clicking a card selects it. The filter only changes what is drawn; rotation still covers every provider.
`NO_COLOR` disables colours. Wide terminals (`≥ 160` cols) get the [Pulse panel](#pulse-panel) beside the cards; narrower terminals keep a live value ticker in the top bar and open the full-board Pulse view on `u`.

Each account header carries a **plan badge** (`Ultra` / `Max` / `Pro` / `Plus` / `Ultra Lite` …). Claude's comes from
the `subscriptionType` / `rateLimitTier` fields of the saved credential, Codex's from its `planType` plus optional Pro tier information,
Antigravity's from `loadCodeAssist`'s `paidTier`. Anthropic renamed Max 20x to **Ultra** and Max 5x to **Max** on
2026-10-30 while the credential still says `default_claude_max_20x`; the board shows the new names and keeps
reading price overrides written under the old ones.

Codex's OAuth tokens identify `$500/month` Pro Max accounts via `chatgpt_plan_type: "promax"` (**Pro+** gold badge
on cards, `Pro $500` in details) and regular Pro via `pro` (**Pro**, `$200/month` default), while Education accounts
appear as **Edu** and Antigravity's `$100` Ultra Lite tier appears as **Ultra-** so card headers stay tightly aligned.
An Antigravity login without a subscription reads **Starter**, or **Special** when Google granted it quota directly
(`hasConsumerEntitlementOverride`, for example its free programme for scientists).
Speed-tier catalog flags (`ultrafast`) are available on `sol` models for standard Pro plans and are never used to
guess subscription prices.

You can also override a saved Codex Pro account's tier (with `c` on the board or from the CLI), and configure a
personal monthly credit cap for Edu/Enterprise/Codex accounts:

```bash
rota prices account codex 2 --usd 500
rota prices account codex 2 --clear   # return to automatic labeling (Pro · $200/mo default)
rota prices cap 3 --credits 7000      # set monthly credit cap (auto-infers 1st UTC / contract reset cycle)
```

The setting appears as **Pro $500**, with **saved by you** in account details. It is tied to that saved account;
other Pro accounts retain their labels. The subscription cost estimate uses that account's $500 denominator.
Known $100 and $200 Pro tiers can be set the same way. The account setting does not change your subscription.

### Command line

```bash
rota list                       # one query, same cards as the board, fitted to the terminal width
rota list --json                # normalised readings, schemaVersion=1
rota rotate                     # print the rotation decision, change nothing
rota rotate --provider agy --pool 3p --apply
rota auto --provider claude --threshold 90 --apply
rota switch codex 2             # switch to a specific account
rota prices                     # API rates in use and where they come from
rota doctor                     # find what is wrong; code problems go to an agent that opens a pull request
rota report "badge looks cut"   # leave a note about something odd (--feature for a wish)
rota notes                      # open notes; `rota notes work` lets an agent take one
```

`rota doctor` checks the installation (Claude client id, rota's log, boards on an old build, agy sessions that can
undo a switch, account status, missing Gemini quota) and prints each finding as who · what → what to do. When the
cause is in rota's own code, it offers to let a coding agent (`codex`, `claude` or `agy`) fix it on a fresh branch; rota
then re-runs the tests and lint, checks the diff for this machine's emails and ids, and opens a pull request,
from your fork if you cannot write to the repository. Nothing is merged automatically. `--no-fix` only reports,
`--json` prints the findings for scripts.

Before an agent starts, a small screen asks which one: **Tab** goes ahead with the defaults, `←→` changes the vendor
(OpenAI, Anthropic, Google; those installed and signed in), `↓` goes down to its models, `←→` there sets the reasoning
level, `i` adds a message, Enter starts, Esc starts nothing. The model lists come from the vendors themselves (Codex's
own cache, Anthropic's models API with your saved login, `agy models`). `--agent codex --model … --effort high -m "…"`
chooses without the screen, and `--yes` takes the defaults; both start the agent without another question. Without a
terminal nothing starts unless one of the two is given.

**Notes inbox (optional).** `rota notes setup OWNER/REPO` keeps notes as issues in a private GitHub repository of
yours, shared by all your machines (run it on each). From then on `rota doctor` also lets the agent look over the
board for anything odd, with account names replaced, and leaves its suspicions as notes instead of fixing them. A
suspicion counts only with proof: it must quote the real board exactly (rota checks), and a second look must fail to
refute it. Notes are about rota's own code, never about your accounts or usage. The same happens to code problems you decline to fix now, and to things a repairing agent notices on the side.
`rota notes work [N]` lets an agent take one note: it gets a masked copy of your real board, finds the problem on it
first, then opens a pull request, or asks a question on the note. rota draws the board before and after the change
and puts the difference on the note. `rota list --replay FILE` draws such a copy. `rota notes answer N TEXT` answers it; `rota notes close N WHY` says it is not a
problem, and it is not raised again. Nothing starts by itself: the agent runs only when you run a command.

`rotate` and `auto` are dry runs without `--apply`. `auto` runs in the foreground; stop it with Ctrl+C.
`--demo`, `--no-aftercare` and `--data-dir` work either before or after the subcommand (`rota list --demo`,
`rota board --auto --pool gemini`, `rota --version`). The default poll interval is 60 s (`board --interval 120`).
The internal backends' per-account cache and back-off are respected during scheduled background polls; pressing `r`
forces an immediate lookup (subject to a 20 s manual cooldown and upstream error back-offs), and `Nm ago` on a card is
the last real measurement.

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
| **full** | ≥ 66 cols | header · one line per window (label, bar, %, status, activity, reset countdown, burn estimate) · coupon / credit / plan rows |
| **roomy** | ≥ 44 cols | compact lines + benefits in the same row format (shared label column, a bar when there is a limit) + spacing between accounts |
| **compact** | ≥ 44 cols | header with a benefits brief · one line per window (bar, %, trend, countdown, estimate) |
| **dense** | narrower | header · two windows per line (bar, %, countdown); one per line when even that is too wide |
| **micro** | the floor | one line per account: marker, slot, name, then `5h 92%  7d 71%` in the usage colours; `!` at 95%, `x` at 100%. The balance (`¤ 126`) rides along when a slot is left. Windows flow onto a second line only when they cannot follow the name |

Micro is used only when no richer density fits every account. If even micro does not fit, the toolbar and footer
hide (their keys keep working) to give the board two more rows, and as a last step each panel's round frame
shrinks to a single title rule (`─ Claude Code ───`), which also returns two columns per panel. Only after all
that does the board scroll. Mixed densities are normal: a column with room lifts its own panels one step.

Bars stretch into the spare width and labels shrink with density (`Claude/GPT weekly` ↔ `C/G 7d`). Credits and
coupons use glyphs: `¤` credit balance, `⟲` reset coupons, `+` extra usage, `◈` included credits. Roomy and full
cards show them as rows (`¤ Credits 125.5`); compact and dense cards lift them into the header (`¤ 41,851 · ⟲ 1`),
trimming long email domains first so compact plan badges stay anchored before dropping on ultra-narrow panels.

### Reading a bar

```
5 hour ▓▓▓▓▓▓▓┃▓▓▓▓▓┄  92%   ▸▸  @ 1h59m  ~   32m
```

| Element | Meaning |
| --- | --- |
| `━` / `═` / `▓` / `┄` / `┤` | used fill (`━` `<70%` seafoam-teal, `═` `70–89%` amber, `▓` `≥90%` coral with underlined `%` for CVD accessibility) / remaining / end cap (`┫` when full) |
| `┃` pace marker | how much of the window has elapsed. Even use ends the fill here; fill to the right means you are ahead of pace |
| `▸` / `▸▸` / `▸▸▸` | coarse recent quota activity (light / moderate / heavy), scaled to 5-hour vs weekly windows and never negative. Blank when idle (`idle` in details) |
| `@ 1h59m` | time to the next reset; `@ ?` when unknown. The absolute local reset date/time is available in details (`i`) |
| `95% !` / `100% x` | current warning state / fully used quota, shown only for fresh observations; no second warning ETA. Micro cards omit the space before the status |
| `~ 32m` | rough time to **100% burned**, assuming recent work continues. `~ <1m` below one minute; `~ ?` when unknown |
| `> @` | reset arrives before burnout at the recent pace; distinct from missing samples |

Every account in a provider panel shares one column grid: label, bar, integer percentage, status, activity, reset
and burn estimate (exact fractional percentages remain visible in `i` account details). Blank statuses and estimates
keep their columns; narrower layouts drop whole columns. Numbers align on the right, markers on the left. Reset dates
stay in details so a long date cannot shift a card's columns.

**Credits in use.** The credits row (`¤`, `◈`, `+`) turns amber while the account in use has a full window and pays further
requests from them.

**Early usage drops.** Every poll compares a window with its previous sample; a drop of 5 points or more,
observed more than five minutes before the advertised reset, is recorded (`resets` table, kept 30 days).
Details (`i`) show `past:` with the observation time and the previous usage and reset time. This is historical
evidence of a usage drop; its cause is not known. Cards reserve `@` for the next scheduled reset and show no
lightning symbol for past events. For a day after a weekly window emptied early, the lower border of
that provider's panel says so beside the usage line: `Early reset 2h ago · #1 was 79%`.

**Accounts without a reported 5-hour window.** Verified Ultra accounts are exempt according to Anthropic's
plan guide, but missing usage data alone does not establish verification. Some responses omit the short window;
others return an empty 0% / null-reset placeholder. Cards show the reported weekly windows, and details distinguish
an omitted or inactive reset window from a verified exemption. Real scheduled or nonzero 5-hour readings remain visible.

### Remaining-time estimate

`~ 32m` is a conservative time to 100% used for *what you have been doing recently*,
computed per account and window and never converted into tokens or requests:

1. Consecutive observations of the current reset cycle within the last two hours; a gap over 15 minutes or a reset drop
   starts a new run, while tiny multi-replica jitter (≤ 2 pt) is clamped monotonically.
2. At least 15 minutes and 5 observations, 2 growth steps and 2 points of total growth, with growth in the last 30 minutes.
3. Rolling 15-minute (5h windows) or 30-minute (weekly windows) burn rate: the larger of the 90th percentile and the
   latest rolling window, times 1.25.
4. `(100 − used) / growth`, minus the time since the last observation, floored to minutes.
5. `~ ?` when the observation is older than five minutes, the query failed, the reset time is unknown or the
   samples are too few; `> @` when the next reset is expected first.

Account details (`i`) say why a number is missing.
This is a safety-margined hint, not a guarantee or a confidence interval. Rotation does not use it.

## Pulse panel

Providers sit side by side as long as the cards keep a readable bar. When the rows left under the cards are enough,
**Running now** and **Pulse** share them; on a shorter terminal Pulse takes its own column if 38 or more cells remain. On any terminal size, pressing `u` (or clicking `Pulse` in the toolbar) opens a dedicated full-board Pulse view, while the top bar keeps a live `+$today · $API (×)` value ticker and urgent alert pill.

| Section | Content |
| --- | --- |
| **Needs attention** | Shown first, only when something fires; one plain row per alert: whose account, what is happening, what to do. A row too long for the panel takes two lines, breaking before its action. Only what the cards cannot show: a spent window or a provider ahead of pace is already on its card. `SLOW DOWN` (between 23:00 and 06:00 the last 30 min read over 150 context tokens per token written), `BLACKOUT` (chained rotation still locks every account before the first 5h reset), `PRE-WARM` (the active account runs out within five hours and a standby's 5h clock has not started), `CACHE COLD` (a session that replied within the hour lost its prompt cache, so the next reply pays for the whole context). Wording follows `docs/maintenance.md` §6 |
| **Oct 1–18 · usage at API prices** | Was the plan worth it? Per-request token usage that Claude Code (`~/.claude/projects/**/*.jsonl`), Codex (`~/.codex/sessions/**/*.jsonl`) and Antigravity (`~/.gemini/antigravity-cli/conversations/*.db`) leave on disk, priced at public API rates per model, accumulated since the first of the month: `$7,996 / $200/mo 40.0×` per provider, the total with today's share and a month-end estimate, when the plans paid for themselves (`Plans paid off Dec 05 21:45 · +$2,869 since`), how the money split between new tokens (`━`) and cache reads (`╍`), and, where there is no room for the table of models, the top three by price. Run `rota prices` to see which rates were used |
| **Last 7 days · API $ per day** | one bar per day, new tokens (`━`) and cache reads (`╍`) as in the legend on the title row |
| **Busiest hours** | 24-bucket histogram of the last seven days' API-equivalent cost by local hour (5h window growth when there is no token log), with `▲` at the current hour |

| **25.2B tokens by model** | In the rows that the other sections leave: the month's models by tokens, up to eight, and the others in one row. `all` counts input, cache reads, cache writes and output, and most of it is usually cache reads (`╍`); `written` is output alone; `API $` is the price |

When rows run short, sections drop from the bottom of that list; alerts stay and fall back to one line each.

## Running now panel

```
● Claude 2 $4.9  ● Codex 1 $0.7  ● Antigravity 1 $0.3                          ○ idle  Codex 3 · Antigravity 2

Calls                                             ● Claude ↻ haiku-5-5 31 · opus-5-6 12
                             ⣀⣀⣀⣀⠤⠤⠤⠤⠤⠤⠤⠒⠒⠒⠒⠒⠒⠒⠒⠒⠒  ▲  ▲  ⠒⠒⠒⠒⠒⠒⠒⠒⠒⠒⠢⠤⠤⠤⠤⠤⠤⢄⣀⣀⣀⣀
                   ⣀⣀ 14 ⠊⠉⠉⠉                       ⡇  ⢸                        ⠉⠉⠉⠑ 3 ⠤⢄⣀
             ⢀⡠⠤⠒⠊⠉                                ⢠⠃  ⠘⡄                                 ⠉⠉⠒⠢⠤⣀
          ⡠⠔⠊⠁         ╺━┓ ╺━┓                     ⡜    ⢣                                       ⠉⠒⠤⣀
       ⣀⠔⠉               ┃ ┏━┛                    ⡜     ⠈⢢             +18 today                    ⠑⠢⡀
     ⡠⠊                  ╹ ┗━╸                  ⡠⠊        ⠑⢄           best day 24 · 12/25            ⠈⠢⡀
    ⡜                  calls in 7 days       ⢀⠔⠊            ⠑⠤⡀                                         ⠈⢢
   ⡜                                      ⣀⠤⠊⠁                ⠈⠒⠤⣀                                        ⢣
  ⢠⠃                                ⢀⣀⠤⠔⠊⠉                        ⠉⠒⠢⢄⣀⡀                                  ⠘⡄
  ⢸                        ⣀⣀⣀⠤ 2 ⠊⠉⠁                                  ⠈⠉⠒ 6 ⢄⣀⣀⡀                          ⡇
  ▼   ⠠⠤⠤⠤⠤⠤⠤⠤⠤⠤⠔⠒⠒⠒⠒⠒⠒⠉⠉⠉⠉                                                     ⠈⠉⠉⠉⠑⠒⠒⠒⠒⠒⠒⠤⠤⠤⠤⠤⠤⠤⠤⠤⠄      ▼
 ● GPT ⡀⢀ ⡀⠠ ⠄⠠ ⠄⠠ ⠄⠐ ⠂⠐ ⠂⠐ ⠂⠐ ⠂⠐ ⠁⠈ ⠁⠈ ⠁⠈ ⠁⠈ ⠁⠈ ⠁⠈ ⠁⠈ ⠁⠈ ⠁⠈ ⠁⠈ ⠁⠈ ⠁⠈ ⠁⠐ ⠂⠐ ⠂⠐ ⠂⠐ ⠂⠐ ⠄⠠ ⠄⠠ ⠄⠠ ⡀⢀ ⡀   ● Gemini
    ▲ ⠉⠉⠉⠉⠑⠒⠒⠒⠒⠒⠒⠒⠒⠒⠢⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀ 4 ⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠔⠒⠒⠒⠒⠒⠒⠒⠒⠒⠊⠉⠉⠉⠁
```

On top, who works: by CLI how many agents, and what it cost in the last 15 minutes at API prices, sessions that
ended included. `●` works, `○` is open but
quiet. `g` shows a tree from caller to callee instead of the graph, with their working directories; a Codex process
that runs several sessions says `3 threads`, and which of them started which is not known.
Above all that, one row when old Codex sessions still use the login from before a switch.

rota lists processes every five seconds (a few milliseconds each) and reads only parent links, working directories and the
names of the session files they hold. That needs Linux or WSL; elsewhere Pulse takes the space, unless the panel shows
[other devices](#other-devices).

**Calls** shows who called whom. A pair of nodes has two lanes, one per direction: a line in its caller's colour that ends in an
arrowhead at the node that was called and carries its count, bright while such a call runs, double from 50 calls. A faint
dotted lane means no calls that way. The top seat goes to whoever calls the others most.
A node is a model family, so Antigravity running a Claude model counts as Claude. Calls inside a family, subagents mostly,
stand beside the top name and under the lower ones by model: `↻ haiku-5-5 31`. Lines without a call in the last 24 hours are fainter.

The week's total stands between the lines in large digits, with the calls of today and the best day of this week; on a small
panel they are in the title or in the row above. The graph moves: a wave runs along a line from the caller to the one called while such a call runs,
and along every line once every ten seconds. A new call lights up its line, shows `+1` there and lets the total climb. Only
the rows that change are repainted. That takes 3 to 4 % of one core while calls run and about 1 % otherwise, and nothing while
the graph is out of sight.
`TEXTUAL_ANIMATIONS=none` turns the movement off, and so does hiding the graph with `g`.

The count covers seven days, also the time when no board was open. Once a minute rota asks each CLI's own list which sessions
a command or another session started: Codex's `state_<n>.sqlite`, Antigravity's `conversation_summaries.db`, and the first
record of new Claude Code transcripts (about 20 ms together, only read). Watching processes adds what keeps no transcript
(`claude --no-session-persistence`, whose model and spending stay unknown) and what `agy -p` started, as long as a board is
open and the call lasts about five seconds. A session found both ways counts once.

To name the caller of such a session, rota looks for the command that starts it (`codex exec`, `claude -p`) in what the
agents at work ran in the seconds before, and stores who called whom and when, never the command. One command accounts for
one session, or for any number inside a loop. A call has no line when no such command is found, when two CLIs ran one, or
when the sessions that did ran on models of different families; the lower border says how many there are:
`33 more calls, caller unknown`. That includes what you started by hand or from a script.

## Other devices

`rota devices add NAME` adds the calls and tokens of another machine to **Running now** and **Pulse**; NAME is what `ssh
NAME` takes, without a password prompt. That machine runs Linux, WSL or macOS and needs the same rota. `rota devices` lists
them, `rota devices remove NAME` ends it; an open board follows within ten seconds. The cards stay as they are: an account's
limits already count every machine.

```
here     723 calls  ● Claude 2 $9.5  ● Codex 1              ○ idle  Antigravity 8 · Codex 9
dev      132 calls  ● Antigravity 3 $1.6                    ○ idle  Claude 7 · Codex 22
macmini   39 calls  12m ago
```

While a board is open it keeps one ssh connection to each device, on which `rota feed` writes counts, model names and the
names of working directories (`~` for the home directory): 3 to 14 KB a minute, and less than one KB when something changes,
so a call shows up within seconds. No account, login, address, transcript, path or command is sent, also when a model is
configured as one of those; the id that tells one new call from another is a hash, the one that tells one machine from
another is random, and an error is told by its kind only. What comes in is checked, and a board that gets no counts for 90
seconds connects again.

A device that is off keeps the calls it told last, with their age, until they are a week old; its tokens stay in the months
they belong to. "Today" and "this month" are those of the machine you look at. A machine counts once: `add` refuses a second
name for one that is there already, and the one you are on. A name that leads to another machine by now has to be added
again. On macOS there is no process list, so its row says only what was spent.

## Account insights

Account details (`i`) add three lines when they apply:

- **Binding** — which window binds first. From the last week: `weekly window · one full 5h window uses 20% of the weekly window · 0.5 full 5h windows left (0.25/day until the weekly reset)`.
- **Chain** — how long rotating through every account of a provider lasts at the current EWMA rate, the first 5h reset, and whether there is a blackout gap.
- **Billing** (Codex) — requests **billed to the previous login after a switch**. Codex loads `auth.json` into memory at start and never re-reads it, so sessions created by `codex` processes or an app-server daemon that predate the switch keep billing the old account. The ledger stores each request's `session_meta.creator_account_id` and compares it with the account ids stored per slot: `196 Codex requests since the switch at 19:17 were billed to #1 …, not the active #2 → restart …`. Claude Code transcripts carry no account id, so this is Codex-only.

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
processes started before the switch still hold the previous login until restarted`) plus a `Processes` line in
account details, and for Codex a row in Running now, while such processes remain. No toasts. `--no-aftercare` disables it; demo mode and non-Linux hosts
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

Press `n` and choose a provider under **Save current login** to register the CLI login already available in
this shell's profile.
`CLAUDE_CONFIG_DIR`, `CLAUDE_SECURESTORAGE_CONFIG_DIR`, `CODEX_HOME` and AGY's profile override are honored.

Choose the provider under **Sign in to another account** to hand the terminal over to a login inside a
**temporary profile directory**:

| Provider | Login | Registration |
| --- | --- | --- |
| Claude Code | `CLAUDE_CONFIG_DIR=<tmp> CLAUDE_SECURESTORAGE_CONFIG_DIR=<tmp> claude auth login` | Internal registration from `<tmp>` |
| OpenAI Codex | `CODEX_HOME=<tmp> codex login` | Internal registration from `<tmp>` |
| Antigravity | `agy --gemini_dir=<tmp>` (logs in on first run) | Internal AGY registration from `<tmp>` |

The registration lands in rota's [account store](#storage-and-extension) while the current logins in `~/.claude`, `~/.codex` and `~/.gemini` stay untouched. The temporary directory, credential
copy included, is deleted afterwards. A non-zero login exit registers nothing. Demo mode adds a fake account.

AGY's isolated board enrollment requires file-based credentials. Windows Credential Manager and macOS / Linux
keyrings are global, so rota refuses that enrollment flow before starting a login. On those backends, sign in
with agy and use `rota add agy` to register the current login. `rota add agy --from-dir <profile>` also imports an
existing file-based profile. `rota add claude --from-dir <profile>` and `rota add codex --from-dir <profile>`
also register an existing profile. Enrollment routes each operation locally instead of changing the process's
environment; Claude gets a separate secure-storage directory, and temporary Codex profiles select file credentials.

## Inspecting and removing an account

Select an account and press `i` for a scrollable details window, including on small terminals. It shows the
usage failure (for example HTTP 403), saved access-token/login expiry when recorded, last successful reading
and next retry. A denied usage request is distinguished from an expired or revoked login. Endpoint responses
and tokens are never displayed. Close the window and use `n` to register a fresh login when needed.

Press `d` to remove the selected account after reviewing its provider, slot and name in a confirmation dialog.
The saved registry entry and credential copies are removed; the current CLI login and conversation history
are kept. Removing the active saved account leaves its current login unmanaged. Removal rechecks slot identity
under the backend lock, and refuses a Claude account with a live session profile. It does not perform a token
refresh or an account switch. The demo simulates removal without touching real accounts.

## What is shown

| Item | Behaviour |
| --- | --- |
| Claude / Codex / AGY | per-account usage bars, time to reset and local clock per window |
| Antigravity | the **Gemini 5h and weekly** windows agy's `/usage` shows, plus the Claude/GPT 5h and weekly pools. Claude/GPT appears on the card only when it carries usage or `p` selects it; account details always list everything |
| Reset coupons | count and first expiry returned by the provider (Antigravity calls them banked resets), amber within 48 hours of it; **read-only**, never spent |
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

Ultra cards omit a returned 5-hour placeholder when it is 0% used and other
quota windows are available. Nonzero 5-hour readings stay visible. This does not mark an account
verified or unlimited: [Anthropic's Ultra guide](https://support.claude.com/en/articles/17728952-what-is-the-ultra-plan)
says the five-hour exemption applies to verified accounts. Full observations remain available in `i` and to
rotation checks. Reset clocks use local time, with subsecond timestamps rounded up to a whole second for
clock text so `00:59:59.5` and `01:00:00.2` both display `01:00`; stored timestamps and countdowns keep their precision.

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
- Credential-lifecycle refusals surface in the status line (e.g. a live Claude session profile on the target).
- A failure or timeout may already have changed the login: cooldown applies and the result is marked for checking.
- The provider panel's bottom border shows the current reason (`92% → 34% · most headroom`).

The window between reading and switching is not atomic against outside changes such as a manual login with the
provider CLI. Running CLIs may keep their in-memory login (see [aftercare](#switch-aftercare)).

## Storage and extension

Saved accounts live in rota's account store, created with private permissions:

| Platform | Default location |
| --- | --- |
| Linux / WSL | `${XDG_DATA_HOME:-~/.local/share}/rota` |
| macOS | `~/Library/Application Support/rota` (Claude backups use the Keychain service `rota` when it is unlocked) |
| Windows | `%LOCALAPPDATA%\rota` |

Claude Code and Codex accounts are under `cc/`, Antigravity accounts under `agy/`. Removing an account (`d`)
deletes its entry and credential copies there; the CLIs' own logins are never part of the store.

| Variable | Effect |
| --- | --- |
| `ROTA_HOME` | Account store location |
| `TEXTUAL_ANIMATIONS` | `none` stops the movement in the graph of calls (a setting of the UI library) |
| `ROTA_GEMINI_DIR` | agy's profile directory (default `~/.gemini`) |
| `ROTA_AGY` | agy executable, when it is not on `PATH` |
| `ROTA_AGY_BACKEND` | Force agy's credential backend: `file`, `wincred`, `keychain` or `secret-service` |
| `ROTA_CLAUDE_CLIENT_ID` | Claude Code OAuth client id, when no installed `claude` executable can be read |

rota ships no OAuth client ids or secrets. Saved Codex logins name their own client inside their tokens; Claude
Code's client id is read once from the installed `claude` executable and cached per executable version; agy
renews its own tokens through `agy` itself.

History lives in `${XDG_STATE_HOME:-~/.local/state}/rota/history.sqlite3` (WAL mode): hashed account
identities, window usage with observation and reset times, off-schedule reset events, which CLI started
which and when (30 days), the last switch per provider, and the token ledger. Samples older than seven days are deleted. The file is created with mode 0600. No
OAuth token or credential file ever enters this database. Account labels and emails do appear in the board and in
`list --json`.

Providers implement `collect()` and `switch()` and can be added through the `rota.providers` entry point;
see [docs/providers.md](docs/providers.md). The single-file binary does not load entry-point plugins.

## Building the binary

```bash
scripts/build-binary.sh            # → build/dist/rota/ (executable + _internal/), linked as build/bin/rota
```

The build uses a uv-managed standalone CPython (3.13 by default, `PYTHON=3.12` to change) because conda or system
interpreters drag ICU and libstdc++ along and triple size and start-up time. Dependencies come pinned from
`uv.lock`. The output is a folder rather than a single file, so it starts without unpacking anything; install it
outside the account store with `scripts/install-local.sh`: each install gets its own directory under
`~/.local/lib/rota-releases` and `~/.local/lib/rota` is switched to it in one step, so a board that is still
running keeps working (copying over its folder breaks its next lazy import). A build runs only on the OS
and architecture it was built on; the release workflow builds Linux (x86_64, arm64), macOS arm64 and Windows x86_64 on tags
and publishes each folder as an archive with SHA-256 checksums.

## Verification

```bash
uv run pytest -q
uv run ruff check src tests
uv build
scripts/build-binary.sh
```

Unit tests cover the internal lifecycle and serialization contracts: registration, identity matching, inactive
refresh, failed-switch rollback, stash/successor adoption and keychain failures. Textual tests use the demo
providers (keys, filters, switching, lock conflicts, and resizing from 80×24 to 220×60 while every account stays on
the board). Real logins, quota APIs, credential switches and macOS / Windows keyrings are exercised only through
daily use, not in CI. Estimates are empty until some history has accumulated; that is expected.

The internal Claude/Codex backend is adapted from [CCSwap](https://github.com/errhythm/ccswap) 0.38.0 (MIT).
Its copyright and permission notice is in [LICENSES/ccswap.txt](LICENSES/ccswap.txt).
The AGY credential lifecycle is adapted from [antigravity-swap](https://github.com/hrmasss/antigravity-swap) 0.3.0
(MIT), with its copyright and permission notice in [LICENSES/antigravity-swap.txt](LICENSES/antigravity-swap.txt).
Source provenance and the changes made since are recorded in [docs/upstream.md](docs/upstream.md).
