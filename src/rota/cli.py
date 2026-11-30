from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__


def _common_flags() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--demo",
        action="store_true",
        default=argparse.SUPPRESS,
        help="synthetic data · never touches real accounts",
    )
    common.add_argument(
        "--no-aftercare",
        action="store_true",
        default=argparse.SUPPRESS,
        help="after a switch, do not restart the Codex app-server daemon",
    )
    common.add_argument(
        "--data-dir",
        type=Path,
        default=argparse.SUPPRESS,
    )
    return common


def parser():
    common = _common_flags()
    p = argparse.ArgumentParser(description="Claude/Codex/AGY quota board")
    p.add_argument("-V", "--version", action="version", version=f"rota {__version__}")
    p.add_argument("--demo", action="store_true", help="synthetic data · never touches real accounts")
    p.add_argument(
        "--no-aftercare",
        action="store_true",
        help="after a switch, do not restart the Codex app-server daemon (it keeps the previous login otherwise)",
    )
    p.add_argument(
        "--data-dir",
        type=Path,
        default=default_data_dir(),
    )
    p.add_argument(
        "--pool",
        choices=["all", "gemini", "3p"],
        default=None,
        help="AGY quota pool (defaults to saved preference, or gemini)",
    )
    p.add_argument("--auto", action="store_true", help="start the board with automatic rotation enabled")
    sub = p.add_subparsers(dest="command")
    board = sub.add_parser("board", parents=[common], help="terminal dashboard (default)")
    board.add_argument("--interval", type=int, default=60)
    board.add_argument("--auto", action="store_true", default=argparse.SUPPRESS, help="enable auto rotation")
    board.add_argument("--threshold", type=float, default=90)
    board.add_argument("--margin", type=float, default=10)
    board.add_argument("--cooldown", type=float, default=300)
    board.add_argument(
        "--pool",
        choices=["all", "gemini", "3p"],
        default=argparse.SUPPRESS,
        help="AGY quota pool (defaults to saved preference, or gemini)",
    )
    listing = sub.add_parser("list", parents=[common], help="query once")
    listing.add_argument("--json", action="store_true")
    listing.add_argument(
        "--pool",
        choices=["all", "gemini", "3p"],
        default=argparse.SUPPRESS,
        help="AGY quota pool (defaults to saved preference, or gemini)",
    )
    rotate = sub.add_parser("rotate", parents=[common], help="decide rotation once · dry run by default")
    auto = sub.add_parser("auto", parents=[common], help="repeat rotation · dry run by default")
    auto.add_argument("--interval", type=int, default=60)
    for command in (rotate, auto):
        command.add_argument("--provider", default="all")
        command.add_argument("--apply", action="store_true", help="perform the real account switch")
        command.add_argument("--threshold", type=float, default=90)
        command.add_argument("--margin", type=float, default=10)
        command.add_argument("--cooldown", type=float, default=300)
        command.add_argument("--pool", choices=["all", "gemini", "3p"], default=argparse.SUPPRESS)
    add = sub.add_parser("add", parents=[common], help="register the current provider login")
    add.add_argument("provider", choices=["claude", "codex", "agy"])
    add.add_argument("--from-dir", type=Path, help="read a login from an isolated profile directory")
    switch = sub.add_parser("switch", parents=[common], help="switch to the given account")
    switch.add_argument("provider")
    switch.add_argument("slot")
    board.add_argument(
        "--update-prices",
        action="store_true",
        help="refresh the API price snapshot at start-up when older than 7 days",
    )
    prices = sub.add_parser(
        "prices", parents=[common], help="show, refresh or override the API rates used for cost estimates"
    )
    prices_sub = prices.add_subparsers(dest="prices_command")
    prices_sub.add_parser(
        "show", parents=[common], help="effective rates for the models seen in your transcripts (default)"
    )
    prices_sub.add_parser(
        "update", parents=[common], help="fetch the public LiteLLM price table into <data-dir>/prices.json"
    )
    setter = prices_sub.add_parser(
        "set", parents=[common], help="write a local override: MODEL INPUT OUTPUT [CACHE_READ W5M W1H]"
    )
    setter.add_argument("model")
    setter.add_argument("rates", nargs="+", type=float)
    account_price = prices_sub.add_parser(
        "account", parents=[common], help="set one saved Codex Pro account's price tier"
    )
    account_price.add_argument("provider", choices=["codex"])
    account_price.add_argument("slot")
    tier = account_price.add_mutually_exclusive_group(required=True)
    tier.add_argument("--usd", type=int, choices=[100, 200, 500])
    tier.add_argument("--clear", action="store_true", help="return to automatic plan labels")
    plan = prices_sub.add_parser(
        "plan", parents=[common], help="override a subscription price: PROVIDER PLAN USD_PER_MONTH"
    )
    plan.add_argument("provider")
    plan.add_argument("plan")
    plan.add_argument("usd", type=float)
    cap_cmd = prices_sub.add_parser(
        "cap",
        parents=[common],
        help="set or clear a saved Codex account's monthly credit cap & reset schedule",
    )
    cap_cmd.add_argument("slot")
    cap_group = cap_cmd.add_mutually_exclusive_group(required=True)
    cap_group.add_argument("--credits", type=float, help="monthly credit cap (e.g. 7000)")
    cap_group.add_argument("--clear", action="store_true", help="remove the saved credit cap")
    cap_cmd.add_argument(
        "--reset-day",
        default="auto",
        help="UTC reset day of month: 'auto' (default) or 1..31",
    )
    cap_cmd.add_argument(
        "--offset",
        type=float,
        default=0.0,
        help="manual cycle credit adjustment (+N cr spent outside local Codex)",
    )
    return p


def default_data_dir() -> Path:
    """`$XDG_STATE_HOME/rota`; a directory left by the previous name (auth-monitor) is moved over once."""
    state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    new, old = state / "rota", state / "auth-monitor"
    if not new.exists() and old.is_dir():
        try:
            old.rename(new)
        except OSError:
            return old
    return new


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    p = parser()
    args = p.parse_args(argv)
    interval = getattr(args, "interval", 60)
    if interval < 60:
        p.error("--interval must be at least 60 seconds.")
    from dataclasses import asdict, replace

    from .domain.rotation import Policy

    explicit_pool = getattr(args, "pool", None)
    try:
        policy = Policy(
            getattr(args, "threshold", 90),
            getattr(args, "margin", 10),
            getattr(args, "cooldown", 300),
            explicit_pool or "all",
        )
    except ValueError as exc:
        p.error(str(exc))
    if args.command == "add" and args.demo:
        p.error("add is unavailable in demo mode")
    if (
        args.command == "prices"
        and args.prices_command in {"account", "update", "set", "plan", "cap"}
        and args.demo
    ):
        p.error("price modifications are unavailable in demo mode")

    import json
    import tempfile
    import time
    from contextlib import nullcontext

    from rich.console import Console

    console = Console()
    try:
        if args.command == "add":
            if args.provider == "agy":
                from .providers.agy.backend import AgyBackend

                console.print(AgyBackend().register(args.from_dir), markup=False)
            else:
                from .engine.registry import registry

                provider = registry()[args.provider]
                if args.from_dir:
                    console.print(provider.enroll_register(args.from_dir), markup=False)
                else:
                    console.print(provider.register(), markup=False)
            return 0
        if args.command == "prices" and args.prices_command == "account":
            from .domain.models import ProviderState
            from .domain.plans import apply_pro_tier_to_account, codex_plan, is_pro_plan_label
            from .providers.codex.switcher import CodexAccountSwitcher
            from .providers.codex.tiers import set_pro_tier
            from .records.history import History

            backend = CodexAccountSwitcher()
            tier_val = None if args.clear else args.usd
            number = set_pro_tier(backend, args.slot, tier_val)
            row = backend._read_sequence()["accounts"].get(number, {})
            active_num = backend.current_account_number()
            base_plan = codex_plan(backend._account_plan(number, row, str(active_num) if active_num else None))
            target_identity = f"{row.get('email', '')}|{row.get('accountId', '')}|False"
            if not args.demo:
                hist = History(args.data_dir)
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
            text = (
                f"automatic label ({base_plan or 'Pro'})"
                if args.clear
                else f"Pro ${args.usd} (saved by you)"
            )
            console.print(f"Codex #{number}: {text}", markup=False)
            return 0
        from .engine.monitor import Monitor

        with tempfile.TemporaryDirectory(prefix="rota-demo-") if args.demo else nullcontext(None) as demo_dir:
            if args.demo:
                from .providers.demo import providers, seed_history

                adapters = providers()
            else:
                from .engine.registry import registry

                adapters = registry()
            provider = getattr(args, "provider", "all")
            if provider != "all" and provider not in adapters:
                p.error(f"Unknown provider: {provider}")
            monitor = Monitor(
                adapters,
                Path(demo_dir) if args.demo else args.data_dir,
                ledger=not args.demo,
                aftercare=not args.demo and not args.no_aftercare,
            )
            if args.demo:
                seed_history(monitor)
            if explicit_pool is not None:
                resolved_pool = explicit_pool
                if not args.demo and (args.command in {None, "board"} or getattr(args, "apply", False)):
                    monitor.history.set_pref("agy_pool", resolved_pool)
            elif args.demo:
                resolved_pool = "all"
            else:
                saved_pool = monitor.history.get_pref("agy_pool", "gemini")
                resolved_pool = saved_pool if saved_pool in {"all", "gemini", "3p"} else "gemini"
            policy = replace(policy, pool=resolved_pool)
            if args.command == "prices":
                from .records import prices as price_book

                if args.prices_command == "update":
                    count, _ = price_book.update(args.data_dir)
                    console.print(f"Stored {count} model rates in {args.data_dir / 'prices.json'}")
                elif args.prices_command == "set":
                    rates = (list(args.rates) + [0.0] * 5)[:5]
                    price_book.set_override(args.data_dir, args.model, rates)
                    console.print(
                        f"{args.model}: {dict(zip(price_book.RATE_KEYS, rates))} → prices.local.json"
                    )
                elif args.prices_command == "plan":
                    price_book.set_override(args.data_dir, "", None, f"{args.provider}:{args.plan}", args.usd)
                    console.print(f"{args.provider}:{args.plan} = ${args.usd:g}/month → prices.local.json")
                elif args.prices_command == "cap":
                    import math

                    from .domain import credits as codex_credits
                    from .domain.models import Account, Benefit, timestamp
                    from .providers.codex.switcher import (
                        CodexAccountSwitcher,
                        _decode_jwt_payload,
                        read_verified_codex_auth,
                    )

                    backend = CodexAccountSwitcher()
                    seq = backend._read_sequence()
                    number = backend._resolve(args.slot, seq)
                    row = seq["accounts"][number]
                    if row.get("authMode") == "api_key":
                        p.error("monthly credit cap applies to ChatGPT OAuth / Edu accounts, not API keys")
                    email = row.get("email", "")
                    acct_id = row.get("accountId", "")
                    identity = f"{email}|{acct_id}|False"
                    sub_benefits: tuple[Benefit, ...] = ()
                    active_slot = backend.current_account_number()
                    auth = read_verified_codex_auth(backend, number, row, is_active=(number == active_slot))
                    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
                    id_claims = _decode_jwt_payload(tokens.get("id_token"))
                    ns = id_claims.get("https://api.openai.com/auth")
                    sub_start = ns.get("chatgpt_subscription_active_start") if isinstance(ns, dict) else None
                    if sub_start and timestamp(sub_start) is not None:
                        sub_benefits = (Benefit("Subscription start", str(sub_start), "meta"),)
                    cached = monitor.history.load_snapshot()
                    if cached:
                        existing_acct = next(
                            (
                                a
                                for s in cached[1]
                                if s.provider == "codex"
                                for a in s.accounts
                                if a.identity == identity
                            ),
                            None,
                        )
                        if existing_acct is not None:
                            allow_b = next((b for b in existing_acct.benefits if b.label == "Allow reset"), None)
                            if allow_b is not None:
                                sub_benefits = sub_benefits + (allow_b,)
                    acct_stub = Account("codex", number, email or f"Account {number}", identity, benefits=sub_benefits)
                    if args.clear:
                        codex_credits.save_cap(monitor.history, acct_stub, None)
                        if cached:
                            monitor.history.save_snapshot(monitor.apply_codex_caps(cached[1]), time.time())
                        console.print(f"Codex #{number} ({acct_stub.label}): cleared monthly credit cap", markup=False)
                        return 0
                    if not math.isfinite(args.credits) or args.credits <= 0:
                        p.error("--credits must be greater than 0")
                    if not math.isfinite(args.offset):
                        p.error("--offset must be finite")
                    rday_str = str(args.reset_day).strip().lower()
                    rday: int | None = None
                    if rday_str and rday_str != "auto":
                        if not rday_str.isdigit() or not (1 <= int(rday_str) <= 31):
                            p.error("--reset-day must be 'auto' or 1..31")
                        rday = int(rday_str)
                    now = time.time()
                    _caps, observed = codex_credits.load_codex_credit_prefs(monitor.history)
                    obs_day = observed.get(codex_credits.identity_digest(identity))
                    cyc = codex_credits.infer_credit_cycle(
                        acct_stub,
                        now,
                        cap=codex_credits.CreditCapConfig(limit=args.credits, reset_day=rday),
                        observed_day=obs_day,
                    )
                    cfg = codex_credits.CreditCapConfig(
                        limit=args.credits,
                        reset_day=rday,
                        offset=args.offset,
                        offset_cycle=int(cyc.cycle_start) if args.offset else None,
                    )
                    codex_credits.save_cap(monitor.history, acct_stub, cfg)
                    if cached:
                        monitor.history.save_snapshot(monitor.apply_codex_caps(cached[1], now), now)
                    console.print(
                        f"Codex #{number} ({acct_stub.label}): monthly cap {args.credits:,.0f} cr · {cyc.source}",
                        markup=False,
                    )
                else:
                    now = time.time()
                    if not args.demo:
                        monitor.ledger.scan(now)
                    seen = sorted(monitor.ledger.summary(now).by_model) if not args.demo else []
                    models = seen or sorted(k for k in monitor.prices.rates if k.count("-") >= 2)
                    console.print(monitor.prices.describe(seen, now), markup=False)
                    console.print(
                        f"{'model':28} {'in':>7} {'out':>7} {'cache rd':>9} {'wr 5m':>7} {'wr 1h':>7}  origin"
                    )
                    for model in models:
                        key = monitor.prices.match(model) or ""
                        r = monitor.prices.rates_for(model) or (0, 0, 0, 0, 0)
                        console.print(
                            f"{model:28} {r[0]:7.2f} {r[1]:7.2f} {r[2]:9.3f} {r[3]:7.2f} {r[4]:7.2f}  "
                            f"{monitor.prices.origin.get(key, 'none')}{'' if key == model else f' (via {key})'}",
                            markup=False,
                        )
                return 0
            if args.command in {None, "board"}:
                from .ui import MonitorApp

                if getattr(args, "update_prices", False) and not args.demo:
                    from .records import prices as price_book

                    stale = (monitor.prices.fetched_at or 0) < time.time() - price_book.STALE_AFTER
                    if stale:
                        try:
                            price_book.update(args.data_dir)
                            monitor.prices = price_book.PriceBook.load(args.data_dir)
                            monitor.ledger.prices = monitor.prices
                        except Exception as exc:
                            console.print(f"Price update skipped ({type(exc).__name__}); using stored rates.")
                MonitorApp(
                    monitor,
                    args.demo,
                    interval,
                    policy=policy,
                    auto=getattr(args, "auto", False),
                ).run()
            elif args.command == "list":
                states = monitor.refresh()
                if args.json:
                    print(
                        json.dumps(
                            {"schemaVersion": 1, "demo": args.demo, "providers": [asdict(s) for s in states]},
                            ensure_ascii=False,
                            allow_nan=False,
                        )
                    )
                else:
                    from .ui import render_board

                    if args.demo:
                        console.print("DEMO · synthetic data", style="bold yellow")
                    console.print(render_board(states, monitor.history, pool=policy.pool))
                return int(any(s.error for s in states))
            elif args.command == "switch":
                state = monitor._collect(adapters[args.provider])
                target = next((a for a in state.accounts if a.slot == args.slot), None)
                if target is None:
                    console.print("Account not found. Run list to see the slots.")
                    return 1
                result = monitor.manual_switch(args.provider, args.slot, target.key)
                console.print(result.message, markup=False)
                return 0 if result.switched or target.active else 1
            else:
                selected = list(adapters) if args.provider == "all" else [args.provider]
                while True:
                    for provider in selected:
                        result = monitor.rotate(provider, policy, args.apply)
                        console.print(f"{provider}: {result.message}", markup=False)
                    if args.command == "rotate":
                        break
                    time.sleep(interval)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        console.print(
            f"Aborted ({type(exc).__name__}) · check installation, account status and duplicate runs.",
            markup=False,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
