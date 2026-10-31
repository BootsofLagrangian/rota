from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path

from rich.console import Console

from .providers import registry
from .rotation import Policy
from .service import Monitor


def parser():
    p = argparse.ArgumentParser(description="CCSwap-based Claude/Codex/AGY quota board")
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
    sub = p.add_subparsers(dest="command")
    board = sub.add_parser("board", help="terminal dashboard (default)")
    board.add_argument("--interval", type=int, default=60)
    listing = sub.add_parser("list", help="query once")
    listing.add_argument("--json", action="store_true")
    rotate = sub.add_parser("rotate", help="decide rotation once · dry run by default")
    auto = sub.add_parser("auto", help="repeat rotation · dry run by default")
    auto.add_argument("--interval", type=int, default=60)
    for command in (rotate, auto):
        command.add_argument("--provider", default="all")
        command.add_argument("--apply", action="store_true", help="perform the real account switch")
        command.add_argument("--threshold", type=float, default=90)
        command.add_argument("--margin", type=float, default=10)
        command.add_argument("--cooldown", type=float, default=300)
        command.add_argument("--pool", choices=["all", "gemini", "3p"], default="all")
    switch = sub.add_parser("switch", help="switch to the given account")
    switch.add_argument("provider")
    switch.add_argument("slot")
    board.add_argument(
        "--update-prices",
        action="store_true",
        help="refresh the API price snapshot at start-up when older than 7 days",
    )
    prices = sub.add_parser("prices", help="show, refresh or override the API rates used for cost estimates")
    prices_sub = prices.add_subparsers(dest="prices_command")
    prices_sub.add_parser("show", help="effective rates for the models seen in your transcripts (default)")
    prices_sub.add_parser("update", help="fetch the public LiteLLM price table into <data-dir>/prices.json")
    setter = prices_sub.add_parser(
        "set", help="write a local override: MODEL INPUT OUTPUT [CACHE_READ W5M W1H]"
    )
    setter.add_argument("model")
    setter.add_argument("rates", nargs="+", type=float)
    plan = prices_sub.add_parser("plan", help="override a subscription price: PROVIDER PLAN USD_PER_MONTH")
    plan.add_argument("provider")
    plan.add_argument("plan")
    plan.add_argument("usd", type=float)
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
    if argv[:1] == ["--run-antigravity-swap"]:
        # Internal: the frozen binary has no `python -m`; AgyProvider re-enters here for aswap subprocesses.
        from antigravity_swap.cli import main as aswap_main

        return aswap_main(argv[1:])
    p = parser()
    args = p.parse_args(argv)
    interval = getattr(args, "interval", 60)
    if interval < 60:
        p.error("--interval must be at least 60 seconds.")
    try:
        policy = Policy(
            getattr(args, "threshold", 90),
            getattr(args, "margin", 10),
            getattr(args, "cooldown", 300),
            getattr(args, "pool", "all"),
        )
    except ValueError as exc:
        p.error(str(exc))
    console = Console()
    try:
        with tempfile.TemporaryDirectory(prefix="rota-demo-") if args.demo else nullcontext(None) as demo_dir:
            if args.demo:
                from .demo import providers, seed_history

                adapters = providers()
            else:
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
            if args.command == "prices":
                from . import prices as price_book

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
                else:
                    seen = sorted(monitor.ledger.summary(time.time()).by_model) if not args.demo else []
                    models = seen or sorted(k for k in monitor.prices.rates if k.count("-") >= 2)
                    console.print(monitor.prices.describe(seen, time.time()), markup=False)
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
                    from . import prices as price_book

                    stale = (monitor.prices.fetched_at or 0) < time.time() - price_book.STALE_AFTER
                    if stale:
                        try:
                            price_book.update(args.data_dir)
                            monitor.prices = price_book.PriceBook.load(args.data_dir)
                            monitor.ledger.prices = monitor.prices
                        except Exception as exc:
                            console.print(f"Price update skipped ({type(exc).__name__}); using stored rates.")
                MonitorApp(monitor, args.demo, interval).run()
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
                    console.print(render_board(states, monitor.history))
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
