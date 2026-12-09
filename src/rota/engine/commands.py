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


def doctor(monitor, args, console) -> int:
    """`rota doctor`: report findings; when rota's code needs a change, hand it to an agent for a pull request."""
    import json
    import sys

    from . import doctor as checks
    from . import doctor_fix

    report = checks.run(monitor, demo=args.demo)
    if args.json:
        print(json.dumps(report.as_json(), ensure_ascii=False))
        return 0 if report.ok else 1
    print(report.text())
    if not report.needs_agent or args.no_fix or args.demo:
        return 0 if report.ok else 1
    agent = doctor_fix.pick_agent(args.agent)
    if agent is None:
        console.print(
            "\nrota's code needs a change, but no coding agent (claude, codex) is installed.", markup=False
        )
        return 1
    console.print(
        f"\nrota's code needs a change. {agent} can fix it on a new branch; rota then re-runs the tests and opens "
        "a pull request for review (it is never merged automatically). This spends agent quota and posts to "
        "GitHub.",
        markup=False,
    )
    if not args.yes:
        if not sys.stdin.isatty():
            console.print("Not a terminal: pass --yes to go ahead.", markup=False)
            return 1
        if input("Go ahead? [Y/n] ").strip().lower() not in {"", "y", "yes"}:
            return 1
    result = doctor_fix.fix(report, agent, progress=lambda m: console.print(m, markup=False))
    for line in result.log:
        console.print(line, markup=False, highlight=False)
    console.print(result.message + (f" {result.pr_url}" if result.pr_url else ""), markup=False)
    return 0 if result.ok else 1
