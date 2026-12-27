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
        default=None,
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
    listing.add_argument("--replay", type=Path, metavar="FILE", help="draw a masked copy instead of asking")
    listing.add_argument("--width", type=int, help="with --replay: columns to draw")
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
    doctor = sub.add_parser(
        "doctor",
        parents=[common],
        help="check this installation; hand code problems to an agent that opens a pull request",
    )
    doctor.add_argument("--json", action="store_true", help="print the findings as JSON and do nothing else")
    doctor.add_argument("--no-fix", action="store_true", help="report only; never start an agent")
    doctor.add_argument("--yes", action="store_true", help="start the default agent without asking")
    _agent_flags(doctor)
    report = sub.add_parser(
        "report", parents=[common], help="leave a note in the inbox: a suspicion or a wish"
    )
    report.add_argument("text", nargs="+")
    report.add_argument("--feature", action="store_true", help="a wish, not a suspicion")
    notes = sub.add_parser(
        "notes", parents=[common], help="the notes inbox: what looks wrong, and who has it"
    )
    notes_sub = notes.add_subparsers(dest="notes_command")
    notes_sub.add_parser("list", parents=[common], help="open notes (default)")
    notes_setup = notes_sub.add_parser(
        "setup", parents=[common], help="keep notes in a private GitHub repository"
    )
    notes_setup.add_argument("repo", metavar="OWNER/REPO")
    notes_work = notes_sub.add_parser(
        "work", parents=[common], help="let an agent take one open note and open a pull request, or ask"
    )
    notes_work.add_argument("number", type=int, nargs="?", help="default: the oldest open note")
    notes_work.add_argument("--yes", action="store_true", help="start the default agent without asking")
    _agent_flags(notes_work)
    notes_answer = notes_sub.add_parser("answer", parents=[common], help="answer a note's question")
    notes_close = notes_sub.add_parser("close", parents=[common], help="not a problem: never raise it again")
    for command, count in ((notes_answer, "+"), (notes_close, "*")):
        command.add_argument("number", type=int)
        command.add_argument("text", nargs=count)
    devices = sub.add_parser(
        "devices", parents=[common], help="other machines whose calls and tokens the board adds to its own"
    )
    devices_sub = devices.add_subparsers(dest="devices_command")
    devices_sub.add_parser("list", parents=[common], help="registered devices (default)")
    for name, what in (("add", "read NAME over ssh; it needs the same rota"), ("remove", "stop reading it")):
        command = devices_sub.add_parser(name, parents=[common], help=what)
        command.add_argument("name", help="what `ssh NAME` takes")
    sub.add_parser(
        "feed", parents=[common], help="write this machine's counts as JSON lines, for another board"
    )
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


def _agent_flags(command) -> None:
    """Choosing the agent without the picker."""
    command.add_argument("--agent", choices=["codex", "claude", "agy"], help="who works; skips the picker")
    command.add_argument("--model", help="a model id of that agent (default: as set in its CLI)")
    command.add_argument("--effort", help="reasoning level, e.g. high (default: as set in its CLI)")
    command.add_argument("-m", "--message", help="something the agent should look at or keep in mind")


def _pick_agent(vendors, models, purpose):
    from .ui.agent_picker import pick

    return pick(vendors, models, purpose)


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


def replay_board(file: Path, width: int | None) -> int:
    """`rota list --replay`: draw a masked copy. Touches no store, login or network."""
    import tempfile
    import time

    from rich.console import Console

    from .engine.replay import unpack
    from .records.history import History
    from .ui import render_board

    states, pool = unpack(file.read_text(encoding="utf-8"), time.time())
    paper = Console(width=width)
    with tempfile.TemporaryDirectory(prefix="rota-replay-") as empty:
        paper.print(render_board(states, History(Path(empty)), paper.width, pool))
    return 0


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
    if args.command in {"doctor", "notes"} and not getattr(args, "agent", None):
        if getattr(args, "model", None) or getattr(args, "effort", None):
            p.error("--model and --effort need --agent")
    if args.command in {"devices", "feed"} and args.demo:
        p.error("devices are unavailable in demo mode")
    if args.command in {"report", "notes"} and args.demo:
        p.error("notes are unavailable in demo mode")
    if (
        args.command == "prices"
        and args.prices_command in {"account", "update", "set", "plan", "cap"}
        and args.demo
    ):
        p.error("price modifications are unavailable in demo mode")

    if args.command == "feed":  # before anything can print
        from .engine.commands import feed

        return feed(lambda: args.data_dir or default_data_dir())

    import io
    import json
    import tempfile
    import time
    from contextlib import nullcontext

    from rich.console import Console

    console = Console()
    try:
        from .engine import commands

        if args.command == "list" and args.replay:
            return replay_board(args.replay, args.width)
        args.data_dir = args.data_dir or default_data_dir()  # after --replay: this can move an old directory
        if args.command == "add":
            commands.add_account(args.provider, args.from_dir, console)
            return 0
        if args.command == "prices" and args.prices_command == "account":
            commands.set_account_tier(
                args.slot, None if args.clear else args.usd, args.data_dir, args.demo, console
            )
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
                if args.prices_command == "update":
                    commands.update_prices(args.data_dir, console)
                elif args.prices_command == "set":
                    commands.set_price_override(args.data_dir, args.model, args.rates, console)
                elif args.prices_command == "plan":
                    commands.set_plan_price(args.data_dir, args.provider, args.plan, args.usd, console)
                elif args.prices_command == "cap":
                    try:
                        commands.set_credit_cap(
                            monitor,
                            args.slot,
                            credits=args.credits,
                            clear=args.clear,
                            reset_day=args.reset_day,
                            offset=args.offset,
                            console=console,
                        )
                    except commands.CommandError as exc:
                        p.error(str(exc))
                else:
                    commands.show_prices(monitor, args.demo, console)
                return 0
            if args.command in {None, "board"}:
                from .ui import MonitorApp
                from .ui.terminal_input import install as install_input

                if getattr(args, "update_prices", False) and not args.demo:
                    commands.refresh_stale_prices(monitor, args.data_dir, console)
                install_input()
                if not args.demo:
                    commands.connect_devices(monitor)
                try:
                    MonitorApp(
                        monitor,
                        args.demo,
                        interval,
                        policy=policy,
                        auto=getattr(args, "auto", False),
                    ).run()
                finally:
                    if monitor.devices is not None:
                        monitor.devices.stop()
            elif args.command == "devices":
                return commands.devices(monitor.history, args, console)
            elif args.command == "doctor":

                def draw(states, width):
                    from .ui import render_board

                    paper = Console(width=width, color_system=None, record=True, file=io.StringIO())
                    paper.print(render_board(states, monitor.history, width, policy.pool))
                    return paper.export_text()

                return commands.doctor(monitor, args, console, draw, policy.pool, _pick_agent)
            elif args.command == "report":
                return commands.report_note(monitor.history, args, console)
            elif args.command == "notes":
                return commands.notes(monitor, args, console, policy.pool, _pick_agent)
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
                    for s in states:
                        if s.notice:
                            console.print(f"{s.title}: {s.notice}", markup=False)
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
