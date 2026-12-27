"""Bodies of the CLI subcommands that write stores: `add`, `prices account|cap|update|set|plan|show`.

cli.py parses arguments and dispatches here. Output goes through the `console` the caller passes (a rich
Console), with the same markup flags as before, so the printed text is unchanged. Input that turns out to be
invalid only once the command runs raises `CommandError`; cli reports it as an argparse usage error.
"""

from __future__ import annotations

import math
import time
from pathlib import Path


class CommandError(Exception):
    """Invalid command-line input found while running a command (cli turns it into `parser.error`)."""


def add_account(provider_id: str, from_dir: Path | None, console) -> None:
    """Register the current (or `from_dir` profile's) login of `provider_id`."""
    if provider_id == "agy":
        from ..providers.agy.backend import AgyBackend

        console.print(AgyBackend().register(from_dir), markup=False)
    else:
        from .registry import registry

        provider = registry()[provider_id]
        if from_dir:
            console.print(provider.enroll_register(from_dir), markup=False)
        else:
            console.print(provider.register(), markup=False)


def set_account_tier(slot: str, usd: int | None, data_dir: Path, demo: bool, console) -> None:
    """`prices account codex SLOT --usd N|--clear`: save a Codex Pro account's price tier (`usd=None` clears)."""
    from ..domain.models import ProviderState
    from ..domain.plans import apply_pro_tier_to_account, codex_plan, is_pro_plan_label
    from ..providers.codex.switcher import CodexAccountSwitcher
    from ..providers.codex.tiers import set_pro_tier
    from ..records.history import History

    backend = CodexAccountSwitcher()
    tier_val = usd
    number = set_pro_tier(backend, slot, tier_val)
    row = backend._read_sequence()["accounts"].get(number, {})
    active_num = backend.current_account_number()
    base_plan = codex_plan(backend._account_plan(number, row, str(active_num) if active_num else None))
    target_identity = f"{row.get('email', '')}|{row.get('accountId', '')}|False"
    if not demo:
        hist = History(data_dir)
        cached = hist.load_snapshot()
        if cached:
            new_states = [
                ProviderState(
                    s.provider,
                    s.title,
                    [
                        apply_pro_tier_to_account(a, tier_val, default_plan=base_plan)
                        if (
                            s.provider == "codex"
                            and not a.api_key
                            and is_pro_plan_label(a.plan)
                            and a.identity == target_identity
                        )
                        else a
                        for a in s.accounts
                    ],
                    s.error,
                )
                for s in cached[1]
            ]
            hist.save_snapshot(new_states, time.time())
    text = f"automatic label ({base_plan or 'Pro'})" if usd is None else f"Pro ${usd} (saved by you)"
    console.print(f"Codex #{number}: {text}", markup=False)


def set_credit_cap(
    monitor,
    slot: str,
    *,
    credits: float | None,
    clear: bool,
    reset_day: str,
    offset: float,
    console,
) -> None:
    """`prices cap SLOT --credits N|--clear [--reset-day D] [--offset N]`: a Codex account's monthly cap."""
    from ..domain import credits as codex_credits
    from ..domain.models import Account, Benefit, timestamp
    from ..providers.codex.switcher import (
        CodexAccountSwitcher,
        decode_jwt_payload,
        read_verified_codex_auth,
    )

    backend = CodexAccountSwitcher()
    seq = backend._read_sequence()
    number = backend._resolve(slot, seq)
    row = seq["accounts"][number]
    if row.get("authMode") == "api_key":
        raise CommandError("monthly credit cap applies to ChatGPT OAuth / Edu accounts, not API keys")
    email = row.get("email", "")
    acct_id = row.get("accountId", "")
    identity = f"{email}|{acct_id}|False"
    sub_benefits: tuple[Benefit, ...] = ()
    active_slot = backend.current_account_number()
    auth = read_verified_codex_auth(backend, number, row, is_active=(number == active_slot))
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    id_claims = decode_jwt_payload(tokens.get("id_token"))
    ns = id_claims.get("https://api.openai.com/auth")
    sub_start = ns.get("chatgpt_subscription_active_start") if isinstance(ns, dict) else None
    if sub_start and timestamp(sub_start) is not None:
        sub_benefits = (Benefit("Subscription start", str(sub_start), "meta"),)
    cached = monitor.history.load_snapshot()
    if cached:
        existing_acct = next(
            (a for s in cached[1] if s.provider == "codex" for a in s.accounts if a.identity == identity),
            None,
        )
        if existing_acct is not None:
            allow_b = next((b for b in existing_acct.benefits if b.label == "Allow reset"), None)
            if allow_b is not None:
                sub_benefits = sub_benefits + (allow_b,)
    acct_stub = Account("codex", number, email or f"Account {number}", identity, benefits=sub_benefits)
    if clear:
        monitor.save_credit_cap(acct_stub, None)
        if cached:
            monitor.history.save_snapshot(monitor.apply_codex_caps(cached[1]), time.time())
        console.print(f"Codex #{number} ({acct_stub.label}): cleared monthly credit cap", markup=False)
        return
    if not math.isfinite(credits) or credits <= 0:
        raise CommandError("--credits must be greater than 0")
    if not math.isfinite(offset):
        raise CommandError("--offset must be finite")
    rday_str = str(reset_day).strip().lower()
    rday: int | None = None
    if rday_str and rday_str != "auto":
        if not rday_str.isdigit() or not (1 <= int(rday_str) <= 31):
            raise CommandError("--reset-day must be 'auto' or 1..31")
        rday = int(rday_str)
    now = time.time()
    _caps, observed = monitor.credit_prefs()
    obs_day = observed.get(codex_credits.identity_digest(identity))
    cyc = codex_credits.infer_credit_cycle(
        acct_stub,
        now,
        cap=codex_credits.CreditCapConfig(limit=credits, reset_day=rday),
        observed_day=obs_day,
    )
    cfg = codex_credits.CreditCapConfig(
        limit=credits,
        reset_day=rday,
        offset=offset,
        offset_cycle=int(cyc.cycle_start) if offset else None,
    )
    monitor.save_credit_cap(acct_stub, cfg)
    if cached:
        monitor.history.save_snapshot(monitor.apply_codex_caps(cached[1], now), now)
    console.print(
        f"Codex #{number} ({acct_stub.label}): monthly cap {credits:,.0f} cr · {cyc.source}",
        markup=False,
    )


def update_prices(data_dir: Path, console) -> None:
    """`prices update`: fetch the public price table into `<data-dir>/prices.json`."""
    from ..records import prices as price_book

    count, _ = price_book.update(data_dir)
    console.print(f"Stored {count} model rates in {data_dir / 'prices.json'}")


def set_price_override(data_dir: Path, model: str, rates: list[float], console) -> None:
    """`prices set MODEL INPUT OUTPUT [CACHE_READ W5M W1H]`: a local per-model rate override."""
    from ..records import prices as price_book

    rates = (list(rates) + [0.0] * 5)[:5]
    price_book.set_override(data_dir, model, rates)
    console.print(f"{model}: {dict(zip(price_book.RATE_KEYS, rates))} → prices.local.json")


def set_plan_price(data_dir: Path, provider: str, plan: str, usd: float, console) -> None:
    """`prices plan PROVIDER PLAN USD_PER_MONTH`: a local subscription price override."""
    from ..records import prices as price_book

    price_book.set_override(data_dir, "", None, f"{provider}:{plan}", usd)
    console.print(f"{provider}:{plan} = ${usd:g}/month → prices.local.json")


def show_prices(monitor, demo: bool, console) -> None:
    """`prices` / `prices show`: effective rates for the models seen in the local transcripts."""
    now = time.time()
    if not demo:
        monitor.ledger.scan(now)
    seen = sorted(monitor.ledger.summary(now).by_model) if not demo else []
    models = seen or sorted(k for k in monitor.prices.rates if k.count("-") >= 2)
    console.print(monitor.prices.describe(seen, now), markup=False)
    console.print(f"{'model':28} {'in':>7} {'out':>7} {'cache rd':>9} {'wr 5m':>7} {'wr 1h':>7}  origin")
    for model in models:
        key = monitor.prices.match(model) or ""
        r = monitor.prices.rates_for(model) or (0, 0, 0, 0, 0)
        console.print(
            f"{model:28} {r[0]:7.2f} {r[1]:7.2f} {r[2]:9.3f} {r[3]:7.2f} {r[4]:7.2f}  "
            f"{monitor.prices.origin.get(key, 'none')}{'' if key == model else f' (via {key})'}",
            markup=False,
        )


def refresh_stale_prices(monitor, data_dir: Path, console) -> None:
    """`board --update-prices`: refetch the price snapshot when it is older than `STALE_AFTER`."""
    from ..records import prices as price_book

    stale = (monitor.prices.fetched_at or 0) < time.time() - price_book.STALE_AFTER
    if stale:
        try:
            price_book.update(data_dir)
            monitor.prices = price_book.PriceBook.load(data_dir)
            monitor.ledger.prices = monitor.prices
        except Exception as exc:
            console.print(f"Price update skipped ({type(exc).__name__}); using stored rates.")


def _inbox(history):
    """The user's notes inbox, or None before `rota notes setup`."""
    from .doctor_fix import _identities
    from .inbox import PREF, Inbox

    repo = history.get_pref(PREF, "")
    return Inbox(repo, identities=_identities) if repo else None


def _file(box, notes, console) -> None:
    from .inbox import InboxError

    if box is None or not notes:
        return
    try:
        for url in box.file(notes):
            console.print(f"Note left: {url}", markup=False)
    except InboxError as exc:
        console.print(f"Could not leave a note: {exc}", markup=False)


def _finding_notes(report) -> list:
    from .inbox import Note

    return [
        Note(
            f"{f.who} · {f.what}",
            f"**Seen:** {f.what}\n\n**Suggested:** {f.action}\n\n" + "\n".join(f"- {e}" for e in f.evidence),
            key=f.code,
        )
        for f in report.needs_agent
    ]


def doctor(monitor, args, console, draw=None, pool="all", choose=None) -> int:
    """`rota doctor`: report findings, leave notes on what looks odd, and offer to fix what is certain."""
    import json
    import sys

    from . import doctor as checks
    from . import doctor_fix

    report = checks.run(monitor, demo=args.demo)
    if args.json:
        print(json.dumps(report.as_json(), ensure_ascii=False))
        return 0 if report.ok else 1
    print(report.text())
    if args.no_fix or args.demo:
        return 0 if report.ok else 1
    box = _inbox(monitor.history)
    looks = box is not None and draw is not None
    if not looks and not report.needs_agent:
        return 0 if report.ok else 1
    asks = sys.stdin.isatty()
    todo = [*(["look for anything odd"] if looks else [])]
    if report.needs_agent:
        todo.append("fix rota's code on a new branch and open a pull request (never merged by itself)")
    if not asks and not _may_start(args):
        if report.needs_agent:
            console.print(
                "\nrota's code needs a change. Not a terminal: pass --yes or --agent to go ahead.",
                markup=False,
            )
            _file(box, _finding_notes(report), console)
        return 0 if report.ok and not report.needs_agent else 1
    agent = _choose(report.states, args, console, choose, " · ".join(todo))
    if agent is None:
        _file(box, _finding_notes(report), console)
        return 0 if report.ok and not report.needs_agent else 1
    if looks:
        _look(report, agent, box, console, draw, pool)
    if not report.needs_agent:
        if looks and asks and not _may_start(args):
            _offer_note(box, agent, console, pool, report.states)
        return 0 if report.ok else 1
    result = doctor_fix.fix(
        report,
        agent,
        progress=lambda m: console.print(m, markup=False),
        evidence=_real_board(report.states, pool),
    )
    for line in result.log:
        console.print(line, markup=False, highlight=False)
    console.print(result.message + (f" {result.pr_url}" if result.pr_url else ""), markup=False)
    _file(box, result.notes + ([] if result.ok else _finding_notes(report)), console)
    return 0 if result.ok else 1


def _may_start(args) -> bool:
    """Starting an agent spends quota and can post to GitHub. Without a terminal to ask in, only --yes or a named
    agent is a go-ahead."""
    return bool(getattr(args, "yes", False) or getattr(args, "agent", None))


def _choose(states, args, console, choose, purpose):
    """The agent for this run: the one named on the command line, else the picker in a terminal, else (--yes) the
    default. None starts nothing."""
    import sys
    from dataclasses import replace

    from . import agents
    from .doctor_fix import _identities
    from .inbox import scrub

    found = agents.vendors(states)
    message = getattr(args, "message", None) or ""
    if _may_start(args):
        name = args.agent or agents.default_agent(found)
        vendor = next((v for v in found if v.agent == name), None)
        if vendor is None or not vendor.ready:
            nobody = "No coding agent (claude, codex, agy) is installed and signed in"
            console.print(f"{name}: {vendor.note}." if vendor else f"{nobody}.", markup=False)
            return None
        picked = agents.Choice(name, args.model or "", args.effort or "", message)
    elif choose is None or not sys.stdin.isatty():
        console.print("Not a terminal: pass --yes or --agent to go ahead.", markup=False)
        return None
    else:
        picked = choose(found, agents.models, purpose) if any(v.ready for v in found) else None
        if picked is None:
            console.print("No agent started.", markup=False)
            return None
        picked = replace(picked, message=picked.message or message)
    # It travels in a prompt on a command line, which other processes can read: mask pasted tokens and addresses.
    return replace(picked, message=scrub(picked.message, _identities())) if picked.message else picked


def _offer_note(box, agent, console, pool, states) -> None:
    """After a look in a terminal: work on one of the open notes now?"""
    from argparse import Namespace

    from .inbox import InboxError

    try:
        ready = sorted((i for i in box.items() if i.state == "open"), key=lambda i: i.number)
        if not ready:
            return
        console.print("\nOpen notes:", markup=False)
        for i in ready:
            console.print(f"  #{i.number:<4} {i.title}", markup=False)
        answer = input("Let the agent take one now? Number, or Enter for no: ").strip().lstrip("#")
        if answer.isdigit():
            _work(box, Namespace(number=int(answer)), console, lambda: _real_board(states, pool), agent)
    except (InboxError, EOFError) as exc:
        console.print(f"Notes inbox: {exc}" if isinstance(exc, InboxError) else "", markup=False)


def _real_board(states, pool) -> str:
    import time

    from .doctor_fix import _identities
    from .replay import pack

    try:
        states = states() if callable(states) else states
        return pack(states, time.time(), pool, _identities()) if states else ""
    except Exception:  # a repair without the board is better than none
        return ""


def _look(report, agent, box, console, draw, pool) -> None:
    """Let the agent say what seems odd. Nothing is repaired here; its suspicions become notes."""
    from ..system.datadir import cc_root
    from . import doctor_look
    from .inbox import InboxError

    console.print(f"\n{agent} is looking for anything odd (nothing is changed)…", markup=False)
    try:
        box.settle()
        items = box.items()
    except InboxError as exc:
        console.print(f"Skipped: the notes inbox did not answer ({exc})", markup=False)
        return
    waiting = sum(not i.closed for i in items)
    if waiting >= doctor_look.MAX_WAITING:
        console.print(f"Skipped: {waiting} notes are already waiting (rota notes).", markup=False)
        return
    try:
        facts, sources = doctor_look.evidence(report, draw, box.identities(), cc_root() / "rota-cc.log", pool)
    except Exception as exc:  # the findings already made must still be handled
        console.print(f"Skipped: the board could not be drawn ({type(exc).__name__})", markup=False)
        return
    found = doctor_look.look(
        agent,
        facts,
        sources,
        items,
        dropped=lambda note, why: console.print(f"Not a note: {note.title} ({why})", markup=False),
    )
    if found is None:
        console.print(f"{agent} did not answer.", markup=False)
    elif not found:
        console.print("Nothing odd.", markup=False)
    else:
        _file(box, found, console)


NO_INBOX = "No notes inbox yet. Run: rota notes setup OWNER/REPO (a private GitHub repository)"


def report_note(history, args, console) -> int:
    """`rota report TEXT`: leave one note."""
    from .inbox import InboxError, Note

    box = _inbox(history)
    if box is None:
        console.print(NO_INBOX, markup=False)
        return 1
    text = " ".join(args.text)
    try:
        urls = box.file([Note(text, text, "feature" if args.feature else "suspect")])
    except InboxError as exc:
        console.print(f"Could not leave the note: {exc}", markup=False)
        return 1
    console.print(f"Note left: {urls[0]}" if urls else "There is already a note about this.", markup=False)
    return 0


def notes(monitor, args, console, pool="all", choose=None) -> int:
    """`rota notes [list|setup|work|answer|close]`."""
    from .doctor_fix import _identities
    from .inbox import PREF, Inbox, InboxError

    history = monitor.history
    command = args.notes_command or "list"
    try:
        if command == "setup":
            Inbox(args.repo, identities=_identities).setup()
            history.set_pref(PREF, args.repo)
            console.print(
                f"Notes go to {args.repo}. From now on rota doctor also lets an agent look for anything odd "
                "(spends some agent quota) and leaves notes there.",
                markup=False,
            )
            return 0
        box = _inbox(history)
        if box is None:
            console.print(NO_INBOX, markup=False)
            return 1
        if command == "work":
            states = monitor.refresh()
            agent = _choose(
                states, args, console, choose, "take a note: reproduce it, then a pull request or a question"
            )
            if agent is None:
                return 1
            return _work(box, args, console, lambda: _real_board(states, pool), agent)
        if command == "answer":
            box.answer(args.number, " ".join(args.text))
            console.print(f"Answered #{args.number}; it can be taken again.", markup=False)
            return 0
        if command == "close":
            box.close(args.number, " ".join(args.text))
            console.print(f"Closed #{args.number} as not a problem.", markup=False)
            return 0
        box.settle()
        waiting = [i for i in box.items() if not i.closed]
        for i in sorted(waiting, key=lambda i: i.number):
            console.print(
                f"#{i.number:<4} {i.state:9} {i.title}  {i.pr or i.url}", markup=False, soft_wrap=True
            )
        if not waiting:
            console.print("No open notes.", markup=False)
        return 0
    except InboxError as exc:
        console.print(f"Notes inbox: {exc}", markup=False)
        return 1


def _work(box, args, console, real_board, agent) -> int:
    from . import doctor_fix
    from .doctor import Report

    box.settle()
    ready = sorted((i for i in box.items() if i.state == "open"), key=lambda i: i.number)
    if args.number is not None:
        ready = [i for i in ready if i.number == args.number]
    item, claim = None, ""
    for candidate in ready:
        claim = box.claim(candidate.number)
        if claim:
            item = candidate
            break
    if item is None:
        console.print("No open note to take.", markup=False)
        return 0 if args.number is None else 1
    console.print(f"Took #{item.number} {item.title}", markup=False)
    brief = "\n\n".join([item.title, item.body, *(f"Comment: {c}" for c in item.comments)])
    try:
        result = doctor_fix.fix(
            Report(),
            agent,
            progress=lambda m: console.print(m, markup=False),
            brief=brief,
            evidence=real_board(),
        )
    except BaseException as exc:
        box.failed(item.number, claim, f"it stopped ({type(exc).__name__})")
        raise
    if result.pr_url:
        box.pull_request(item.number, claim, result.pr_url, result.proof)
    elif result.no_change:
        box.question(item.number, claim, result.log[0])
    else:
        box.failed(item.number, claim, result.message)
    for line in result.log:
        console.print(line, markup=False, highlight=False)
    console.print(result.message + (f" {result.pr_url}" if result.pr_url else ""), markup=False)
    _file(box, result.notes, console)
    return 0 if result.ok else 1


def connect_devices(monitor) -> None:
    """Read the registered devices for as long as the board is open, also those that are registered meanwhile."""
    from .devices import Devices

    monitor.devices = Devices(monitor.history)
    monitor.devices.start()


def feed(data_dir) -> int:
    """Write this machine's counts until the reader is gone. The output and the error output both go to another
    machine, so nothing else gets onto them: neither what other code prints nor the paths in a traceback."""
    import os
    import threading
    import time

    from .feed import serve
    from .monitor import Monitor

    out, errors, nowhere = os.dup(1), os.dup(2), os.open(os.devnull, os.O_WRONLY)
    os.dup2(nowhere, 1)
    os.dup2(nowhere, 2)
    stop = threading.Event()

    def wait_for_the_end() -> None:  # on the bare descriptor: a buffer that waits cannot be closed at the end
        try:
            while os.read(0, 4096):
                pass
        except OSError:
            pass
        stop.set()
        time.sleep(1)
        os._exit(0)  # a long reading, or a full pipe that nobody empties, holds the rest up

    def write(line: str) -> None:
        rest = line.encode() + b"\n"
        while rest:
            rest = rest[os.write(out, rest) :]

    threading.Thread(target=wait_for_the_end, daemon=True).start()
    try:
        serve(Monitor({}, data_dir(), aftercare=False), write, stop)
    except BrokenPipeError:
        pass
    except Exception as exc:
        os.write(errors, f"feed failed: {type(exc).__name__}\n".encode())
        return 1
    return 0


def devices(history, args, console) -> int:
    """List, add or remove the machines that the board adds to this one."""
    from .devices import NAME, Devices

    if args.devices_command == "remove":
        if not history.remove_device(args.name):
            console.print(f"{args.name} is not registered.")
            return 1
        console.print(f"{args.name} removed.")
        return 0
    if args.devices_command == "add":
        if not NAME.fullmatch(args.name):
            console.print("That is not a name for ssh.")
            return 1
        asked, before = Devices(history), history.devices().get(args.name)
        with console.status(f"Asking {args.name}; the first time it reads all its transcripts…"):
            device = asked.ask(args.name)
        if not device.heard:
            console.print(f"{args.name}: {device.trouble}. Not added.")
            return 1
        others = [asked._remembered(name, "") for name in history.devices() if name != args.name]
        known = {other.said.who: other.name for other in others if other.said}
        known[history.machine_id()] = "this machine"
        if same := known.get(device.said.who):  # its calls would count twice
            console.print(f"{args.name} is the same as {same}. Not added.")
            return 1
        # What it said belongs to the registration of this command, not to one that was made while it asked.
        device.added = before or history.add_device(args.name)
        asked._remember(device)
        if args.name not in history.devices():
            console.print(f"{args.name} was removed meanwhile. Not added.")
            return 1
        console.print(f"{args.name} added: {device.said.running.made:,} calls in 7 days.")
        return 0
    names = history.devices()
    if not names:
        console.print("No other devices. Add one with: rota devices add NAME")
    for name in names:
        console.print(name)
    return 0
